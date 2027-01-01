"""Shared locks and limits across API replicas."""

from __future__ import annotations

import gc
import time

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from web.api import distributed, redis_client
from web.api.app import _check_replica_config, create_app
from web.api.distributed import LockTimeout, LockUnavailable, SharedLock, SharedSemaphore


@pytest.fixture
def replicas():
    """Two Redis clients, as two API replicas would have, over one server.

    Garbage collection is off while the test runs. With the whole suite loaded,
    one full collection stops every thread for 200-300 ms, which is long enough
    for the 0.3 s leases used here to expire before they are renewed.
    """
    server = fakeredis.FakeServer()
    gc.collect()
    gc.disable()
    try:
        yield [fakeredis.FakeRedis(server=server, decode_responses=True) for _ in range(2)]
    finally:
        gc.enable()


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class TestSharedLock:
    def test_only_one_replica_holds_it(self, replicas):
        a, b = (SharedLock("clip:x", client=c) for c in replicas)
        assert a.acquire(blocking=False)
        assert not b.acquire(blocking=False)
        assert not b.acquire(timeout=0.1)
        a.release()
        assert b.acquire(blocking=False)
        b.release()

    def test_context_manager_times_out(self, replicas):
        a, b = (SharedLock("clip:x", timeout=0.1, client=c) for c in replicas)
        with a, pytest.raises(LockTimeout):
            with b:
                pass
        with b:
            assert a.locked()
        assert not a.locked()

    def test_renewed_while_held(self, replicas):
        a, b = (SharedLock("clip:x", ttl=0.3, client=c) for c in replicas)
        with a:
            time.sleep(0.8)
            assert not b.acquire(blocking=False)

    def test_dead_holder_expires(self, replicas):
        a, b = (SharedLock("clip:x", ttl=0.3, client=c) for c in replicas)
        assert a.acquire()
        distributed._renewer.remove(f"{a.key}:{a._token}")  # replica died
        assert b.acquire(timeout=2)
        a.release()  # stale token must not free the new holder
        assert b.locked()
        b.release()

    def test_local_fallback(self):
        a, b = SharedLock("local-test"), SharedLock("local-test")
        with a:
            assert not a.lost
            assert a.acquire(blocking=False)  # re-entrant like the old RLock
            a.release()
        assert not a.lost
        assert b.acquire(blocking=False)
        b.release()

    @pytest.mark.parametrize("wipe", [lambda c, k: c.delete(k), lambda c, _k: c.flushall()])
    def test_lost_when_key_deleted_or_flushed(self, replicas, wipe):
        mine, other = replicas
        a = SharedLock("clip:lost", ttl=0.3, client=mine)
        assert a.acquire()
        assert not a.lost
        wipe(other, a.key)
        assert _wait_for(lambda: a.lost)
        a.release()
        assert not a.lost

    def test_lost_when_max_hold_stops_renewal(self, replicas, monkeypatch):
        monkeypatch.setattr(distributed, "MAX_HOLD_SECONDS", 0.1)
        mine, _ = replicas
        a = SharedLock("clip:maxhold", ttl=1.0, client=mine)
        with a:
            assert not a.lost
            assert _wait_for(lambda: a.lost, timeout=0.5)

    def test_lost_when_renewal_errors_exceed_ttl(self, replicas, monkeypatch):
        mine, _ = replicas
        orig_eval = mine.eval

        def failing_eval(script, numkeys, *args):
            if script == distributed._LUA_RENEW_LOCK:
                raise redis.ConnectionError("redis down")
            return orig_eval(script, numkeys, *args)

        monkeypatch.setattr(mine, "eval", failing_eval)
        a = SharedLock("clip:renew-err", ttl=0.25, client=mine)
        assert a.acquire()
        try:
            assert not a.lost
            assert _wait_for(lambda: a.lost, timeout=1.5)
        finally:
            a.release()

    @pytest.mark.parametrize("exc", [redis.ConnectionError("down"), OSError("network")])
    def test_acquire_redis_error_raises_lock_unavailable(self, replicas, monkeypatch, exc):
        mine, _ = replicas

        def fail(*args, **kwargs):
            raise exc

        monkeypatch.setattr(mine, "set", fail)
        a = SharedLock("clip:unavail", client=mine)
        with pytest.raises(LockUnavailable):
            a.acquire()

    @pytest.mark.parametrize("exc", [redis.ConnectionError("down"), OSError("network")])
    def test_locked_redis_error_raises_lock_unavailable(self, replicas, monkeypatch, exc):
        mine, _ = replicas

        def fail(*args, **kwargs):
            raise exc

        monkeypatch.setattr(mine, "exists", fail)
        a = SharedLock("clip:unavail", client=mine)
        with pytest.raises(LockUnavailable):
            a.locked()

    def test_lock_unavailable_handler_returns_503(self, monkeypatch):
        monkeypatch.setenv("CK_API_REPLICAS", "1")
        app = create_app()

        @app.get("/_test/lock-unavailable")
        def _boom():
            raise LockUnavailable("redis down")

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/_test/lock-unavailable")
        assert resp.status_code == 503
        assert resp.headers.get("retry-after") == "5"
        assert resp.json() == {"detail": "Lock service temporarily unavailable, try again"}


