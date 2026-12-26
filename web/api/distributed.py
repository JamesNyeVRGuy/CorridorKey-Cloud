"""Locks and per-key limits shared between API replicas.

With CK_REDIS_URL set, state lives in Redis so every replica sees it.
Without it, the same classes use in-process primitives (single instance).

Redis entries carry a short TTL that a background thread keeps extending
while the holder is alive, so a crashed replica frees them on its own.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections.abc import Callable

from .redis_client import get_redis, is_redis_configured

logger = logging.getLogger(__name__)

# Identifies this replica in pub/sub echo suppression and merged logs.
INSTANCE_ID = uuid.uuid4().hex

# Stop renewing after this long so a holder that was never released cannot live forever.
MAX_HOLD_SECONDS = 6 * 3600.0
_POLL_MIN = 0.02
_POLL_MAX = 0.25

_LUA_RELEASE_LOCK = """\
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

_LUA_RENEW_LOCK = """\
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

# Expiry scores use the Redis clock so replica clock skew does not matter.
_LUA_NOW_MS = """\
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
"""

_LUA_ACQUIRE_SLOT = (
    _LUA_NOW_MS
    + """\
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
    return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[3])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
"""
)

_LUA_RENEW_SLOT = (
    _LUA_NOW_MS
    + """\
if not redis.call('ZSCORE', KEYS[1], ARGV[2]) then
    return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[1]), ARGV[2])
redis.call('PEXPIRE', KEYS[1], ARGV[1])
return 1
"""
)


def shared_client():
    """The Redis client when Redis is configured, otherwise None."""
    return get_redis() if is_redis_configured() else None


def api_replicas() -> int:
    """How many API replicas the operator says they run (CK_API_REPLICAS)."""
    raw = os.environ.get("CK_API_REPLICAS", "").strip() or "1"
    try:
        replicas = int(raw)
    except ValueError:
        replicas = 0
    if replicas < 1:
        raise RuntimeError(f"CK_API_REPLICAS must be a positive integer, got {raw!r}")
    return replicas


class LockTimeout(Exception):
    """A shared lock could not be acquired in time."""


class LockUnavailable(Exception):
    """The backing lock store (Redis) could not be reached."""


def _redis_error_types() -> tuple[type[BaseException], ...]:
    try:
        import redis
    except ImportError:
        return (OSError,)
    return (OSError, redis.RedisError)


class _Renewer:
    """One daemon thread that extends the TTL of everything currently held."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._entries: dict[str, list] = {}  # id -> [next_due, interval, deadline, renew, on_lost]
        self._thread: threading.Thread | None = None

    def add(
        self,
        entry_id: str,
        interval: float,
        renew: Callable[[], bool],
        max_hold: float,
        on_lost: Callable[[], None] | None = None,
    ) -> None:
        now = time.monotonic()
        with self._cond:
            self._entries[entry_id] = [now + interval, interval, now + max_hold, renew, on_lost]
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True, name="redis-renewer")
                self._thread.start()
            self._cond.notify()

    def remove(self, entry_id: str) -> None:
        with self._cond:
            self._entries.pop(entry_id, None)

    def _run(self) -> None:
        while True:
            expired_callbacks: list[Callable[[], None]] = []
            with self._cond:
                now = time.monotonic()
                for entry_id in [k for k, e in self._entries.items() if now >= e[2]]:
                    entry = self._entries.pop(entry_id)
                    logger.warning("Max hold reached for %s; stopping renewal", entry_id)
                    if entry[4] is not None:
                        expired_callbacks.append(entry[4])
                due = [(k, e) for k, e in self._entries.items() if now >= e[0]]
                if not due:
                    if not expired_callbacks:
                        wake = min((min(e[0], e[2]) for e in self._entries.values()), default=None)
                        self._cond.wait(None if wake is None else max(0.0, wake - now))
                        continue
                else:
                    for _, entry in due:
                        entry[0] = now + entry[1]
            for on_lost in expired_callbacks:
                on_lost()
            for entry_id, entry in due:
                with self._cond:
                    if self._entries.get(entry_id) is not entry:
                        continue
                try:
                    alive = entry[3]()
                except Exception:
                    logger.warning("Failed to renew %s", entry_id, exc_info=True)
                    continue
                if not alive:
                    on_lost = None
                    with self._cond:
                        # Still registered means it expired under us, not that it was released.
                        if self._entries.pop(entry_id, None) is not None:
                            logger.warning("Lost ownership of %s before release", entry_id)
                            on_lost = entry[4]
                    if on_lost is not None:
                        on_lost()


