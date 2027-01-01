"""Run local GPU jobs in confined child processes.

The API process holds database, JWT and storage credentials, so it never hands
user media to the engine itself. Each GPU has one long-lived worker process
(see ``gpu_sandbox_worker``) with an allowlisted environment, no network, and
Landlock rules that reach one directory of clips, the model weights and a
private scratch directory.

With sign-in on, that directory is the job's own clip, so a worker taken over by
one upload cannot touch the others (``CK_LOCAL_GPU_SCOPE=org`` widens it to the
organization's folder). With sign-in off it is the whole clips folder.

Landlock rules cannot be widened or swapped once applied, so a worker belongs
to the directory it was started for. It is reused, with its model loaded, for
following jobs on the same directory and replaced when a job needs another one.

The parent ends a job that ignores cancel, runs too long or uses too much
memory by killing the worker.

``CK_LOCAL_GPU_SANDBOX=off`` runs GPU jobs as before, inside the API's trust.
"""

from __future__ import annotations

import glob
import json
import logging
import math
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from backend.clip_state import ClipState, set_original_path_checker
from backend.errors import CorridorKeyError, JobCancelledError

from . import media_confine, media_sandbox

logger = logging.getLogger(__name__)
worker_logger = logging.getLogger(f"{__name__}.worker")

_HERE = os.path.dirname(os.path.abspath(__file__))
_WORKER_SCRIPT = os.path.join(_HERE, "gpu_sandbox_worker.py")

# Everything the worker's environment may inherit. Anything else, including all
# credentials, stays in the API process.
_ENV_NAMES = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "LD_LIBRARY_PATH",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "CK_WEIGHTS_DIR",
    "CK_VMS_DIR",
    "CK_MEDIA_MAX_FILE_MB",
    "CK_MEDIA_MAX_DIMENSION",
    "CK_MEDIA_MAX_PIXELS",
)
_ENV_PREFIXES = ("CUDA_", "NVIDIA_", "PYTORCH_", "HIP_", "HSA_", "ROCR_", "ROCM_", "MIOPEN_", "CORRIDORKEY_")

_MAX_LINE = 1 << 20
_START_TIMEOUT = 300.0
_POLL_SECONDS = 0.2
_SEND_TIMEOUT = 5.0
_CANCEL_GRACE = 30.0
_JOB_BASE_SECONDS = 1800
_JOB_MAX_SECONDS = 86400
_MEMORY_CHECK_SECONDS = 1.0
_LOG_LINE_CHARS = 2000
_LOG_LINES_PER_SECOND = 50
# Terminal escape sequences, then anything else that could break a line or reorder it.
_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]")


