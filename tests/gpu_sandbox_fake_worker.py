"""The real GPU worker with a stand-in engine, for tests without a GPU.

The stand-in is installed after confinement, so the process is restricted
exactly as in production. ``params["fake"]`` picks the engine's behaviour.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "gpu_sandbox_worker", os.path.join(_ROOT, "web", "api", "gpu_sandbox_worker.py")
)
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)


def _attempt(action) -> str:
    try:
        action()
    except OSError as exc:
        return type(exc).__name__
    return "allowed"


def _open_socket(family: int, kind: int) -> None:
    with socket.socket(family, kind):
        pass


def _pair(kind: int) -> None:
    first, second = socket.socketpair(socket.AF_UNIX, kind)
    first.close()
    second.close()


def _in_child(action) -> str:
    """``action`` in a child: the worker leads its group, so it could not move anyway."""
    pid = os.fork()
    if pid == 0:
        os._exit(0 if _attempt(action) == "PermissionError" else 1)
    return "PermissionError" if os.waitpid(pid, 0)[1] == 0 else "allowed"


def _hold(clip_root: str, own_mb: int, child_mb: int) -> None:
    """Start a child, fill memory in both, and never look at cancel again."""
    child = os.fork()
    if child == 0:
        data = b"x" * (child_mb << 20)
        time.sleep(60)
        os._exit(len(data) and 0)
    with open(os.path.join(clip_root, "pids.json"), "w", encoding="utf-8") as stream:
        json.dump([os.getpid(), child], stream)
    data = b"x" * (own_mb << 20)
    time.sleep(60)
    del data


def _leave_child(clip_root: str) -> None:
    """Start a child that tries to leave the process group and outlives the job."""
    read, write = os.pipe()
    child = os.fork()
    if child == 0:
        _attempt(os.setsid)
        os.write(write, b"x")
        time.sleep(60)
        os._exit(0)
    os.read(read, 1)
    os.close(read)
    os.close(write)
    with open(os.path.join(clip_root, "child.pid"), "w", encoding="utf-8") as stream:
        stream.write(str(child))


def _fill_requests() -> None:
    """Fill the worker's own request pipe, so the parent cannot write to it."""
    fd = os.open("/proc/self/fd/0", os.O_WRONLY | os.O_NONBLOCK)
    os.write(fd, b"x\n")  # not a request: ends the thread that reads them
    time.sleep(0.2)
    try:
        while True:
            os.write(fd, b"x" * 4096)
    except BlockingIOError:
        os.close(fd)


def _probe(clip_root: str, targets: dict) -> dict:
    """What a compromised decoder would find."""

    def write(path: str) -> None:
        with open(path, "wb") as stream:
            stream.write(b"x")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as unix_client:
        unix_connect = _attempt(lambda: unix_client.connect(targets["unix_socket"]))

    sibling = {}
    if "sibling" in targets:
        sibling = {
            "read_sibling": _attempt(lambda: open(targets["sibling"], "rb").read(1)),
            "write_sibling": _attempt(lambda: write(targets["sibling"])),
        }

    return {
        **sibling,
        "env": dict(os.environ),
        "inet": _attempt(lambda: _open_socket(socket.AF_INET, socket.SOCK_STREAM)),
        "inet6": _attempt(lambda: _open_socket(socket.AF_INET6, socket.SOCK_DGRAM)),
        "unix_dgram": _attempt(lambda: _open_socket(socket.AF_UNIX, socket.SOCK_DGRAM)),
        "unix_dgram_pair": _attempt(lambda: _pair(socket.SOCK_DGRAM)),
        "unix_raw": _attempt(lambda: _open_socket(socket.AF_UNIX, socket.SOCK_RAW)),
        "unix_connect": unix_connect,
        "unix_stream_pair": _attempt(lambda: _pair(socket.SOCK_STREAM)),
        "read_parent_environ": _attempt(lambda: open(f"/proc/{os.getppid()}/environ", "rb").read(1)),
        "read_other_org": _attempt(lambda: open(targets["other_org"], "rb").read(1)),
        "read_app_secret": _attempt(lambda: open(targets["app_secret"], "rb").read(1)),
        "write_outside": _attempt(lambda: write(targets["outside"])),
        "write_clip": _attempt(lambda: write(os.path.join(clip_root, "ok.bin"))),
        "symlink_in_clip": _attempt(lambda: os.symlink("/etc/passwd", os.path.join(clip_root, "link"))),
        "fifo_in_clip": _attempt(lambda: os.mkfifo(os.path.join(clip_root, "fifo"))),
        "setsid": _in_child(os.setsid),
        "setpgid": _in_child(lambda: os.setpgid(0, 0)),
        "exec_shell": _attempt(lambda: subprocess.run(["/bin/sh", "-c", "true"], check=True)),
    }


