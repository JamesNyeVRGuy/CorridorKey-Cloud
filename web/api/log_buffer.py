"""In-memory log ring buffer for admin remote log viewing.

Captures log output into a bounded deque so admins can view recent
logs via the API without SSH access. No sensitive data filtering is
applied here — the admin endpoint requires platform_admin tier.

With Redis, each replica also pushes its lines to its own capped list, tagged
with the instance id, so any replica can show all of them merged.

Installed automatically by logging_config.configure_logging().
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque

from . import distributed

logger = logging.getLogger(__name__)

_MAX_LINES = 2000
_KEY_PREFIX = "ck:logs:"
_TTL_SECONDS = 86400
_FLUSH_INTERVAL = 1.0

_buffer: deque[str] = deque(maxlen=_MAX_LINES)
_unsent: deque[str] = deque(maxlen=_MAX_LINES)  # not yet pushed to Redis
_lock = threading.Lock()
_flush_lock = threading.Lock()
_flusher: threading.Thread | None = None


class BufferHandler(logging.Handler):
    """Logging handler that appends formatted lines to the ring buffer."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            with _lock:
                _buffer.append(line)
                if _flusher is not None:
                    _unsent.append(line)
        except Exception:
            pass


def flush(client=None) -> None:
    """Push lines logged since the last flush to this replica's Redis list."""
    client = client if client is not None else distributed.shared_client()
    if client is None:
        return
    with _flush_lock:
        with _lock:
            lines = list(_unsent)
            _unsent.clear()
        key = f"{_KEY_PREFIX}{distributed.INSTANCE_ID[:8]}"
        pipe = client.pipeline()
        if lines:
            pipe.rpush(key, *lines)
            pipe.ltrim(key, -_MAX_LINES, -1)
        pipe.expire(key, _TTL_SECONDS)
        pipe.execute()


def _flush_loop() -> None:
    while True:
        time.sleep(_FLUSH_INTERVAL)
        try:
            flush()
        except Exception:
            pass  # logging here would feed the buffer being flushed


def get_recent_logs(count: int = 200) -> list[str]:
    """Return the most recent log lines, from all replicas when Redis is configured."""
    client = distributed.shared_client()
    if client is not None and count > 0:
        try:
            flush(client)
            lines: list[str] = []
            for key in client.scan_iter(match=f"{_KEY_PREFIX}*"):
                lines.extend(client.lrange(key, -count, -1))
            lines.sort(key=lambda line: line[:23])  # the asctime prefix
            return lines[-count:]
        except Exception:
            logger.warning("Could not read replica logs; showing this replica only", exc_info=True)
    with _lock:
        items = list(_buffer)
    return items[-count:]


def install() -> None:
    """Add the buffer handler to the root logger."""
    global _flusher
    shared = distributed.is_redis_configured()
    label = f"[{distributed.INSTANCE_ID[:8]}] " if shared else ""
    handler = BufferHandler()
    handler.setFormatter(logging.Formatter(f"%(asctime)s {label}%(name)s %(levelname)s %(message)s"))
    logging.root.addHandler(handler)
    if shared and _flusher is None:
        _flusher = threading.Thread(target=_flush_loop, daemon=True, name="log-flusher")
        _flusher.start()