def _off(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("off", "0", "false", "no")


_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def enabled() -> bool:
    if _off("CK_LOCAL_GPU_SANDBOX"):
        _warn_once("CK_LOCAL_GPU_SANDBOX=off: GPU jobs decode user media with the API's credentials in reach")
        return False
    if not sys.platform.startswith("linux"):
        _warn_once("The local GPU sandbox needs Linux; GPU jobs run unconfined")
        return False
    return True


def _number_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if math.isfinite(value) and value >= 0:
        return value
    _warn_once(f"{name} must be a number of 0 or more; using {default:g}")
    return default


def job_seconds(clip) -> float | None:
    """Longest a job on ``clip`` may run, or None for no limit.

    Uses the API's own frame count: a worker cannot be trusted to report one.
    """
    per_frame = _number_env("CK_LOCAL_GPU_SECONDS_PER_FRAME", 30)
    if not per_frame:
        return None
    asset = clip.input_asset
    frames = max(0, asset.frame_count) if asset is not None else 0  # negative when the length is unknown
    # Capped because a video header can claim any number of frames.
    return min(_JOB_BASE_SECONDS + per_frame * frames, _JOB_MAX_SECONDS)


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as stream:
        return stream.read()


def memory_limit(workers: int = 1) -> int:
    """Bytes of host memory one worker and its children may use together."""
    megabytes = _number_env("CK_LOCAL_GPU_MEMORY_MB", 0)
    if megabytes:
        return int(megabytes * 1024 * 1024)
    total = int(re.search(r"^MemTotal:\s+(\d+)", _read_text("/proc/meminfo"), re.M)[1]) * 1024
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            total = min(total, int(_read_text(path)))
        except (OSError, ValueError):  # no cgroup limit: the file is missing or says "max"
            pass
    return total * 3 // 4 // workers


def group_usage(pgid: int) -> tuple[int, int]:
    """Bytes held by the processes in group ``pgid``, and their lowest ``oom_score_adj``.

    Counts anonymous, shared (pinned CUDA memory) and swapped memory, not mapped
    files, which the kernel can reclaim. Pages shared between processes of the
    group are counted once for each of them.
    """
    total, lowest = 0, 1000
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            # The process name is in parentheses and may contain spaces.
            if int(_read_text(f"/proc/{name}/stat").rpartition(")")[2].split()[2]) != pgid:
                continue
            status = _read_text(f"/proc/{name}/status")
            lowest = min(lowest, int(_read_text(f"/proc/{name}/oom_score_adj")))
        except OSError:
            continue  # the process is gone
        total += sum(map(int, re.findall(r"^(?:RssAnon|RssShmem|VmSwap):\s+(\d+)", status, re.M))) * 1024
    return total, lowest


def _inherited(name: str) -> bool:
    if name in _ENV_NAMES:
        return True
    for prefix in _ENV_PREFIXES:
        # NVIDIA_API_KEY and the like are credentials, not runtime settings.
        if name.startswith(prefix):
            return not re.search("KEY|TOKEN|SECRET|PASS|CRED|AUTH", name[len(prefix) :])
    return False


def child_env(scratch: str, gpu_id: str | None) -> dict[str, str]:
    """The worker's whole environment."""
    env = {key: value for key, value in os.environ.items() if _inherited(key)}
    env.update(
        {
            "HOME": scratch,
            "TMPDIR": scratch,
            "CK_TEMP_DIR": scratch,
            "XDG_CACHE_HOME": os.path.join(scratch, "cache"),
            "HF_HOME": os.path.join(scratch, "huggingface"),
            "TORCH_HOME": os.path.join(scratch, "torch"),
            "CUDA_CACHE_PATH": os.path.join(scratch, "cuda"),
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "OPENCV_IO_ENABLE_OPENEXR": "1",
            "OPENCV_FFMPEG_CAPTURE_OPTIONS": "protocol_whitelist;file",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if gpu_id is not None:
        env["CUDA_VISIBLE_DEVICES"] = gpu_id
    return env


def _runtime_asset_paths() -> list[str]:
    """Model weights and the code shipped with them."""
    from backend.v2_engine import build_runtime_paths

    paths = build_runtime_paths()
    out = [
        str(paths.weights),
        str(paths.foundation_stats),
        str(paths.rvm_ckpt),
        str(paths.moge_checkpoint),
        str(paths.cradio_dir),
        os.path.join(str(paths.package_root), "corridorkey"),
        os.path.join(str(paths.package_root), "third_party"),
    ]
    # Model snapshots are often links into a shared blob store.
    for folder, _dirs, files in os.walk(paths.cradio_dir):
        out += [os.path.realpath(p) for name in files if os.path.islink(p := os.path.join(folder, name))]
    return out


def build_policy(scope: str, scratch: str) -> dict:
    """What a worker for the clips below ``scope`` may open."""
    root = os.path.dirname(os.path.dirname(_HERE))
    ffmpeg = shutil.which("ffmpeg")
    loaders = glob.glob("/lib*/ld-linux*") + glob.glob("/usr/lib*/ld-linux*") + glob.glob("/usr/lib/*/ld-linux*")
    library_path = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p]
    read = [
        *media_confine.runtime_paths(),
        sys.prefix,
        sys.base_prefix,
        os.path.join(root, "web", "__init__.py"),
        os.path.join(root, "web", "api"),
        os.path.join(root, "web", "shared"),
        os.path.join(root, "backend"),
        os.path.join(root, "device_utils.py"),
        *_runtime_asset_paths(),
        *library_path,
        # What the NVIDIA and ROCm runtimes look at.
        *glob.glob("/opt/cuda*"),
        *glob.glob("/opt/rocm*"),
        *glob.glob("/opt/amdgpu*"),
        "/sys",
        "/proc/self",
        "/proc/devices",
        "/proc/modules",
        "/proc/driver",
        "/etc/nvidia",
        "/etc/ld.so.conf",
        "/etc/ld.so.conf.d",
        "/etc/amd",
    ]
    devices = [*glob.glob("/dev/nvidia*"), "/dev/dri", "/dev/kfd", "/dev/dxg", "/dev/null"]
    return {
        # /proc/self is left for the worker to resolve: it means its own process.
        "read": [p if p.startswith("/proc/self") else os.path.realpath(p) for p in read],
        # CUDA names its threads through /proc/self/task.
        "write": [os.path.realpath(scope), "/proc/self/task", *devices],
        "links": [os.path.realpath(scratch)],
        "execute": [os.path.realpath(p) for p in ([ffmpeg] if ffmpeg else []) + loaders],
    }


def _within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def job_scope(clip_root: str, clips_dir: str) -> str:
    """The directory a job's worker may read and write.

    On a multi-tenant server this is the job's own clip. ``CK_LOCAL_GPU_SCOPE=org``
    gives the organization's folder instead, except to a job with no
    organization, which would get every organization's clips that way.
    """
    from .auth import AUTH_ENABLED
    from .org_isolation import get_base_clips_dir

    root = os.path.realpath(clip_root)
    scope = os.path.realpath(clips_dir)
    base = get_base_clips_dir()
    if AUTH_ENABLED:
        if not _within(root, scope):
            raise CorridorKeyError("Clip folder is outside the organization's storage")
        per_org = os.environ.get("CK_LOCAL_GPU_SCOPE", "").strip().lower() == "org"
        return scope if per_org and base and scope != os.path.realpath(base) else root
    return scope if _within(root, scope) else root


def original_path_allowed(clip_root: str, path: str) -> bool:
    """With sign-in on, a source video outside its clip must be in the clip's organization folder."""
    from .auth import AUTH_ENABLED
    from .org_isolation import get_base_clips_dir

    if not AUTH_ENABLED:
        return True
    owner, base = clip_root, get_base_clips_dir()
    if base:
        first = os.path.relpath(os.path.abspath(clip_root), os.path.abspath(base)).split(os.sep)[0]
        if first not in (os.curdir, os.pardir):
            owner = os.path.join(base, first)
    return _within(os.path.realpath(path), os.path.realpath(owner))


set_original_path_checker(original_path_allowed)


def _check_video_input(clip) -> None:
    """Reject a mislabelled or oversized video before the engine gets the clip."""
    asset = clip.input_asset
    if asset is None or asset.asset_type != "video":
        return
    try:
        media_sandbox.probe_video(asset.path)
    except media_sandbox.MediaError as exc:
        raise CorridorKeyError(f"Invalid input media: {exc.detail}") from exc


# Values from a worker are untrusted: it parses user media.


def _count(value) -> int:
    ok = isinstance(value, (int, float)) and math.isfinite(value) and value >= 0
    return int(value) if ok else 0


def _text(value, limit: int = 2000) -> str:
    return str(value)[:limit]


def _vram(value) -> dict:
    if not isinstance(value, dict):
        return {}
    keys = ("total", "reserved", "allocated", "free")
    # The range also drops NaN and infinity, which the API cannot send as JSON.
    out = {k: float(value[k]) for k in keys if isinstance(value.get(k), (int, float)) and 0 <= value[k] < 1e6}
    out["name"] = _text(value.get("name", ""), 100)
    return out


def _clean_log_line(raw: bytes) -> str:
    # A progress bar redraws its line with \r: keep what a terminal would show.
    text = raw.decode("utf-8", "replace").rstrip("\r").rsplit("\r", 1)[-1]
    return _CONTROLS.sub("", _ESCAPES.sub("", text).replace("\t", " "))[:_LOG_LINE_CHARS]


def _forward_log(stream, label: str) -> None:
    """Log what a worker writes to stderr until the pipe closes.

    Runs on its own thread and always reads, so the worker never waits for the API.
    """
    window, sent, dropped = 0.0, 0, 0
    pending, overlong = b"", False

    def report_dropped() -> None:
        nonlocal dropped
        if dropped:
            worker_logger.warning("[gpu-worker %s] suppressed %d log lines", label, dropped)
            dropped = 0

    def emit(raw: bytes) -> None:
        nonlocal window, sent, dropped
        now = time.monotonic()
        if now - window >= 1:
            report_dropped()
            window, sent = now, 0
        if sent >= _LOG_LINES_PER_SECOND:
            dropped += 1
        elif line := _clean_log_line(raw):
            sent += 1
            worker_logger.info("[gpu-worker %s] %s", label, line)

    with stream:
        while chunk := stream.read(1 << 16):
            if overlong:  # the rest of a line that was already logged
                _, newline, chunk = chunk.partition(b"\n")
                overlong = not newline
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                emit(line)
            pending = pending[pending.rfind(b"\r", 0, -1) + 1 :]  # overwritten progress
            if len(pending) > 4 * _LOG_LINE_CHARS:
                emit(pending)
                pending, overlong = b"", True
    if pending:
        emit(pending)
    report_dropped()


class _Worker:
    def __init__(self, scope: str, gpu_id: str | None):
        self.scope = scope
        self.reserved_bytes = 0
        self.vram_info: dict = {}  # the last one it reported
        self.scratch = tempfile.mkdtemp(prefix="ck-gpu-", dir=os.environ.get("CK_TEMP_DIR", "").strip() or None)
        self._buffer = b""
        self.proc = None
        self._log_thread = None
        self._scope_fd = None
        try:
            # Held open so a folder recreated at this path cannot get the same inode number.
            self._scope_fd = os.open(scope, os.O_PATH | os.O_DIRECTORY)
            policy = build_policy(scope, self.scratch)
            self.proc = subprocess.Popen(
                [sys.executable, "-I", _WORKER_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env(self.scratch, gpu_id),
                cwd=self.scratch,
                bufsize=0,
                close_fds=True,
                start_new_session=True,
            )
            self._log_thread = threading.Thread(
                target=_forward_log, args=(self.proc.stderr, gpu_id or "0"), daemon=True, name="gpu-worker-log"
            )
            self._log_thread.start()
            # The worker can open these pipes itself, to fill or drain them. Never block on one.
            os.set_blocking(self.proc.stdin.fileno(), False)
            os.set_blocking(self.proc.stdout.fileno(), False)
            self.send({"policy": policy}, _START_TIMEOUT)
            ready = self._wait_ready()
            # Read now, before the worker has seen user media.
            self.prefers_oom_kill = _read_text(f"/proc/{self.proc.pid}/oom_score_adj").strip() == "1000"
        except BaseException:
            self.close()
            raise
        if not ready.get("landlock"):
            _warn_once("Kernel has no Landlock: GPU workers can open any file the API can")
        if not ready.get("seccomp"):
            _warn_once("Syscall filter unavailable: GPU workers are not cut off from the network")

    def send(self, message: dict, timeout: float | None = None) -> None:
        """Raises TimeoutError if the worker does not take the whole message in time."""
        data = memoryview(json.dumps(message).encode() + b"\n")
        deadline = time.monotonic() + (_SEND_TIMEOUT if timeout is None else timeout)
        while data:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([], [self.proc.stdin], [], left)[1]:
                raise TimeoutError("GPU worker does not read its requests")
            data = data[self.proc.stdin.write(data) or 0 :]

    def receive(self, timeout: float) -> list[dict]:
        """Messages that arrive within ``timeout``. Raises EOFError once the worker is gone."""
        fd = self.proc.stdout.fileno()
        if not select.select([fd], [], [], timeout)[0]:
            return []
        try:
            chunk = os.read(fd, 1 << 16)
        except BlockingIOError:
            return []
        if not chunk:
            raise EOFError("GPU worker exited")
        *lines, self._buffer = (self._buffer + chunk).split(b"\n")
        if len(self._buffer) > _MAX_LINE:
            raise ValueError("oversized message from GPU worker")
        messages = [json.loads(line) for line in lines]
        if not all(isinstance(m, dict) for m in messages):
            raise ValueError("malformed message from GPU worker")
        return messages

    def _wait_ready(self) -> dict:
        deadline = time.monotonic() + _START_TIMEOUT
        while time.monotonic() < deadline:
            for message in self.receive(_POLL_SECONDS):
                if message.get("type") == "ready":
                    return message
        raise TimeoutError("GPU worker did not start in time")

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def serves(self, scope: str) -> bool:
        """Whether this worker's Landlock rules reach ``scope`` as it is now.

        The rules belong to the directory itself, not to its path.
        """
        if scope != self.scope:
            return False
        try:
            return os.path.samestat(os.fstat(self._scope_fd), os.stat(scope))
        except OSError:
            return False

    def close(self) -> None:
        if self._scope_fd is not None:
            os.close(self._scope_fd)
            self._scope_fd = None
        if self.proc is not None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)  # takes its ffmpeg with it
            except (ProcessLookupError, PermissionError):
                pass
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc.wait(timeout=30)
        if self._log_thread is not None:
            self._log_thread.join(timeout=2)  # it closes the pipe once the log is read
        shutil.rmtree(self.scratch, ignore_errors=True)


class _Slot:
    def __init__(self, gpu_id: str | None):
        self.gpu_id = gpu_id
        self.worker: _Worker | None = None
        self.busy = False
        self.stale = False  # unload requested while a job was running
        self.replacing: str | None = None  # why the last worker was stopped


class GPUSandbox:
    """One confined worker per GPU. ``run`` blocks until the job is over."""

    def __init__(self, gpu_ids: list[str | None] | None = None):
        self._slots = [_Slot(g) for g in (gpu_ids or [None])]
        self._lock = threading.Condition()

    @property
    def gpu_count(self) -> int:
        return len(self._slots)

    def reserved_bytes(self) -> int:
        """GPU memory held by the first GPU's idle worker (its cached model)."""
        worker = self._slots[0].worker
        return worker.reserved_bytes if worker is not None else 0

    def vram_info(self) -> dict | None:
        """The last VRAM report of a live worker, or None."""
        for slot in self._slots:
            worker = slot.worker
            if worker is not None and worker.alive and worker.vram_info.get("total"):
                return worker.vram_info
        return None

    def _acquire(self, scope: str) -> _Slot:
        with self._lock:
            while True:
                idle = [s for s in self._slots if not s.busy]
                if idle:
                    break
                self._lock.wait()
            slot = min(idle, key=lambda s: 0 if s.worker and s.worker.serves(scope) else 1 if not s.worker else 2)
            slot.busy = True
            return slot

    @staticmethod
    def _close(worker: _Worker) -> None:
        try:
            worker.close()
        except Exception:
            # A process stuck in the GPU driver survives SIGKILL for a while.
            pid = worker.proc.pid if worker.proc is not None else None
            logger.exception("Could not stop GPU worker (pid %s)", pid)

    def _discard(self, slot: _Slot, reason: str | None = None) -> None:
        worker, slot.worker = slot.worker, None
        if worker is not None:
            slot.replacing = reason
            self._close(worker)

    @staticmethod
    def _start(slot: _Slot, scope: str) -> None:
        started = time.monotonic()
        slot.worker = _Worker(scope, slot.gpu_id)
        seconds = time.monotonic() - started
        if slot.replacing:
            logger.info("Replaced the GPU worker (%s); ready in %.1f s", slot.replacing, seconds)
        else:
            logger.info("Started a GPU worker; ready in %.1f s", seconds)
        slot.replacing = None

    def _release(self, slot: _Slot, keep: bool) -> None:
        try:
            if slot.stale:
                self._discard(slot)
            elif not keep:
                self._discard(slot, "the last job did not finish")
        finally:
            with self._lock:
                slot.busy = slot.stale = False
                self._lock.notify()

    def run(self, job, clip, clips_dir: str, *, on_progress, on_phase_progress, on_warning, on_vram) -> str:
        """Run ``job`` on ``clip`` in a worker and return the clip's new state.

        Raises JobCancelledError, or CorridorKeyError/RuntimeError on failure.
        """
        scope = job_scope(clip.root_path, clips_dir)
        _check_video_input(clip)
        slot = self._acquire(scope)
        keep = False
        try:
            if slot.worker is not None:
                if not slot.worker.alive:
                    self._discard(slot, "it had exited")
                elif not slot.worker.serves(scope):
                    changed = slot.worker.scope == scope
                    self._discard(slot, "the folder was recreated" if changed else "the job needs another folder")
            job.check_cancelled()
            request = {
                "action": "run",
                "clip_root": os.path.realpath(clip.root_path),
                "job": {
                    "id": job.id,
                    "job_type": job.job_type.value,
                    "clip_name": job.clip_name,
                    "params": job.params,
                },
            }
            if slot.worker is not None:
                try:
                    slot.worker.send(request)
                except OSError as exc:
                    logger.warning("Replacing the idle GPU worker: %s", exc)
                    self._discard(slot, "it did not take the job")
            if slot.worker is None:
                self._start(slot, scope)
                slot.worker.send(request)
            worker = slot.worker
            result = self._follow(worker, job, job_seconds(clip), on_progress, on_phase_progress, on_warning, on_vram)
            worker.reserved_bytes = _count(result.get("reserved_bytes"))
            # A failure can leave the engine in a bad state: start over.
            keep = result.get("status") != "failed"
        except (OSError, EOFError, ValueError, subprocess.SubprocessError, CorridorKeyError) as exc:
            # A worker that dies or hits a limit after a cancel still counts as cancelled.
            if job.is_cancelled:
                raise JobCancelledError(job.clip_name, job.current_frame) from exc
            if isinstance(exc, CorridorKeyError):
                raise
            code = slot.worker.proc.poll() if slot.worker is not None else None
            raise RuntimeError(f"GPU worker failed (exit status {code}): {exc}") from exc
        finally:
            self._release(slot, keep)

        status = result.get("status")
        if status == "completed":
            state = result.get("clip_state")
            return state if state in {s.value for s in ClipState} else clip.state.value
        if status == "cancelled" and job.is_cancelled:
            raise JobCancelledError(job.clip_name, job.current_frame)
        error = _text(result.get("error", "Unknown error"))
        logger.error("GPU worker job %s failed: %s\n%s", job.id, error, _text(result.get("traceback", ""), 8000))
        raise (CorridorKeyError if result.get("known") else RuntimeError)(error)

    def _follow(
        self, worker: _Worker, job, seconds: float | None, on_progress, on_phase_progress, on_warning, on_vram
    ) -> dict:
        """Relay a worker's messages to the callbacks until the job is done.

        Raising makes the caller kill the worker.
        """
        deadline = None if seconds is None else time.monotonic() + seconds
        limit = memory_limit(self.gpu_count)
        next_memory_check = 0.0
        cancel_deadline = None

        def check_limits() -> None:
            nonlocal next_memory_check, cancel_deadline
            now = time.monotonic()
            if job.is_cancelled:
                if cancel_deadline is None:
                    cancel_deadline = now + _CANCEL_GRACE
                    try:
                        worker.send({"action": "cancel", "job_id": job.id})
                    except OSError as exc:
                        logger.warning("Could not send cancel of job %s: %s", job.id, exc)
                elif now >= cancel_deadline:
                    logger.warning("GPU worker ignored cancel of job %s; stopping it", job.id)
                    raise JobCancelledError(job.clip_name, job.current_frame)
            if deadline is not None and now >= deadline:
                logger.warning("Job %s passed its time limit of %.0f s", job.id, seconds)
                raise CorridorKeyError("Processing took too long and was stopped.")
            if now >= next_memory_check:
                next_memory_check = now + _MEMORY_CHECK_SECONDS
                used, oom_score = group_usage(worker.proc.pid)
                if used > limit:
                    logger.warning("Job %s used %d MB, over the limit of %d MB", job.id, used >> 20, limit >> 20)
                    raise CorridorKeyError("Processing used too much memory and was stopped.")
                if worker.prefers_oom_kill and oom_score < 1000:
                    logger.warning("GPU worker of job %s lowered its oom_score_adj to %d", job.id, oom_score)
                    raise CorridorKeyError("Processing changed a safety setting and was stopped.")

        while True:
            check_limits()
            for message in worker.receive(_POLL_SECONDS):
                kind = message.get("type")
                if kind == "done" and message.get("job_id") == job.id:
                    return message
                check_limits()  # a flood of messages must not postpone them
                if message.get("job_id") != job.id:
                    continue  # left over from an earlier job
                if kind == "progress":
                    on_progress(job.clip_name, _count(message.get("current")), _count(message.get("total")))
                elif kind == "phase":
                    on_phase_progress(
                        job.clip_name,
                        _text(message.get("phase", ""), 32),
                        _count(message.get("current")),
                        _count(message.get("total")),
                    )
                elif kind == "warning":
                    on_warning(_text(message.get("message", "")))
                elif kind == "vram" and (vram := _vram(message.get("vram"))):
                    worker.vram_info = vram
                    on_vram(vram)

    def unload(self) -> None:
        """Free GPU memory: stop idle workers now and busy ones after their job."""
        with self._lock:
            idle = []
            for slot in self._slots:
                if slot.busy:
                    slot.stale = True
                elif slot.worker is not None:
                    idle.append(slot.worker)
                    slot.worker = None
        for worker in idle:
            self._close(worker)

    close = unload


def gpu_ids(count: int) -> list[str | None]:
    """CUDA_VISIBLE_DEVICES value per worker; None inherits the API's."""
    if count <= 1:
        return [None]
    visible = [v.strip() for v in os.environ.get("CUDA_VISIBLE_DEVICES", "").split(",") if v.strip()]
    return visible[:count] if visible else [str(i) for i in range(count)]


_pool: GPUSandbox | None = None
_pool_lock = threading.Lock()


def get_pool() -> GPUSandbox:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = configure_pool(1)
        return _pool


def configure_pool(count: int) -> GPUSandbox:
    """Build the pool for ``count`` GPUs."""
    if not media_confine.landlock_abi():
        # Without Landlock this is what keeps a worker of the same user out of
        # /proc/<api pid>/environ.
        media_confine.set_undumpable()
    return GPUSandbox(gpu_ids(count))


def set_pool(pool: GPUSandbox | None) -> None:
    global _pool
    with _pool_lock:
        _pool = pool


def current_vram_info() -> dict | None:
    return _pool.vram_info() if _pool is not None else None


def unload() -> None:
    if _pool is not None:
        _pool.unload()
