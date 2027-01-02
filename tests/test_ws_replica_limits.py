"""Cross-replica WebSocket per-user caps and ban broadcasts."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import fakeredis
import pytest
import redis.asyncio as aioredis
from fastapi import FastAPI

from web.api import auth, distributed, redis_client, redis_pubsub, users, ws
from web.api.routes import admin_users


class _FakeWS:
    """Minimal WebSocket double for ConnectionManager and websocket_endpoint."""

    def __init__(self, token: str | None = None, *, fail_accept: bool = False, fail_close: bool = False):
        self.token = token
        self.fail_accept = fail_accept
        self.fail_close = fail_close
        self.accepted = False
        self.closed: tuple[int, str] | None = None
        self.sent: list[str] = []

    async def accept(self) -> None:
        if self.fail_accept:
            raise RuntimeError("accept failed")
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.fail_close:
            raise RuntimeError("close failed")
        self.closed = (code, reason)

    async def receive_text(self) -> str:
        return json.dumps({"type": "auth", "token": self.token})

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


def _make_replica(server: fakeredis.FakeServer) -> tuple[ws.ConnectionManager, fakeredis.FakeRedis]:
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    mgr = ws.ConnectionManager()
    mgr._user_slots = distributed.SharedSemaphore("ws_user", local_timeout=3600, client=client)
    return mgr, client


def _slot_count(client: fakeredis.FakeRedis, user_id: str) -> int:
    return int(client.zcard(f"ck:sem:ws_user:{user_id}"))


class TestSharedUserConnectionCap:
    def test_limit_is_enforced_across_two_replicas(self):
        server = fakeredis.FakeServer()
        rep_a, client_a = _make_replica(server)
        rep_b, client_b = _make_replica(server)

        async def exercise():
            s1, s2, s3, s4, other = (_FakeWS() for _ in range(5))
            assert await rep_a.connect(s1, user_id="u1")
            assert await rep_a.connect(s2, user_id="u1")
            assert await rep_b.connect(s3, user_id="u1")
            assert _slot_count(client_a, "u1") == 3

            # 4th concurrent socket for u1 across replicas is rejected with 4029.
            assert not await rep_b.connect(s4, user_id="u1")
            assert s4.closed == (4029, "Too many connections")

            # Other users are unaffected.
            assert await rep_b.connect(other, user_id="u2")

            # Disconnecting on replica A frees a slot for replica B.
            rep_a.disconnect(s1)
            assert _slot_count(client_b, "u1") == 2
            s5 = _FakeWS()
            assert await rep_b.connect(s5, user_id="u1")
            assert _slot_count(client_b, "u1") == 3

            await rep_a.close_all()
            await rep_b.close_all()
            assert _slot_count(client_a, "u1") == 0
            assert _slot_count(client_a, "u2") == 0

        asyncio.run(exercise())

    def test_disconnect_twice_releases_slot_once(self, monkeypatch):
        server = fakeredis.FakeServer()
        rep_a, client_a = _make_replica(server)
        released: list[tuple[str, str]] = []
        orig_release = rep_a._user_slots.release

        def spy_release(key: str, holder: str) -> None:
            released.append((key, holder))
            orig_release(key, holder)

        monkeypatch.setattr(rep_a._user_slots, "release", spy_release)

        async def exercise():
            sock = _FakeWS()
            assert await rep_a.connect(sock, user_id="u1")
            assert _slot_count(client_a, "u1") == 1
            rep_a.disconnect(sock)
            rep_a.disconnect(sock)
            assert _slot_count(client_a, "u1") == 0
            assert len(released) == 1

        asyncio.run(exercise())

    def test_slot_is_free_while_a_client_does_not_answer_the_close(self):
        rep, client = _make_replica(fakeredis.FakeServer())
        slots_while_closing = []

        class _Silent(_FakeWS):
            async def close(self, code: int = 1000, reason: str = "") -> None:
                slots_while_closing.append(_slot_count(client, "u1"))

        async def exercise():
            assert await rep.connect(_Silent(), user_id="u1")
            await rep.close_user("u1", 4001)

        asyncio.run(exercise())
        assert slots_while_closing == [0]

    def test_close_user_and_close_all_release_slots(self):
        server = fakeredis.FakeServer()
        rep_a, client_a = _make_replica(server)

        async def exercise():
            u1_a, u1_b, u2_a = _FakeWS(), _FakeWS(fail_close=True), _FakeWS()
            assert await rep_a.connect(u1_a, user_id="u1")
            assert await rep_a.connect(u1_b, user_id="u1")
            assert await rep_a.connect(u2_a, user_id="u2")
            assert _slot_count(client_a, "u1") == 2
            assert _slot_count(client_a, "u2") == 1

            await rep_a.close_user("u1", 4003)
            assert u1_a.closed == (4003, "Account suspended")
            assert _slot_count(client_a, "u1") == 0
            assert _slot_count(client_a, "u2") == 1

            u2_b = _FakeWS(fail_close=True)
            assert await rep_a.connect(u2_b, user_id="u2")
            await rep_a.close_all()
            assert _slot_count(client_a, "u2") == 0

        asyncio.run(exercise())

    def test_accept_failure_releases_acquired_slot(self):
        server = fakeredis.FakeServer()
        rep_a, client_a = _make_replica(server)

        async def exercise():
            bad = _FakeWS(fail_accept=True)
            with pytest.raises(RuntimeError, match="accept failed"):
                await rep_a.connect(bad, user_id="u1")
            assert _slot_count(client_a, "u1") == 0
            assert rep_a.connection_count == 0

        asyncio.run(exercise())

    def test_post_connect_ban_recheck_releases_slot(self, monkeypatch):
        server = fakeredis.FakeServer()
        rep_a, client_a = _make_replica(server)
        monkeypatch.setattr(ws, "manager", rep_a)
        monkeypatch.setattr(auth, "AUTH_ENABLED", True)
        monkeypatch.setattr(auth, "JWT_SECRET", "test-secret-key-that-is-long-enough-for-hs256")
        monkeypatch.setattr(ws, "_validate_ws_token", lambda _t: {"sub": "u1", "exp": 0, "app_metadata": {}})
        states = iter([("member", False), ("member", True)])
        monkeypatch.setattr(auth, "account_state", lambda *_: next(states))
        monkeypatch.setattr("web.api.orgs.get_org_store", lambda: SimpleNamespace(list_user_orgs=lambda _uid: []))

        sock = _FakeWS(token="tok")
        asyncio.run(ws.websocket_endpoint(sock))
        assert sock.closed == (4003, "Account suspended")
        assert rep_a.connection_count == 0
        assert _slot_count(client_a, "u1") == 0

    def test_total_connection_cap_stays_per_replica(self, monkeypatch):
        server = fakeredis.FakeServer()
        rep_a, _ = _make_replica(server)
        rep_b, _ = _make_replica(server)
        monkeypatch.setattr(ws, "MAX_TOTAL_CONNECTIONS", 1)

        async def exercise():
            s1, s2, s3 = _FakeWS(), _FakeWS(), _FakeWS()
            assert await rep_a.connect(s1, user_id="u1")
            assert not await rep_a.connect(s2, user_id="u2")
            assert s2.closed == (4029, "Server connection limit reached")
            assert await rep_b.connect(s3, user_id="u2")
            await rep_a.close_all()
            await rep_b.close_all()

        asyncio.run(exercise())


class TestRedisFailureFallback:
    def test_falls_back_to_local_count_when_redis_down(self):
        server = fakeredis.FakeServer()
        server.connected = False
        rep_a, _ = _make_replica(server)
        rep_b, _ = _make_replica(server)
        rep_a.MAX_CONNECTIONS_PER_USER = 2
        rep_b.MAX_CONNECTIONS_PER_USER = 2

        async def exercise():
            s1, s2, s3, s4 = (_FakeWS() for _ in range(4))
            assert await rep_a.connect(s1, user_id="u1")
            assert await rep_a.connect(s2, user_id="u1")
            assert not await rep_a.connect(s3, user_id="u1")
            assert s3.closed == (4029, "Too many connections")

            # Another replica counts only its own local sockets while Redis is unreachable.
            assert await rep_b.connect(s4, user_id="u1")

            # Disconnecting while Redis is down must not raise.
            rep_a.disconnect(s1)
            await rep_b.close_all()

        asyncio.run(exercise())

    def test_falls_back_when_shared_client_raises(self, monkeypatch):
        def boom():
            raise ConnectionError("redis unreachable")

        monkeypatch.setattr(distributed, "shared_client", boom)
        mgr = ws.ConnectionManager()

        async def exercise():
            sock = _FakeWS()
            assert await mgr.connect(sock, user_id="u1")
            assert sock.closed is None
            mgr.disconnect(sock)

        asyncio.run(exercise())

    def test_slow_redis_does_not_block_event_loop(self, monkeypatch):
        server = fakeredis.FakeServer()
        mgr, _ = _make_replica(server)
        orig_acquire = mgr._user_slots.acquire

        def slow_acquire(key: str, limit: int) -> str | None:
            time.sleep(0.15)
            return orig_acquire(key, limit)

        monkeypatch.setattr(mgr._user_slots, "acquire", slow_acquire)

        async def exercise():
            ticks = 0
            stop = asyncio.Event()

            async def ticker():
                nonlocal ticks
                while not stop.is_set():
                    ticks += 1
                    await asyncio.sleep(0.02)

            task = asyncio.create_task(ticker())
            sock = _FakeWS()
            assert await mgr.connect(sock, user_id="u1")
            stop.set()
            await task
            assert ticks >= 3
            await mgr.close_all()

        asyncio.run(exercise())


class TestCloseUserPubSub:
    def test_close_user_sync_publishes_to_redis_without_running_loop(self, monkeypatch):
        server = fakeredis.FakeServer()
        pub_client = fakeredis.FakeRedis(server=server, decode_responses=True)
        sub_client = fakeredis.FakeRedis(server=server, decode_responses=True)
        monkeypatch.setattr(distributed, "shared_client", lambda: pub_client)

        pubsub = sub_client.pubsub()
        pubsub.subscribe("ck:ws:close_user")
        assert pubsub.get_message(timeout=1)["type"] == "subscribe"

        mgr = ws.ConnectionManager()
        mgr.close_user_sync("u1", 4003)

        msg = pubsub.get_message(timeout=1)
        assert msg is not None and msg["type"] == "message"
        assert msg["channel"] == "ck:ws:close_user"
        assert json.loads(msg["data"]) == {"user_id": "u1", "code": 4003}
        pubsub.close()

    def test_ban_user_by_admin_publishes_close_user(self, migrated_postgres, monkeypatch):
        server = fakeredis.FakeServer()
        pub_client = fakeredis.FakeRedis(server=server, decode_responses=True)
        sub_client = fakeredis.FakeRedis(server=server, decode_responses=True)
        monkeypatch.setattr(distributed, "shared_client", lambda: pub_client)
        monkeypatch.setattr(admin_users, "_get_admin", lambda _req: SimpleNamespace(user_id="admin-1"))
        monkeypatch.setattr(admin_users.audit, "audit_from_request", lambda *a, **k: None)

        store = users.UserStore()
        store.record_signup("u1", "u1@example.com", name="u1")
        store.set_tier("u1", "member", approved_by="admin-0")
        monkeypatch.setattr(users, "get_user_store", lambda: store)

        pubsub = sub_client.pubsub()
        pubsub.subscribe("ck:ws:close_user")
        assert pubsub.get_message(timeout=1)["type"] == "subscribe"

        app = FastAPI()
        request = SimpleNamespace(app=app, headers={}, client=None, state=SimpleNamespace())
        admin_users.ban_user_by_admin("u1", "spam", request)

        msg = pubsub.get_message(timeout=1)
        assert msg is not None and msg["type"] == "message"
        assert json.loads(msg["data"]) == {"user_id": "u1", "code": 4003}
        pubsub.close()

    def test_subscribe_loop_closes_remote_user_without_republishing(self, monkeypatch):
        server = fakeredis.FakeServer()
        rep_a, client_a = _make_replica(server)
        rep_b, client_b = _make_replica(server)
        monkeypatch.setattr(distributed, "shared_client", lambda: client_a)
        monkeypatch.setattr(ws, "manager", rep_b)
        monkeypatch.setattr(redis_client, "get_redis_url", lambda: "redis://fake")

        published: list[tuple[str, str]] = []
        orig_publish = client_a.publish

        def spy_publish(channel, message):
            published.append((channel, message))
            return orig_publish(channel, message)

        monkeypatch.setattr(client_a, "publish", spy_publish)

        async_client = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
        monkeypatch.setattr(aioredis, "from_url", lambda *a, **k: async_client)

        async def exercise():
            u1_sock, u2_sock = _FakeWS(), _FakeWS()
            assert await rep_b.connect(u1_sock, user_id="u1")
            assert await rep_b.connect(u2_sock, user_id="u2")
            assert _slot_count(client_b, "u1") == 1

            sub_task = asyncio.create_task(redis_pubsub._subscribe_loop("rep-b"))
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if client_a.pubsub_numsub("ck:ws:close_user")[0][1] > 0:
                    break
                await asyncio.sleep(0.02)
            assert client_a.pubsub_numsub("ck:ws:close_user")[0][1] == 1

            # Trigger ban disconnect from replica A; replica B should close u1 without re-publishing.
            rep_a.close_user_sync("u1", 4003)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and u1_sock.closed is None:
                await asyncio.sleep(0.02)

            assert u1_sock.closed == (4003, "Account suspended")
            assert u2_sock.closed is None
            assert _slot_count(client_b, "u1") == 0
            assert _slot_count(client_b, "u2") == 1
            assert published == [("ck:ws:close_user", json.dumps({"user_id": "u1", "code": 4003}))]

            sub_task.cancel()
            await sub_task
            await rep_b.close_all()

        asyncio.run(exercise())

    def test_handle_close_user_ignores_bad_payload_and_defaults_code(self, monkeypatch):
        mgr = ws.ConnectionManager()
        monkeypatch.setattr(ws, "manager", mgr)

        async def exercise():
            sock = _FakeWS()
            assert await mgr.connect(sock, user_id="u1")
            await redis_pubsub._handle_close_user([])  # type: ignore[arg-type]
            await redis_pubsub._handle_close_user({})
            assert sock.closed is None
            await redis_pubsub._handle_close_user({"user_id": "u1"})
            await asyncio.gather(*redis_pubsub._close_tasks)
            assert sock.closed == (4003, "Account suspended")

        asyncio.run(exercise())


class TestPasswordChangeClosesSockets:
    def _auth_socket(self, monkeypatch, record):
        """Serve one socket of session "old" whose user record is *record*."""
        mgr = ws.ConnectionManager()
        monkeypatch.setattr(ws, "manager", mgr)
        monkeypatch.setattr(auth, "AUTH_ENABLED", True)
        monkeypatch.setattr(ws, "ACCOUNT_RECHECK_SECONDS", 0.01)
        claims = {"sub": "u1", "iat": 100, "exp": time.time() + 60, "session_id": "old", "app_metadata": {}}
        monkeypatch.setattr(ws, "_validate_ws_token", lambda _t: claims)
        monkeypatch.setattr(users, "get_user_store", lambda: SimpleNamespace(get_user=lambda _uid: record))
        monkeypatch.setattr("web.api.orgs.get_org_store", lambda: SimpleNamespace(list_user_orgs=lambda _uid: []))
        return mgr

    def _record(self, **changes):
        return SimpleNamespace(**{"tier": "member", "banned_at": 0, "tokens_valid_after": 0} | changes)

    def test_keep_session_is_left_open(self):
        mgr = ws.ConnectionManager()

        async def exercise():
            kept, other, legacy = _FakeWS(), _FakeWS(), _FakeWS()
            assert await mgr.connect(kept, user_id="u1", session_id="sess-a")
            assert await mgr.connect(other, user_id="u1", session_id="sess-b")
            assert await mgr.connect(legacy, user_id="u1")
            await mgr.close_user("u1", 4001, keep_session="sess-a")
            assert kept.closed is None
            assert other.closed == legacy.closed == (4001, "Session ended")
            assert mgr.connection_count == 1

        asyncio.run(exercise())

    def test_keep_session_reaches_other_replicas(self, monkeypatch):
        server = fakeredis.FakeServer()
        client = fakeredis.FakeRedis(server=server, decode_responses=True)
        monkeypatch.setattr(distributed, "shared_client", lambda: client)
        pubsub = client.pubsub()
        pubsub.subscribe("ck:ws:close_user")
        pubsub.get_message(timeout=1)
        mgr = ws.ConnectionManager()
        mgr.close_user_sync("u1", 4001, keep_session="sess-a")
        data = json.loads(pubsub.get_message(timeout=1)["data"])

        rep_b = ws.ConnectionManager()
        monkeypatch.setattr(ws, "manager", rep_b)

        async def exercise():
            kept, other = _FakeWS(), _FakeWS()
            assert await rep_b.connect(kept, user_id="u1", session_id="sess-a")
            assert await rep_b.connect(other, user_id="u1", session_id="sess-b")
            await redis_pubsub._handle_close_user(data)
            await asyncio.gather(*redis_pubsub._close_tasks)
            assert kept.closed is None
            assert other.closed == (4001, "Session ended")

        asyncio.run(exercise())

    @pytest.mark.parametrize(
        "change, closed",
        [
            ({"tokens_valid_after": 100, "kept_session_id": "new"}, (4001, "Session ended")),
            ({"banned_at": 1}, (4003, "Account suspended")),
        ],
    )
    def test_open_socket_is_rechecked_without_redis(self, monkeypatch, change, closed):
        record = self._record()
        self._auth_socket(monkeypatch, record)

        class Sock(_FakeWS):
            messages = 0

            async def receive_text(self):
                self.messages += 1
                if self.messages == 1:
                    return await super().receive_text()
                vars(record).update(change)  # changed on another replica, nothing published
                for _ in range(200):
                    if self.closed:
                        break
                    await asyncio.sleep(0.01)
                raise ws.WebSocketDisconnect()

        sock = Sock(token="tok")
        asyncio.run(ws.websocket_endpoint(sock))
        assert sock.closed == closed

    def test_exempt_socket_stays_open(self, monkeypatch):
        self._auth_socket(monkeypatch, self._record(tokens_valid_after=100, kept_session_id="old"))

        class Sock(_FakeWS):
            messages = 0

            async def receive_text(self):
                self.messages += 1
                if self.messages == 1:
                    return await super().receive_text()
                await asyncio.sleep(0.1)
                raise ws.WebSocketDisconnect()

        sock = Sock(token="tok")
        asyncio.run(ws.websocket_endpoint(sock))
        assert sock.closed is None

    def test_revoked_token_cannot_connect(self, monkeypatch):
        mgr = self._auth_socket(monkeypatch, self._record(tokens_valid_after=100, kept_session_id="new"))
        sock = _FakeWS(token="tok")
        asyncio.run(ws.websocket_endpoint(sock))
        assert sock.closed == (4001, "Session ended")
        assert mgr.connection_count == 0

    def test_change_during_registration_closes_socket(self, monkeypatch):
        mgr = self._auth_socket(monkeypatch, self._record())
        states = [("member", False)]

        def state(*_):
            if states:
                return states.pop()
            raise auth.TokenRevoked

        monkeypatch.setattr(auth, "account_state", state)
        sock = _FakeWS(token="tok")
        asyncio.run(ws.websocket_endpoint(sock))
        assert sock.closed == (4001, "Session ended")
        assert mgr.connection_count == 0

    def test_silent_sockets_are_dropped_at_once_and_closed_together(self, monkeypatch):
        mgr = ws.ConnectionManager()
        monkeypatch.setattr(ws, "manager", mgr)
        monkeypatch.setattr(ws, "_USER_CLOSE_TIMEOUT", 0.2)
        started = []

        class Silent(_FakeWS):
            async def close(self, code=1000, reason=""):
                started.append(mgr.connection_count)
                await asyncio.sleep(60)

        async def exercise():
            for _ in range(3):
                assert await mgr.connect(Silent(), user_id="u1")
            begin = time.monotonic()
            await redis_pubsub._handle_close_user({"user_id": "u1", "code": 4001})
            assert time.monotonic() - begin < 0.1  # the subscriber is not held up
            await asyncio.wait_for(asyncio.gather(*redis_pubsub._close_tasks), 0.5)  # not 3 * 0.2
            assert started == [0, 0, 0]

        asyncio.run(exercise())

    def test_changing_browser_keeps_its_socket_from_connect_to_close(self, monkeypatch):
        """session_id reaches the connection, and close_user_sync spares it locally."""
        mgr = self._auth_socket(monkeypatch, self._record())
        monkeypatch.setattr(ws, "ACCOUNT_RECHECK_SECONDS", 30)
        monkeypatch.setattr(distributed, "shared_client", lambda: None)

        class Sock(_FakeWS):
            messages = 0

            async def receive_text(self):
                self.messages += 1
                if self.messages == 1:
                    return await super().receive_text()
                mgr.set_loop(asyncio.get_running_loop())
                mgr.close_user_sync("u1", 4001, keep_session="old")
                await asyncio.sleep(0.05)
                assert mgr.connection_count == 1
                raise ws.WebSocketDisconnect()

        sock = Sock(token="tok")
        asyncio.run(ws.websocket_endpoint(sock))
        assert sock.messages == 2 and sock.closed is None

    def test_recheck_skips_a_store_outage_and_carries_on(self, monkeypatch):
        self._auth_socket(monkeypatch, self._record())
        # Connect, after registration, two rechecks during an outage, then revoked.
        outcomes = [None, None, auth.AccountStoreUnavailable, auth.AccountStoreUnavailable, auth.TokenRevoked]
        seen = []

        def state(*_):
            outcome = outcomes.pop(0)
            seen.append(sock.closed)
            if outcome:
                raise outcome
            return "member", False

        monkeypatch.setattr(auth, "account_state", state)

        class Sock(_FakeWS):
            messages = 0

            async def receive_text(self):
                self.messages += 1
                if self.messages == 1:
                    return await super().receive_text()
                for _ in range(200):
                    if self.closed:
                        break
                    await asyncio.sleep(0.01)
                raise ws.WebSocketDisconnect()

        sock = Sock(token="tok")
        asyncio.run(ws.websocket_endpoint(sock))
        assert seen == [None] * 5  # still open at every check, through the outage
        assert sock.closed == (4001, "Session ended")

    def test_rechecks_start_at_random_and_run_three_at_a_time(self, monkeypatch):
        self._auth_socket(monkeypatch, self._record())
        monkeypatch.setattr(ws.manager, "MAX_CONNECTIONS_PER_USER", 0)
        ranges, running, peak, done = [], 0, 0, 0
        lock = threading.Lock()

        def uniform(low, high):
            ranges.append((low, high))
            return 0.5  # long enough for all 8 to sign in first, also on a slow machine

        def state(*_):
            nonlocal running, peak, done
            if len(ranges) < 8:
                return "member", False  # signing in
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.02)
            with lock:
                running -= 1
                done += 1
            return "member", False

        monkeypatch.setattr(ws.random, "uniform", uniform)
        monkeypatch.setattr(ws, "ACCOUNT_RECHECK_SECONDS", 30)
        monkeypatch.setattr(auth, "account_state", state)

        class Sock(_FakeWS):
            messages = 0

            async def receive_text(self):
                self.messages += 1
                if self.messages == 1:
                    return await super().receive_text()
                deadline = time.monotonic() + 10
                while done < 8 and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                raise ws.WebSocketDisconnect()

        async def exercise():
            await asyncio.gather(*(ws.websocket_endpoint(Sock(token="tok")) for _ in range(8)))

        for _ in range(2):  # a second event loop gets its own semaphore
            ranges.clear()
            peak = done = 0
            asyncio.run(exercise())
            assert ranges == [(0, 30)] * 8
            assert peak == 3