_renewer = _Renewer()

_local_locks: dict[str, threading.RLock] = {}
_local_locks_guard = threading.Lock()


class SharedLock:
    """A named lock held by one caller across all replicas.

    Not re-entrant in Redis mode: do not acquire the same name twice in one
    call chain. Create one instance per acquisition site; do not share an
    instance between threads.
    """

    def __init__(
        self,
        name: str,
        *,
        ttl: float = 30.0,
        timeout: float | None = 60.0,
        client=None,
    ) -> None:
        self.name = name
        self.key = f"ck:lock:{name}"
        self.ttl_ms = int(ttl * 1000)
        self.timeout = timeout
        self._client = client if client is not None else shared_client()
        self._token: str | None = None
        self._lost = threading.Event()
        self._renewed_at: float | None = None
        self._local: threading.RLock | None = None
        if self._client is None:
            with _local_locks_guard:
                self._local = _local_locks.setdefault(name, threading.RLock())

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        """Take the lock. ``timeout`` defaults to the instance timeout; None waits forever."""
        timeout = self.timeout if timeout is None else timeout
        if self._local is not None:
            if not blocking:
                return self._local.acquire(blocking=False)
            return self._local.acquire(timeout=-1 if timeout is None else timeout)

        token = uuid.uuid4().hex
        deadline = None if timeout is None else time.monotonic() + timeout
        delay = _POLL_MIN
        error_types = _redis_error_types()
        while True:
            started = time.monotonic()
            try:
                acquired = self._client.set(self.key, token, nx=True, px=self.ttl_ms)
            except error_types as exc:
                raise LockUnavailable(f"Lock service unavailable while acquiring {self.name}") from exc
            if acquired:
                break
            if not blocking or (deadline is not None and time.monotonic() >= deadline):
                return False
            time.sleep(delay)
            delay = min(delay * 2, _POLL_MAX)

        self._token = token
        self._lost.clear()
        self._renewed_at = started
        client, key, ttl_ms = self._client, self.key, self.ttl_ms

        def _renew() -> bool:
            renew_started = time.monotonic()
            alive = bool(client.eval(_LUA_RENEW_LOCK, 1, key, token, ttl_ms))
            if alive and self._token == token:
                self._renewed_at = renew_started
            return alive

        _renewer.add(
            f"{key}:{token}",
            ttl_ms / 3000,
            _renew,
            MAX_HOLD_SECONDS,
            on_lost=self._lost.set,
        )
        return True

    @property
    def lost(self) -> bool:
        """True in Redis mode once ownership is lost or the TTL elapses without renewal."""
        if self._local is not None or self._token is None:
            return False
        if self._lost.is_set():
            return True
        if self._renewed_at is not None and time.monotonic() - self._renewed_at > self.ttl_ms / 1000:
            self._lost.set()
            return True
        return False

    def release(self) -> None:
        if self._local is not None:
            self._local.release()
            return
        token, self._token = self._token, None
        if token is None:
            return
        _renewer.remove(f"{self.key}:{token}")
        try:
            self._client.eval(_LUA_RELEASE_LOCK, 1, self.key, token)
        except Exception:
            logger.warning("Failed to release %s; it will expire", self.key, exc_info=True)

    def locked(self) -> bool:
        """True if any holder currently has the lock (Redis mode only)."""
        if self._client is None:
            return False
        try:
            return bool(self._client.exists(self.key))
        except _redis_error_types() as exc:
            raise LockUnavailable(f"Lock service unavailable while checking {self.name}") from exc

    def __enter__(self) -> SharedLock:
        if not self.acquire():
            raise LockTimeout(f"Timed out waiting for {self.name}")
        return self

    def __exit__(self, *exc) -> None:
        self.release()


