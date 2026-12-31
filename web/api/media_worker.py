"""Long-lived decode worker for the media sandbox.

Started by ``media_sandbox`` with a scrubbed environment as
``python -I media_worker.py [--test-hooks]``. The worker itself never opens
media. For each request it forks a child, confines it (rlimits, Landlock,
seccomp) to the files named in the request, and relays the child's answer.
Each job therefore starts from a clean copy of the worker, and nothing a
decoder does outlives its job.

Messages are a 4-byte length, a JSON header and ``header["size"]`` raw bytes.
"""

from __future__ import annotations

import json
import os
import select
import signal
import struct
import sys
import time
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _ROOT)

import numpy as np  # noqa: E402

from web.api import media_confine, media_ops  # noqa: E402
from web.api.media_validate import InvalidMedia, Limits  # noqa: E402

_READ_PATHS = [
    *media_confine.runtime_paths(),
    sys.prefix,
    sys.base_prefix,
    os.path.join(_ROOT, "web"),
    os.path.join(_ROOT, "backend"),
]


def encode_message(header: dict, payload: bytes = b"") -> bytes:
    head = json.dumps({**header, "size": len(payload)}).encode()
    return struct.pack("<I", len(head)) + head + payload


def _result_message(value) -> bytes:
    if isinstance(value, bytes):
        return encode_message({"ok": True, "kind": "bytes"}, value)
    if isinstance(value, np.ndarray):
        header = {"ok": True, "kind": "array", "dtype": value.dtype.str, "shape": value.shape}
        return encode_message(header, value.tobytes())
    return encode_message({"ok": True, "kind": "json", "value": value})


def _error_message(message: str, status: int = 500) -> bytes:
    return encode_message({"ok": False, "status": status, "message": message})


def is_single_message(data: bytes) -> bool:
    """True if *data* is exactly one well-formed message.

    A job child must not be able to append a second reply, which the parent
    would read as the answer to its next request.
    """
    try:
        length = struct.unpack("<I", data[:4])[0]
        size = json.loads(data[4 : 4 + length])["size"]
        return len(data) == 4 + length + size
    except (struct.error, ValueError, TypeError, KeyError):
        return False


# --- Test hooks (only with --test-hooks) ---


def _probe() -> dict:
    """What a compromised decoder would find."""
    import socket

    def attempt(action) -> str:
        try:
            action()
        except OSError as exc:
            return type(exc).__name__
        return "allowed"

    parent = os.getppid()
    api = int(os.environ.get("CK_TEST_API_PID", "0")) or parent
    return {
        "env": dict(os.environ),
        "socket": attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM)),
        "fork": attempt(lambda: os._exit(0) if os.fork() == 0 else None),
        "exec": attempt(lambda: os.execv("/bin/true", ["true"])),
        "read_api_environ": attempt(lambda: open(f"/proc/{api}/environ", "rb").read(1)),
        "read_passwd": attempt(lambda: open("/etc/passwd", "rb").read(1)),
        "signal_parent": attempt(lambda: os.kill(parent, 0)),
        "write_tmp": attempt(lambda: open("/tmp/ck-sandbox-probe", "wb").close()),
        "fds": len([fd for fd in range(3, 64) if _is_open(fd)]),
    }


def _is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def _test_hook(name: str, args: dict):
    if name == "_probe":
        return _probe()
    if name == "_sleep":
        time.sleep(args["seconds"])
    elif name == "_alloc":
        return len(bytearray(args["bytes"]))
    elif name == "_exit":
        os._exit(17)
    elif name == "_kill":
        os.kill(os.getpid(), signal.SIGKILL)
    elif name == "_read":
        with open(args["path"], "rb") as stream:
            return len(stream.read())
    else:
        raise ValueError(f"Unknown operation {name}")
    return None


# --- Job child ---


def _run_job(request: dict, test_hooks: bool) -> bytes:
    """Confine this process and run one operation. Returns the reply message."""
    limits = request["limits"]
    media_confine.set_limits(limits["memory_bytes"], limits["cpu_seconds"], limits["file_bytes"], 64)
    media_confine.restrict_filesystem(read=_READ_PATHS + request["paths"], write=[], execute=[])
    media_confine.block_syscalls(allow_exec=False)

    # A thread per core costs more to start than it saves in a one-job process.
    media_ops.cv2.setNumThreads(4)

    name, args = request["op"], dict(request["args"])
    try:
        if name.startswith("_") and test_hooks:
            value = _test_hook(name, args)
        else:
            if request["paths"]:
                args["path"] = request["paths"][0]
                if len(request["paths"]) > 1:
                    args["other"] = request["paths"][1]
            value = media_ops.OPS[name](limits=Limits(**request["media_limits"]), **args)
        return _result_message(value)
    except InvalidMedia as exc:
        return _error_message(str(exc), exc.status)
    except MemoryError:
        return _error_message("Media processing ran out of memory")
    except Exception as exc:
        return _error_message(f"Media processing failed ({type(exc).__name__}: {str(exc)[:200]})")


def _child(request: dict, write_fd: int, test_hooks: bool) -> None:
    status = 1
    try:
        os.close(0)
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)  # decoder chatter must not reach the reply stream
        os.close(null)
        with os.fdopen(write_fd, "wb") as out:
            out.write(_run_job(request, test_hooks))
        status = 0
    except BaseException:
        traceback.print_exc()
    finally:
        os._exit(status)


def _supervise(request: dict, reply_fd: int, test_hooks: bool) -> None:
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        os.close(reply_fd)
        _child(request, write_fd, test_hooks)
    os.close(write_fd)

    deadline = time.monotonic() + request["limits"]["timeout"]
    chunks: list[bytes] = []
    size = 0
    failure = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failure = "Media processing timed out"
            break
        if not select.select([read_fd], [], [], remaining)[0]:
            continue
        chunk = os.read(read_fd, 1 << 20)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if size > request["limits"]["file_bytes"]:
            failure = "Media processing produced too much output"
            break
    os.close(read_fd)
    if failure:
        os.kill(pid, signal.SIGKILL)
    _, status = os.waitpid(pid, 0)
    if not failure and status != 0:
        code = os.waitstatus_to_exitcode(status)
        failure = f"Media processing crashed (exit status {code})"
    reply = b"".join(chunks)
    if not failure and not is_single_message(reply):
        failure = "Media processing returned a malformed reply"

    if failure:
        # Tells the parent to replace this worker.
        reply = encode_message({"ok": False, "status": 500, "message": failure, "recycle": True})
    with memoryview(reply) as view:
        sent = 0
        while sent < len(view):
            sent += os.write(reply_fd, view[sent:])


def main() -> None:
    test_hooks = "--test-hooks" in sys.argv
    requests = sys.stdin.buffer
    reply_fd = os.dup(1)
    os.dup2(2, 1)  # stray prints go to the log, not the reply stream
    os.write(reply_fd, encode_message({"ok": True, "landlock": media_confine.landlock_abi()}))
    while True:
        head = requests.read(4)
        if len(head) < 4:
            return
        request = json.loads(requests.read(struct.unpack("<I", head)[0]))
        _supervise(request, reply_fd, test_hooks)


if __name__ == "__main__":
    main()
