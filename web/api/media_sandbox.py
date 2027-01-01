"""The API's only door to untrusted media.

Node results and user uploads are validated from their headers, then decoded
in a separate confined process: scrubbed environment, no network, memory, CPU
and time limits, and read access to nothing but the file in question (see
``media_worker`` and ``media_confine``). ffmpeg and ffprobe run under the same
confinement.

``CK_MEDIA_SANDBOX=off`` decodes in-process. It exists for local development
and tests; header validation still applies.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict

import numpy as np
from fastapi import HTTPException

from backend import clip_state, ffmpeg_tools

from . import media_confine, media_validate
from .media_validate import InvalidMedia, Limits

logger = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
_WORKER_SCRIPT = os.path.join(_HERE, "media_worker.py")
_EXEC_SCRIPT = os.path.join(_HERE, "media_exec.py")

_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "TZ")
_MAX_REPLY_HEADER = 1 << 20
_FFMPEG_CPU_SECONDS = 3600 * (os.cpu_count() or 1)  # an hour on every core; 4K frames cost about 1 s each
_FFMPEG_FILE_BYTES = 20 * 1024**3
_PROBE_CACHE_SIZE = 1024


class MediaError(HTTPException):
    """Media was rejected or could not be processed."""


def _int_env(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)).strip())


def enabled() -> bool:
    if os.environ.get("CK_MEDIA_SANDBOX", "on").strip().lower() in ("off", "0", "false", "no"):
        return False
    if not sys.platform.startswith("linux"):
        _warn_once("Media sandbox needs Linux; decoding untrusted media in-process")
        return False
    return True


_warned: set[str] = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        logger.warning(message)


def _scrubbed_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in _ENV_ALLOWLIST if key in os.environ}
    env.update(
        {
            "HOME": tempfile.gettempdir(),
            "OPENCV_IO_ENABLE_OPENEXR": "1",
            # Keeps the worker single-threaded before it forks, and limits arenas.
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MALLOC_ARENA_MAX": "2",
        }
    )
    return env


def _memory_bytes() -> int:
    return _int_env("CK_MEDIA_SANDBOX_MEMORY_MB", 8192) * 1024 * 1024


def _rejected(exc: InvalidMedia, path: str) -> MediaError:
    logger.warning("Rejected media %s: %s", path, exc)
    return MediaError(status_code=exc.status, detail=str(exc))


# --- Worker pool ---


class _Worker:
    def __init__(self, test_hooks: bool):
        command = [sys.executable, "-I", _WORKER_SCRIPT]
        env = _scrubbed_env()
        if test_hooks:
            command.append("--test-hooks")
            env["CK_TEST_API_PID"] = str(os.getpid())
        self.jobs = 0
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            cwd="/",
            bufsize=0,
            close_fds=True,
            start_new_session=True,
        )
        try:
            ready, _ = self._reply(time.monotonic() + 60, 0)
        except Exception:
            self.close()
            raise
        if not ready.get("landlock"):
            _warn_once("Kernel has no Landlock: the media sandbox cannot restrict file access")

    def _read(self, size: int, deadline: float) -> bytearray:
        out = bytearray(size)
        view = memoryview(out)
        fd = self.proc.stdout.fileno()
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise TimeoutError("media worker did not answer in time")
            count = os.readv(fd, [view])
            if not count:
                raise EOFError("media worker exited")
            view = view[count:]
        return out

    def _reply(self, deadline: float, max_payload: int) -> tuple[dict, bytearray]:
        length = struct.unpack("<I", self._read(4, deadline))[0]
        if length > _MAX_REPLY_HEADER:
            raise ValueError("oversized reply header")
        header = json.loads(self._read(length, deadline))
        size = header["size"]
        if not isinstance(size, int) or not 0 <= size <= max_payload:
            raise ValueError("oversized reply")
        return header, self._read(size, deadline)

    def run(self, request: dict) -> tuple[dict, bytearray]:
        data = json.dumps(request).encode()
        self.proc.stdin.write(struct.pack("<I", len(data)) + data)
        self.jobs += 1
        limits = request["limits"]
        return self._reply(time.monotonic() + limits["timeout"] + 10, limits["file_bytes"])

    def close(self) -> None:
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        self.proc.stdin.close()
        self.proc.stdout.close()
        self.proc.wait(timeout=10)


class _Pool:
    def __init__(self, size: int, test_hooks: bool = False):
        self.test_hooks = test_hooks
        self.slots: queue.LifoQueue[_Worker | None] = queue.LifoQueue()
        for _ in range(max(1, size)):
            self.slots.put(None)

    def run(self, request: dict) -> tuple[dict, bytearray]:
        try:
            worker = self.slots.get(timeout=request["limits"]["timeout"])
        except queue.Empty:
            raise MediaError(503, "Media processing is busy; try again shortly") from None
        keep = False
        try:
            if worker is not None and worker.proc.poll() is not None:
                worker.close()
                worker = None
            if worker is None:
                worker = _Worker(self.test_hooks)
            header, payload = worker.run(request)
            keep = not header.get("recycle") and worker.jobs < _int_env("CK_MEDIA_SANDBOX_MAX_JOBS", 1000)
            return header, payload
        finally:
            if worker is not None and not keep:
                worker.close()
                worker = None
            self.slots.put(worker)

    def close(self) -> None:
        idle = []
        while not self.slots.empty():
            idle.append(self.slots.get_nowait())
        for worker in idle:
            if worker is not None:
                worker.close()
            self.slots.put(None)


_pool: _Pool | None = None
_pool_lock = threading.Lock()


def _get_pool() -> _Pool:
    global _pool
    with _pool_lock:
        if _pool is None:
            if not media_confine.landlock_abi():
                # Without Landlock this is what keeps a child of the same user
                # out of /proc/<api pid>/environ.
                media_confine.set_undumpable()
            _pool = _Pool(_int_env("CK_MEDIA_SANDBOX_WORKERS", 4))
            atexit.register(_pool.close)
        return _pool


def _call(op: str, paths: list[str], **args):
    """Run one media_ops operation on *paths*, sandboxed unless disabled."""
    limits = Limits.from_env()
    if not enabled():
        from . import media_ops

        kwargs = dict(args, path=paths[0])
        if len(paths) > 1:
            kwargs["other"] = paths[1]
        try:
            return media_ops.OPS[op](limits=limits, **kwargs)
        except InvalidMedia as exc:
            raise _rejected(exc, paths[0]) from exc

    request = {
        "op": op,
        "args": args,
        "paths": [os.path.abspath(p) for p in paths],
        "media_limits": limits.__dict__,
        "limits": {
            "timeout": _int_env("CK_MEDIA_SANDBOX_TIMEOUT", 60),
            "cpu_seconds": _int_env("CK_MEDIA_SANDBOX_TIMEOUT", 60),
            "memory_bytes": _memory_bytes(),
            "file_bytes": 2 * 1024**3 - 1,
        },
    }
    try:
        header, payload = _get_pool().run(request)
    except (OSError, EOFError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        logger.error("Media sandbox failed on %s: %s", paths[0] if paths else op, exc)
        raise MediaError(500, "Media processing failed") from exc
    return _decode_reply(header, payload, paths[0] if paths else op)


def _decode_reply(header: dict, payload: bytearray, path: str):
    if not header.get("ok"):
        status = header.get("status")
        status = status if status in (400, 413, 422, 500) else 500
        message = str(header.get("message", "Media processing failed"))[:300]
        logger.warning("Media processing failed for %s: %s", path, message)
        raise MediaError(status, message)
    kind = header.get("kind")
    if kind == "bytes":
        return bytes(payload)
    if kind == "json":
        return header.get("value")
    if kind == "array" and header.get("dtype") in ("|u1", "<u2", "<f4"):
        return np.frombuffer(payload, dtype=header["dtype"]).reshape([int(n) for n in header["shape"]])
    raise MediaError(500, "Media processing failed")


# --- Operations used by the API ---


def image_size(path: str) -> tuple[int, int]:
    """(width, height) from the validated header. No decoder involved."""
    try:
        return media_validate.image_size(path, Limits.from_env())
    except InvalidMedia as exc:
        raise _rejected(exc, path) from exc


def _validated_image(path: str, ext: str | None = None) -> str:
    try:
        media_validate.image_size(path, Limits.from_env(), ext)
    except InvalidMedia as exc:
        raise _rejected(exc, path) from exc
    return path


def validate_video(path: str) -> str:
    """Check a video's magic bytes and size; return the ffmpeg demuxer to force."""
    try:
        return media_validate.video_format(path)
    except InvalidMedia as exc:
        raise _rejected(exc, path) from exc


