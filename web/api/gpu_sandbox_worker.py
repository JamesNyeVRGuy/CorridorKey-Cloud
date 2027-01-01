"""Long-lived GPU worker for one clip, or for one folder of clips (see ``job_scope``).

Started by ``gpu_sandbox`` with an allowlisted environment as
``python -I gpu_sandbox_worker.py``. The first line on stdin is the
confinement policy. The process applies it to itself before it imports the
engine, so that every thread and child process it creates inherits it, and only
then takes jobs.

Messages in both directions are one JSON object per line.
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import json
import logging
import os
import queue
import resource
import sys
import threading
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PACKAGES = ("web", "backend", "device_utils", "corridorkey")
# The suffixes the engine reads from a frame directory.
_FRAME_SUFFIXES = (".exr", ".png", ".jpg", ".jpeg")

logger = logging.getLogger("web.api.gpu_sandbox_worker")


class _PinnedFinder(importlib.abc.MetaPathFinder):
    """Top-level packages of the application, resolved before confinement.

    The application root is not readable afterwards (it can hold ``.env`` files
    and every organization's clips), so it cannot be searched for imports.
    """

    def __init__(self, names: tuple[str, ...]):
        sys.path.insert(0, _ROOT)
        try:
            self.specs = {name: importlib.util.find_spec(name) for name in names}
        finally:
            sys.path.remove(_ROOT)

    def find_spec(self, fullname, path=None, target=None):
        return self.specs.get(fullname)


def prefer_oom_kill() -> None:
    """Have the kernel kill this process, not the API, when memory runs out. Children inherit it."""
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as stream:
            stream.write("1000")
    except OSError:
        pass


def confine(policy: dict) -> dict:
    """Restrict this process. Returns which kernel features took effect."""
    from web.api import media_confine

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    prefer_oom_kill()  # a compromised worker can lower it again; the parent watches for that
    applied = {"landlock": False, "seccomp": True}
    applied["landlock"] = media_confine.restrict_filesystem(
        read=policy["read"], write=policy["write"], execute=policy["execute"], links=policy["links"]
    )
    try:
        # CUDA needs to create Unix stream/seqpacket sockets; connect and other families are denied.
        media_confine.block_syscalls(allow_exec=True, allow_processes=True, allow_unix_sockets=True)
    except OSError as exc:
        logger.warning("Syscall filter unavailable: %s", exc)
        applied["seccomp"] = False
    return applied


def count_video_frames(path: str) -> int:
    """Frame count for clip discovery; 0 for anything that is not the video it claims to be."""
    import cv2

    from web.api import media_validate

    try:
        media_validate.video_format(path)
    except media_validate.InvalidMedia:
        return 0
    cap = cv2.VideoCapture(path)
    try:
        return int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) if cap.isOpened() else 0
    finally:
        cap.release()


def validate_inputs(clip, params: dict) -> None:
    """Check every file the engine is about to decode. Raises InvalidMedia."""
    from web.api.media_validate import Limits, image_size, video_format

    limits = Limits.from_env()
    asset = clip.input_asset
    if asset is not None:
        if asset.asset_type == "video":
            video_format(asset.path)
        else:
            for name in os.listdir(asset.path):
                if name.lower().endswith(_FRAME_SUFFIXES):
                    image_size(os.path.join(asset.path, name), limits)
    hint_dir = os.path.join(clip.root_path, "AlphaHint")
    if params.get("inference_params", {}).get("alpha_hint") and os.path.isdir(hint_dir):
        for name in os.listdir(hint_dir):
            if name.endswith(".png"):
                image_size(os.path.join(hint_dir, name), limits)


def check_output_paths(clip_root: str) -> None:
    """Outputs must land inside the clip folder, even if it contains links."""
    root = os.path.realpath(clip_root)
    output = os.path.join(clip_root, "Output")
    for path in [output] + [os.path.join(output, name) for name in ("FG", "Matte", "Comp", "Processed")]:
        if os.path.exists(path) and not os.path.realpath(path).startswith(root + os.sep):
            raise _rejection("Output folder points outside the clip")


def _rejection(message: str) -> Exception:
    from backend.errors import CorridorKeyError

    return CorridorKeyError(message)


def run_job(service, request: dict, job, send) -> str:
    """Validate and run one job. Returns the clip's state afterwards."""
    from backend.clip_state import ClipEntry
    from web.api.media_validate import InvalidMedia
    from web.shared.gpu_job import run_engine_job

    clip = ClipEntry(name=job.clip_name, root_path=request["clip_root"])
    clip.find_assets()
    clip.name = job.clip_name
    try:
        validate_inputs(clip, job.params)
    except InvalidMedia as exc:
        raise _rejection(f"Invalid input media: {exc}") from exc
    check_output_paths(clip.root_path)

    def on_progress(clip_name: str, current: int, total: int) -> None:
        send({"type": "progress", "current": current, "total": total})
        if current % 10 == 0:
            vram = service.get_vram_info()
            if vram:
                send({"type": "vram", "vram": vram})

    def on_phase_progress(clip_name: str, phase: str, current: int, total: int) -> None:
        send({"type": "phase", "phase": phase, "current": current, "total": total})

    def on_warning(message: str) -> None:
        send({"type": "warning", "message": message})

    run_engine_job(
        service, clip, job, on_progress=on_progress, on_phase_progress=on_phase_progress, on_warning=on_warning
    )
    return clip.state.value


def _reserved_bytes() -> int:
    torch = sys.modules.get("torch")
    try:
        return int(torch.cuda.memory_reserved(0)) if torch is not None and torch.cuda.is_available() else 0
    except Exception:
        return 0


class Jobs:
    """Requests from the parent, read on a thread so a running job can be cancelled."""

    def __init__(self, stream):
        self.pending: queue.Queue[dict | None] = queue.Queue()
        self._lock = threading.Lock()
        self._current = None
        self._cancelled: set[str] = set()
        self._stream = stream

    def read(self) -> None:
        for line in self._stream:
            message = json.loads(line)
            if message["action"] == "cancel":
                with self._lock:
                    self._cancelled.add(message["job_id"])
                    if self._current is not None and self._current.id == message["job_id"]:
                        self._current.request_cancel()
            else:
                self.pending.put(message)
        os._exit(0)  # the parent is gone

    def start(self, job) -> None:
        with self._lock:
            self._current = job
            if job.id in self._cancelled:
                job.request_cancel()

    def finish(self) -> None:
        with self._lock:
            self._current = None
            self._cancelled.clear()


def serve(service, jobs: Jobs, send) -> None:
    from backend.errors import CorridorKeyError, JobCancelledError
    from backend.job_queue import GPUJob, JobType

    while (request := jobs.pending.get()) is not None:
        data = request["job"]
        job = GPUJob(job_type=JobType(data["job_type"]), clip_name=data["clip_name"], params=data["params"])
        job.id = data["id"]
        jobs.start(job)
        result = {"type": "done"}

        def reply(message: dict, job_id: str = job.id) -> None:
            send({**message, "job_id": job_id})  # so the parent can tell jobs apart

        try:
            result.update(status="completed", clip_state=run_job(service, request, job, reply))
        except JobCancelledError:
            result.update(status="cancelled")
        except Exception as exc:
            result.update(
                status="failed",
                error=str(exc),
                known=isinstance(exc, CorridorKeyError),
                traceback=traceback.format_exc(),
            )
        finally:
            jobs.finish()
        reply({**result, "reserved_bytes": _reserved_bytes()})


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")  # the API adds the time
    requests = sys.stdin.buffer
    reply = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)  # engine prints go to the log, not the reply stream
    send_lock = threading.Lock()

    def send(message: dict) -> None:
        data = json.dumps(message).encode() + b"\n"
        with send_lock:
            reply.write(data)
            reply.flush()

    config = json.loads(requests.readline())
    # Nothing that starts a thread may be imported before this point.
    sys.meta_path.insert(0, _PinnedFinder(_PACKAGES))
    applied = confine(config["policy"])

    from backend import clip_state
    from backend.service import CorridorKeyService

    clip_state.set_video_frame_counter(count_video_frames)
    service = CorridorKeyService()
    device = service.detect_device()
    send({"type": "ready", "device": device, **applied})

    jobs = Jobs(requests)
    threading.Thread(target=jobs.read, daemon=True, name="gpu-requests").start()
    serve(service, jobs, send)


if __name__ == "__main__":
    main()