class FakeService:
    def detect_device(self) -> str:
        return "cpu"

    def get_vram_info(self) -> dict:
        return {"total": 8.0, "free": 6.0, "name": "fake"}

    def run_inference(self, clip, params, *, job, on_progress, on_phase_progress, on_warning, **_kwargs):
        from backend.clip_state import ClipState
        from backend.errors import JobCancelledError

        mode = job.params.get("fake", "ok")
        if mode == "crash":
            os._exit(7)
        if mode == "noisy":
            os.write(2, b"hello from the worker\n")
            for _ in range(100):
                os.write(2, b"flood\n" * 1000)  # far more than a pipe holds
        if mode == "oom":
            raise RuntimeError("CUDA out of memory")
        if mode == "leave_child":
            _leave_child(clip.root_path)
        if mode == "probe":
            report = json.dumps(_probe(clip.root_path, job.params["targets"]))
            with open(os.path.join(clip.root_path, "probe.json"), "w", encoding="utf-8") as stream:
                stream.write(report)
            on_warning("probed " * 1000)
        on_phase_progress(clip.name, "first_pass", 1, 1)
        on_progress(clip.name, 0, 20)
        if mode in ("jam", "jam_hang"):
            _fill_requests()
        if mode == "die_after_cancel":
            while not job.is_cancelled:
                time.sleep(0.02)
            os._exit(7)
        if mode == "lower_oom":
            with open(f"/proc/self/task/{os.getpid()}/oom_score_adj", "w", encoding="ascii") as stream:
                stream.write(str(job.params["score"]))
        if mode in ("hang", "jam_hang", "lower_oom"):
            _hold(clip.root_path, job.params.get("own_mb", 0), job.params.get("child_mb", 0))
        deadline = time.monotonic() + 30
        while mode == "wait" and time.monotonic() < deadline:
            if job.is_cancelled:
                raise JobCancelledError(clip.name, 0)
            time.sleep(0.02)
        on_progress(clip.name, 20, 20)
        out = os.path.join(clip.root_path, "Output", "Comp")
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, "00000.exr"), "wb") as stream:
            stream.write(str(os.getpid()).encode())
        clip.transition_to(ClipState.COMPLETE)


_confine = worker.confine


def _confine_then_fake(policy: dict) -> dict:
    applied = _confine(policy)
    import backend.service

    backend.service.CorridorKeyService = FakeService
    return applied


_serve = worker.serve


def _serve_repeating_done(service, jobs, send) -> None:
    """``params["fake"] == "twice"`` sends that job's "done" again, a little later."""
    repeat = []

    def start(job):
        repeat[:] = [job.params.get("fake") == "twice"]
        type(jobs).start(jobs, job)

    def send_maybe_twice(message: dict) -> None:
        send(message)
        if message["type"] == "done" and repeat[0]:
            time.sleep(0.5)  # so the parent does not read both at once
            send(message)

    jobs.start = start
    _serve(service, jobs, send_maybe_twice)


worker.serve = _serve_repeating_done
worker.confine = _confine_then_fake
worker.main()