class TestSharedSemaphore:
    def _pair(self, replicas, **kwargs):
        return [SharedSemaphore("t", local_timeout=10, client=c, **kwargs) for c in replicas]

    def test_limit_is_shared(self, replicas):
        a, b = self._pair(replicas)
        first = a.acquire("u1", 2)
        assert first and b.acquire("u1", 2)
        assert a.acquire("u1", 2) is None
        assert b.acquire("u1", 2) is None
        assert b.acquire("u2", 2)
        b.release("u1", first)
        assert a.acquire("u1", 2)

    def test_dead_holder_is_pruned(self, replicas):
        a, b = self._pair(replicas, ttl=0.3)
        assert a.acquire("u1", 1)
        assert b.acquire("u1", 1) is None
        time.sleep(0.4)
        assert b.acquire("u1", 1)

    def test_keep_alive_until_release(self, replicas):
        a, b = self._pair(replicas, ttl=0.3)
        holder = a.acquire("u1", 1)
        a.keep_alive("u1", holder)
        time.sleep(0.8)
        assert b.acquire("u1", 1) is None
        a.release("u1", holder)
        assert b.acquire("u1", 1)

    def test_renewal_stops_after_max_hold(self, replicas, monkeypatch):
        monkeypatch.setattr(distributed, "MAX_HOLD_SECONDS", 0.2)
        a, b = self._pair(replicas, ttl=0.3)
        a.keep_alive("u1", a.acquire("u1", 1))
        assert _wait_for(lambda: b.acquire("u1", 1) is not None)

    def test_local_fallback_limit_and_expiry(self):
        sem = SharedSemaphore("t", local_timeout=0.2)
        holder = sem.acquire("u1", 1)
        assert holder and sem.acquire("u1", 1) is None
        time.sleep(0.3)
        assert sem.acquire("u1", 1)
        assert sem.acquire("u2", 0) is None


class TestRoutesAcrossReplicas:
    """The route helpers, pointed at a Redis another replica is also using."""

    @pytest.fixture
    def other(self, replicas, monkeypatch):
        mine, theirs = replicas
        monkeypatch.setattr(distributed, "shared_client", lambda: mine)
        from web.api.routes import preview

        monkeypatch.setattr(preview, "shared_client", lambda: mine)
        return theirs

    def test_clip_lock(self, other, tmp_path):
        from web.api.routes.clips import _clip_lock

        mine = _clip_lock(str(tmp_path))
        theirs = SharedLock(mine.name, client=other)
        with mine:
            assert not theirs.acquire(blocking=False)

    def test_encode_lock_and_progress(self, other):
        from web.api.routes import preview

        theirs = SharedLock("encode:abc", client=other)
        assert theirs.acquire()
        assert not preview._encode_lock("abc").acquire(blocking=False)
        progress = {"status": "encoding", "current": 1, "total": 4}
        preview._set_encode_progress("abc", progress)
        assert preview._get_encode_progress("abc") == progress
        theirs.release()
        assert preview._get_encode_progress("abc") is None  # no encoder left

        preview._set_encode_progress("abc", {"status": "error", "detail": "boom"})
        assert preview._get_encode_progress("abc")["status"] == "error"
        assert 0 < other.pttl("ck:encode:progress:abc") <= preview._ENCODE_PROGRESS_ERROR_TTL * 1000
        preview._pop_encode_progress("abc")
        assert preview._get_encode_progress("abc") is None

    def test_download_limit(self, other):
        from web.api.routes import preview

        theirs = SharedSemaphore("download", local_timeout=10, client=other)
        for _ in range(preview._MAX_CONCURRENT_DOWNLOADS):
            assert theirs.acquire("u1", preview._MAX_CONCURRENT_DOWNLOADS)
        with pytest.raises(Exception) as exc:
            preview._acquire_download_slot("u1")
        assert exc.value.status_code == 429

    def test_upload_limit_and_release(self, other, monkeypatch):
        from types import SimpleNamespace

        from web.api import storage_quota

        user = SimpleNamespace(user_id="u1", is_admin=False)
        monkeypatch.setattr(storage_quota, "AUTH_ENABLED", True)
        monkeypatch.setattr(storage_quota, "get_current_user", lambda _: user)
        monkeypatch.setattr(storage_quota, "resolve_org_id", lambda _: "o1")
        monkeypatch.setattr(storage_quota, "get_quota_orgs", lambda _: ["o1"])
        monkeypatch.setattr(storage_quota, "get_org_disk_usage", lambda _: 0)
        monkeypatch.setattr(storage_quota, "get_org_quota", lambda _: 100)

        def request():
            return SimpleNamespace(state=SimpleNamespace())

        limit = storage_quota._MAX_CONCURRENT_UPLOADS
        theirs = SharedSemaphore("upload", local_timeout=10, client=other)
        held = [theirs.acquire("u1", limit) for _ in range(limit - 1)]

        first = request()
        storage_quota.check_storage_quota(first)
        with pytest.raises(Exception) as exc:
            storage_quota.check_storage_quota(request())
        assert exc.value.status_code == 429
        storage_quota.finish_upload(first)

        with pytest.raises(Exception) as exc:  # over quota frees the slot again
            storage_quota.check_storage_quota(request(), additional_bytes=101)
        assert exc.value.status_code == 413
        assert all(held) and theirs.acquire("u1", limit)


class TestReplicaConfig:
    @pytest.mark.parametrize("value", ["", "1"])
    def test_single_replica_needs_no_redis(self, value, monkeypatch):
        monkeypatch.setenv("CK_API_REPLICAS", value)
        monkeypatch.setattr(redis_client, "_REDIS_URL", "")
        _check_replica_config()

    @pytest.mark.parametrize("value", ["2", "0", "two"])
    def test_refuses_to_start(self, value, monkeypatch):
        monkeypatch.setenv("CK_API_REPLICAS", value)
        monkeypatch.setattr(redis_client, "_REDIS_URL", "")
        with pytest.raises(RuntimeError, match="CK_API_REPLICAS"):
            _check_replica_config()
