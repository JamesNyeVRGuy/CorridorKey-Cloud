"""The node's current token, and the file that keeps a rotated one.

The server replaces a node's token periodically. ``CK_AUTH_TOKEN`` cannot be
rewritten from inside a container, so the replacement is saved to
``<state dir>/node-token-<id>`` and used instead of the variable. ``<id>`` is the
start of the variable value's SHA-256, so nodes sharing a directory keep their
own files, and a different ``CK_AUTH_TOKEN`` (for example after revoking the
node) takes precedence again.

The token is never logged.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time

logger = logging.getLogger(__name__)

STATE_FILE_NAME = "node-token"
_MOUNTINFO = "/proc/self/mountinfo"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _in_container() -> bool:
    return (
        os.path.exists("/.dockerenv")
        or os.path.exists("/run/.containerenv")
        or "KUBERNETES_SERVICE_HOST" in os.environ
        or bool(os.environ.get("CK_NODE_CONTAINER"))  # set by Dockerfile.node
    )


def _is_mounted_volume(directory: str) -> bool:
    """Whether a directory sits on a mount that outlives the container."""
    target = os.path.realpath(directory)
    best, fstype = "", ""
    try:
        with open(_MOUNTINFO, encoding="utf-8") as f:
            for line in f:
                fields, _, rest = line.partition(" - ")
                point = fields.split()[4].replace("\\040", " ")
                if (target == point or target.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
                    best, fstype = point, rest.split()[0]
    except (OSError, IndexError):
        return False
    return best not in ("", "/") and fstype not in ("tmpfs", "ramfs", "overlay")


class TokenState:
    """Thread-safe holder of the token every request should use."""

    def __init__(self, env_token: str, state_dir: str):
        self._dir = state_dir
        self.path = os.path.join(state_dir, f"{STATE_FILE_NAME}-{_digest(env_token)[:12]}")
        self._lock = threading.Lock()
        self._read_problem = ""  # last one logged
        self.rotate_after: float | None = None  # from the server; None means do not rotate
        self.rotated_at: float | None = None
        self._token, self.rotated_at = self._read() or (env_token, None)

    def _read(self) -> tuple[str, float | None] | None:
        """The saved token and when it was saved, or None."""
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            token = data["token"]
            if not isinstance(token, str) or not token:
                raise ValueError("no token")
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as e:
            problem = type(e).__name__
            if problem != self._read_problem:  # read again after every refused request
                logger.warning(f"Ignoring unreadable token file {self.path}: {problem}")
                self._read_problem = problem
            return None
        return token, data.get("rotated_at")

    def reload(self, refused: str) -> bool:
        """After the server refused ``refused``, switch to another saved token if there is one."""
        with self._lock:
            if self._token != refused:
                return True  # already switched
            saved = self._read()
            if saved is None or saved[0] == refused:
                return False
            self._token, self.rotated_at = saved
            return True

    def get(self) -> str:
        with self._lock:
            return self._token

    def due(self, now: float) -> bool:
        return bool(self.get()) and self.rotate_after is not None and now >= self.rotate_after

    def persistence_problem(self) -> str | None:
        """Why a new token could not be kept, or None if it can."""
        try:
            os.makedirs(self._dir, mode=0o700, exist_ok=True)
            with tempfile.TemporaryFile(dir=self._dir) as probe:
                probe.write(b"ok")
        except OSError as e:
            return f"{self._dir} is not writable ({type(e).__name__})"
        if _in_container() and not _is_mounted_volume(self._dir):
            return f"{self._dir} is not a persistent volume; mount one there to enable rotation"
        return None

    def replace(self, token: str, rotate_after: float | None) -> None:
        """Save the new token (atomically, mode 0600), then start using it.

        Raises OSError without switching if it cannot be saved.
        """
        rotated_at = time.time()
        os.makedirs(self._dir, mode=0o700, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(dir=self._dir, prefix=f"{os.path.basename(self.path)}.")  # created 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"token": token, "rotated_at": rotated_at}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, self.path)
        except BaseException:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise
        self._sync_directory()
        with self._lock:
            self._token = token
        self.rotate_after, self.rotated_at = rotate_after, rotated_at

    def _sync_directory(self) -> None:
        """Make the rename durable where the platform allows it."""
        try:
            fd = os.open(self._dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)