class SharedSemaphore:
    """At most ``limit`` concurrent holders per key across all replicas.

    ``ttl`` is the Redis expiry, extended by :meth:`keep_alive`.
    ``local_timeout`` is how long an unreleased slot counts without Redis.
    """

    def __init__(self, name: str, *, local_timeout: float, ttl: float = 60.0, client=None) -> None:
        self.name = name
        self.local_timeout = local_timeout
        self.ttl_ms = int(ttl * 1000)
        self._explicit_client = client
        self.local_slots: dict[str, dict[str, float]] = {}  # {key: {holder: acquired_at}}
        self._local_guard = threading.Lock()

    def _client(self):
        return self._explicit_client if self._explicit_client is not None else shared_client()

    def _key(self, key: str) -> str:
        return f"ck:sem:{self.name}:{key}"

    def acquire(self, key: str, limit: int) -> str | None:
        """Return a holder id, or None when ``limit`` holders already exist."""
        holder = uuid.uuid4().hex
        client = self._client()
        if client is not None:
            ok = client.eval(_LUA_ACQUIRE_SLOT, 1, self._key(key), limit, self.ttl_ms, holder)
            return holder if ok else None

        now = time.time()
        with self._local_guard:
            slots = {h: t for h, t in self.local_slots.get(key, {}).items() if now - t < self.local_timeout}
            self.local_slots[key] = slots
            if len(slots) >= limit:
                return None
            slots[holder] = now
        return holder

    def keep_alive(self, key: str, holder: str) -> None:
        """Extend the slot until it is released. No-op without Redis."""
        client = self._client()
        if client is None:
            return
        redis_key, ttl_ms = self._key(key), self.ttl_ms
        _renewer.add(
            f"{redis_key}:{holder}",
            ttl_ms / 3000,
            lambda: bool(client.eval(_LUA_RENEW_SLOT, 1, redis_key, ttl_ms, holder)),
            MAX_HOLD_SECONDS,
        )

    def release(self, key: str, holder: str) -> None:
        client = self._client()
        if client is not None:
            _renewer.remove(f"{self._key(key)}:{holder}")
            try:
                client.zrem(self._key(key), holder)
            except Exception:
                logger.warning("Failed to release slot in %s; it will expire", self._key(key), exc_info=True)
            return
        with self._local_guard:
            slots = self.local_slots.get(key)
            if slots is None:
                return
            slots.pop(holder, None)
            if not slots:
                self.local_slots.pop(key, None)


def run_once_per_interval(name: str, interval: float, job: Callable[[], object]) -> bool:
    """Run ``job`` on at most one replica per ``interval`` seconds.

    Every replica calls this on each tick of its own loop. The lock stops two
    replicas running the job at once, however long it takes; the marker stops a
    replica with an offset tick from running it again within the same interval.
    Returns True if this replica ran it. Without Redis it always runs.
    """
    lock = SharedLock(f"loop:{name}")
    if not lock.acquire(blocking=False):
        return False
    try:
        client = shared_client()
        marker = f"ck:ran:{name}"
        # Slightly shorter than the interval so the next tick is not skipped.
        if client is not None and not client.set(marker, INSTANCE_ID, nx=True, px=max(1, int(interval * 900))):
            return False
        try:
            job()
        except Exception:
            if client is not None:
                client.delete(marker)  # let the next tick retry
            raise
        return True
    finally:
        lock.release()