def render_preview(path: str, *, matte: bool, max_edge: int | None, fmt: str) -> bytes:
    data = _call("render_preview", [_validated_image(path)], matte=matte, max_edge=max_edge, fmt=fmt)
    magic = {"png": b"\x89PNG", "jpg": b"\xff\xd8\xff", "webp": b"RIFF"}[fmt]
    if not data.startswith(magic):
        raise MediaError(500, "Media processing failed")
    return data


def video_frame_png(path: str) -> bytes | None:
    return _call("video_frame_png", [_validated_image(path)])


def alpha_frame(path: str, ext: str, max_pixels: int) -> np.ndarray:
    return _call("alpha_frame", [_validated_image(path, ext)], ext=ext, max_pixels=max_pixels)


def frame_psnr(path_a: str, path_b: str) -> float | None:
    return _call("frame_psnr", [_validated_image(path_a), _validated_image(path_b)])


# --- ffmpeg / ffprobe ---


def confine_command(cmd: list[str], read: list[str], write: list[str]) -> tuple[list[str], dict[str, str] | None]:
    """Wrap an ffmpeg/ffprobe command so it runs confined. Returns (command, env)."""
    if not enabled():
        return cmd, None
    binary = cmd[0] if os.path.isabs(cmd[0]) else shutil.which(cmd[0])
    if not binary:
        raise FileNotFoundError(cmd[0])
    policy = {
        "read": [os.path.realpath(p) for p in read],
        "write": [os.path.realpath(p) for p in write],
        "memory_bytes": _memory_bytes(),
        "cpu_seconds": _FFMPEG_CPU_SECONDS,
        "file_bytes": _FFMPEG_FILE_BYTES,
    }
    wrapper = [sys.executable, "-I", "-S", _EXEC_SCRIPT, json.dumps(policy), binary, *cmd[1:]]
    return wrapper, _scrubbed_env()


