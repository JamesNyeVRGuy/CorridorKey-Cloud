"""Run local GPU jobs in confined child processes.

The API process holds database, JWT and storage credentials, so it never hands
user media to the engine itself. Each GPU has one long-lived worker process
(see ``gpu_sandbox_worker``) with an allowlisted environment, no network, and
Landlock rules that reach one organization's clips, the model weights and a
private scratch directory.

Landlock rules cannot be widened or swapped once applied, so a worker belongs
to the directory it was started for. It is reused, with its model loaded, for
following jobs on the same directory and replaced when a job needs another one.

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

from backend.clip_state import ClipState
from backend.errors import CorridorKeyError, JobCancelledError

from . import media_confine, media_sandbox

logger = logging.getLogger(__name__)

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

    The job's organization folder. A job with no organization on a
    multi-tenant server would get every organization's clips that way, so it
    gets only its own clip.
    """
    from .auth import AUTH_ENABLED
    from .org_isolation import get_base_clips_dir

    root = os.path.realpath(clip_root)
    scope = os.path.realpath(clips_dir)
    base = get_base_clips_dir()
    if AUTH_ENABLED:
        if not _within(root, scope):
            raise CorridorKeyError("Clip folder is outside the organization's storage")
        return root if not base or scope == os.path.realpath(base) else scope
    return scope if _within(root, scope) else root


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
    out = {k: float(value[k]) for k in keys if isinstance(value.get(k), (int, float))}
    out["name"] = _text(value.get("name", ""), 100)
    return out


class _Worker:
    def __init__(self, scope: str, gpu_id: str | None):
        self.scope = scope
        self.reserved_bytes = 0
        self.scratch = tempfile.mkdtemp(prefix="ck-gpu-", dir=os.environ.get("CK_TEMP_DIR", "").strip() or None)
        self._buffer = b""
        self.proc = None
        try:
            policy = build_policy(scope, self.scratch)
            self.proc = subprocess.Popen(
                [sys.executable, "-I", _WORKER_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=child_env(self.scratch, gpu_id),
                cwd=self.scratch,
                bufsize=0,
                close_fds=True,
                start_new_session=True,
            )
            self.send({"policy": policy})
            ready = self._wait_ready()
        except BaseException:
            self.close()
            raise
        if not ready.get("landlock"):
            _warn_once("Kernel has no Landlock: GPU workers can open any file the API can")
        if not ready.get("seccomp"):
            _warn_once("Syscall filter unavailable: GPU workers are not cut off from the network")

    def send(self, message: dict) -> None:
        data = memoryview(json.dumps(message).encode() + b"\n")
        while data:
            data = data[self.proc.stdin.write(data) :]

    def receive(self, timeout: float) -> list[dict]:
        """Messages that arrive within ``timeout``. Raises EOFError once the worker is gone."""
        fd = self.proc.stdout.fileno()
        if not select.select([fd], [], [], timeout)[0]:
            return []
        chunk = os.read(fd, 1 << 16)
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

    def close(self) -> None:
        if self.proc is not None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)  # takes its ffmpeg with it
            except (ProcessLookupError, PermissionError):
                pass
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc.wait(timeout=30)
        shutil.rmtree(self.scratch, ignore_errors=True)


class _Slot:
    def __init__(self, gpu_id: str | None):
        self.gpu_id = gpu_id
        self.worker: _Worker | None = None
        self.busy = False
        self.stale = False  # unload requested while a job was running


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

    def _acquire(self, scope: str) -> _Slot:
        with self._lock:
            while True:
                idle = [s for s in self._slots if not s.busy]
                if idle:
                    break
                self._lock.wait()
            slot = min(idle, key=lambda s: 0 if s.worker and s.worker.scope == scope else 1 if not s.worker else 2)
            slot.busy = True
            return slot

    def _release(self, slot: _Slot, keep: bool) -> None:
        if slot.worker is not None and (not keep or slot.stale):
            slot.worker.close()
            slot.worker = None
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
            if slot.worker is not None and (slot.worker.scope != scope or not slot.worker.alive):
                slot.worker.close()
                slot.worker = None
            job.check_cancelled()
            if slot.worker is None:
                slot.worker = _Worker(scope, slot.gpu_id)
            worker = slot.worker
            worker.send(
                {
                    "action": "run",
                    "clip_root": os.path.realpath(clip.root_path),
                    "job": {
                        "id": job.id,
                        "job_type": job.job_type.value,
                        "clip_name": job.clip_name,
                        "params": job.params,
                    },
                }
            )
            result = self._follow(worker, job, on_progress, on_phase_progress, on_warning, on_vram)
            worker.reserved_bytes = _count(result.get("reserved_bytes"))
            # A failure can leave the engine in a bad state: start over.
            keep = result.get("status") != "failed"
        except (OSError, EOFError, ValueError, subprocess.SubprocessError) as exc:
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

    @staticmethod
    def _follow(worker: _Worker, job, on_progress, on_phase_progress, on_warning, on_vram) -> dict:
        """Relay a worker's messages to the callbacks until the job is done."""
        cancel_sent = False
        while True:
            if job.is_cancelled and not cancel_sent:
                worker.send({"action": "cancel", "job_id": job.id})
                cancel_sent = True
            for message in worker.receive(_POLL_SECONDS):
                kind = message.get("type")
                if kind == "done":
                    return message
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
            worker.close()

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


def unload() -> None:
    if _pool is not None:
        _pool.unload()