def run_ffmpeg(cmd: list[str], *, read: list[str], write: list[str], timeout: float) -> subprocess.CompletedProcess:
    command, env = confine_command(cmd, read, write)
    return subprocess.run(command, capture_output=True, timeout=timeout, env=env)


_probe_cache: OrderedDict[tuple, object] = OrderedDict()
_probe_lock = threading.Lock()


def _cached_by_file(kind: str, path: str, compute):
    """Clip scans ask about the same videos on nearly every request."""
    st = os.stat(path)
    key = (kind, os.path.realpath(path), st.st_size, st.st_mtime_ns)
    with _probe_lock:
        if key in _probe_cache:
            _probe_cache.move_to_end(key)
            return _probe_cache[key]
    value = compute()
    with _probe_lock:
        _probe_cache[key] = value
        while len(_probe_cache) > _PROBE_CACHE_SIZE:
            _probe_cache.popitem(last=False)
    return value


def probe_video(path: str) -> dict:
    """ffprobe metadata for a validated video within the dimension limits."""
    demuxer = validate_video(path)
    info = ffmpeg_tools.probe_video(path, input_format=demuxer, protocol_whitelist="file")
    width, height = int(info.get("width", 0) or 0), int(info.get("height", 0) or 0)
    if width or height:
        try:
            Limits.from_env().check_dimensions(width, height)
        except InvalidMedia as exc:
            raise _rejected(exc, path) from exc
    return info


def cached_probe_video(path: str) -> dict:
    if not os.path.isfile(path):
        return probe_video(path)
    return dict(_cached_by_file("probe", path, lambda: probe_video(path)))


def video_frame_count(path: str) -> int:
    def count() -> int:
        try:
            validate_video(path)
            return _call("video_frame_count", [path])
        except MediaError as exc:
            if exc.status_code >= 500:
                raise
            return 0  # cached, so a bad file is not re-checked on every scan

    return _cached_by_file("frames", path, count)


def install() -> None:
    """Route the backend's decoding of user media through the sandbox."""
    ffmpeg_tools.set_command_hook(confine_command)
    clip_state.set_video_frame_counter(video_frame_count)


def uninstall() -> None:
    ffmpeg_tools.set_command_hook(None)
    clip_state.set_video_frame_counter(None)
