"""Tests for effective_tier() and its use by AuthMiddleware, WebSocket and rate limiting."""

import asyncio
import json
import time
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from web.api import auth, users
from web.api.auth import AuthMiddleware, effective_tier, require_tier

SECRET = "test_secret_key_at_least_32_characters_long"


def _token(tier: str | None, sub: str = "u1", **extra) -> str:
    meta = {"tier": tier} if tier else {}
    payload = {
        "sub": sub,
        "email": "u@example.com",
        "aud": "authenticated",
        "exp": int(time.time()) + 3600,
        "app_metadata": meta,
        **extra,
    }
    return jwt.encode(payload, SECRET, algorithm="HS256")


class _FakeStore:
    def __init__(self, tiers: dict[str, str] | None = None, raises: bool = False):
        self.tiers = tiers or {}
        self.banned: set[str] = set()
        self.cutoffs: dict[str, tuple[float, str]] = {}  # uid -> (cut-off, kept session)
        self.raises = raises

    def get_user(self, uid):
        if self.raises:
            raise RuntimeError("store down")
        if uid in self.tiers:
            cutoff, kept = self.cutoffs.get(uid, (0.0, ""))
            return SimpleNamespace(
                tier=self.tiers[uid],
                name="",
                banned_at=1.0 if uid in self.banned else 0.0,
                tokens_valid_after=cutoff,
                kept_session_id=kept,
            )
        return None

    def link_uuid(self, email, real_uuid):
        if email in self.tiers and real_uuid not in self.tiers:
            self.tiers[real_uuid] = self.tiers.pop(email)
            if email in self.banned:
                self.banned.discard(email)
                self.banned.add(real_uuid)

    def record_signup(self, *a, **k):
        pass

    def set_tier(self, *a, **k):
        pass


@pytest.fixture
def store(monkeypatch):
    s = _FakeStore()
    monkeypatch.setattr(users, "get_user_store", lambda: s)
    return s


class TestEffectiveTier:
    def test_banned_keeps_tier(self, store):
        store.tiers["u1"] = "member"
        store.banned.add("u1")
        assert effective_tier("u1", {"app_metadata": {"tier": "pending"}}) == "member"
        assert auth.account_state("u1", {}) == ("member", True)
        assert auth.is_banned("u1") is True
        assert auth.is_banned("ghost") is False

    def test_local_member_beats_jwt_pending(self, store):
        store.tiers["u1"] = "member"
        assert effective_tier("u1", {"app_metadata": {"tier": "pending"}}) == "member"

    def test_no_local_record_uses_jwt(self, store):
        assert effective_tier("u1", {"app_metadata": {"tier": "platform_admin"}}) == "platform_admin"

    def test_default_pending(self, store):
        assert effective_tier("u1", {}) == "pending"

    def test_store_error_is_neither_a_tier_nor_a_ban(self, store):
        store.raises = True
        with pytest.raises(auth.AccountStoreUnavailable):
            effective_tier("u1", {"app_metadata": {"tier": "platform_admin"}})
        with pytest.raises(auth.AccountStoreUnavailable):
            auth.is_banned("u1")


@pytest.fixture
def client(monkeypatch, store):
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth, "JWT_SECRET", SECRET)
    app = FastAPI()
    app.add_middleware(AuthMiddleware)

    @app.get("/api/member")
    def member(request: Request):
        require_tier(request, "member")
        return {"tier": request.state.user.tier}

    return TestClient(app)


def _get(client, tier):
    return client.get("/api/member", headers={"Authorization": f"Bearer {_token(tier)}"})


class TestMiddleware:
    def test_local_banned_blocks_despite_jwt_member(self, client, store):
        store.tiers["u1"] = "member"
        store.banned.add("u1")
        r = _get(client, "member")
        assert r.status_code == 403
        assert r.json()["code"] == "banned"

    def test_local_member_allowed_despite_jwt_pending(self, client, store):
        store.tiers["u1"] = "member"
        r = _get(client, "pending")
        assert r.status_code == 200
        assert r.json()["tier"] == "member"

    def test_pending_forbidden_on_member_endpoint(self, client, store):
        store.tiers["u1"] = "pending"
        assert _get(client, "member").status_code == 403

    def test_bootstrap_platform_admin_without_local_record(self, client):
        r = _get(client, "platform_admin")
        assert r.status_code == 200
        assert r.json()["tier"] == "platform_admin"

    def test_store_error_fails_closed(self, client, store):
        store.raises = True
        r = _get(client, "member")
        assert r.status_code == 503
        assert "suspended" not in r.text and "code" not in r.json()

    def test_email_keyed_record_linked_before_tier(self, client, store):
        # Legacy invite signup: local record keyed by email, approved to member,
        # but the JWT still says pending. The first request must see "member".
        store.tiers["u@example.com"] = "member"
        r = _get(client, "pending")
        assert r.status_code == 200
        assert r.json()["tier"] == "member"
        assert "u1" in store.tiers and "u@example.com" not in store.tiers

    def test_email_keyed_banned_blocked_on_first_request(self, client, store):
        store.tiers["u@example.com"] = "member"
        store.banned.add("u@example.com")
        r = _get(client, "member")
        assert r.status_code == 403
        assert r.json()["code"] == "banned"

    def test_invite_consume_not_public(self, client):
        assert client.post("/api/auth/invite/consume").status_code == 401


class TestTokenCutoff:
    CUTOFF = int(time.time()) - 100

    def _call(self, client, token):
        return client.get("/api/member", headers={"Authorization": f"Bearer {token}"})

    @pytest.mark.parametrize(
        "claims, status",
        [
            ({"iat": CUTOFF - 1, "session_id": "other"}, 401),
            ({"iat": CUTOFF, "session_id": "other"}, 401),
            ({"iat": CUTOFF}, 401),
            ({}, 401),
            ({"iat": CUTOFF + 1, "session_id": "other"}, 200),
            ({"iat": CUTOFF, "session_id": "kept"}, 200),
        ],
    )
    def test_older_same_second_newer_and_exempt(self, client, store, claims, status):
        store.tiers["u1"] = "member"
        store.cutoffs["u1"] = (self.CUTOFF, "kept")
        r = self._call(client, _token("member", **claims))
        assert r.status_code == status
        if status == 401:
            assert r.json() == {"detail": "Session ended. Please sign in again.", "code": "session_revoked"}

    def test_cached_token_is_refused_on_the_next_request(self, client, store):
        store.tiers["u1"] = "member"
        token = _token("member", iat=self.CUTOFF, session_id="other")
        assert self._call(client, token).status_code == 200
        assert token in auth._jwt_cache
        store.cutoffs["u1"] = (self.CUTOFF, "kept")
        assert self._call(client, token).status_code == 401

    def test_ban_wins_over_a_cached_revoked_token(self, client, store):
        store.tiers["u1"] = "member"
        token = _token("member", iat=self.CUTOFF)
        assert self._call(client, token).status_code == 200
        store.banned.add("u1")
        store.cutoffs["u1"] = (self.CUTOFF, "")
        r = self._call(client, token)
        assert r.status_code == 403 and r.json()["code"] == "banned"

    def test_tier_overlay_without_a_token_is_not_refused(self, store):
        store.tiers["u1"] = "member"
        store.cutoffs["u1"] = (self.CUTOFF, "")
        assert effective_tier("u1", {"app_metadata": {}}) == "member"


class _FakeWS:
    def __init__(self, token):
        self.token = token
        self.closed = None

    async def receive_text(self):
        return json.dumps({"type": "auth", "token": self.token})

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)

    async def accept(self):
        pass


class TestWebSocket:
    def test_banned_user_closed(self, monkeypatch, store):
        from web.api import ws

        monkeypatch.setattr(auth, "AUTH_ENABLED", True)
        monkeypatch.setattr(auth, "JWT_SECRET", SECRET)
        store.tiers["u1"] = "member"
        store.banned.add("u1")
        sock = _FakeWS(_token("member"))
        asyncio.run(ws.websocket_endpoint(sock))
        assert sock.closed == (4003, "Account suspended")

    def test_manager_closes_existing_user_socket(self):
        from web.api.ws import ConnectionManager

        async def exercise():
            manager = ConnectionManager()
            sock = _FakeWS(_token("member"))
            assert await manager.connect(sock, user_id="u1")
            await manager.close_user("u1", 4003)
            assert sock.closed == (4003, "Account suspended")
            assert manager.connection_count == 0

        asyncio.run(exercise())

    def test_ban_between_initial_check_and_registration_closes_socket(self, monkeypatch):
        from web.api import ws

        monkeypatch.setattr(auth, "AUTH_ENABLED", True)
        monkeypatch.setattr(auth, "JWT_SECRET", SECRET)
        states = iter([("member", False), ("member", True)])
        monkeypatch.setattr(auth, "account_state", lambda *_: next(states))
        monkeypatch.setattr("web.api.orgs.get_org_store", lambda: SimpleNamespace(list_user_orgs=lambda _uid: []))

        class Manager:
            def __init__(self):
                self.registered = False
                self.disconnected = False

            async def connect(self, sock, **kwargs):
                self.registered = True
                await sock.accept()
                return True

            async def disconnect_async(self, sock):
                self.disconnected = True

        manager = Manager()
        monkeypatch.setattr(ws, "manager", manager)
        sock = _FakeWS(_token("member"))
        asyncio.run(ws.websocket_endpoint(sock))
        assert manager.registered and manager.disconnected
        assert sock.closed == (4003, "Account suspended")

    def test_store_error_asks_the_client_to_reconnect(self, monkeypatch, store):
        from web.api import ws

        monkeypatch.setattr(auth, "AUTH_ENABLED", True)
        monkeypatch.setattr(auth, "JWT_SECRET", SECRET)
        store.raises = True
        sock = _FakeWS(_token("member"))
        asyncio.run(ws.websocket_endpoint(sock))
        assert sock.closed == (1013, "Try again later")  # 4003 would stop live updates for good


class TestRateLimit:
    def _app(self):
        from web.api.rate_limit import RateLimitMiddleware

        app = FastAPI()
        app.add_middleware(RateLimitMiddleware)

        @app.post("/api/auth/forgot-password")
        @app.post("/api/auth/login")
        @app.post("/api/auth/confirmed")
        def auth_route():
            return {"ok": True}

        return TestClient(app)

    def test_auth_rate_key_is_the_resolved_client_not_raw_xff(self, monkeypatch):
        from starlette.requests import Request

        from web.api.rate_limit import _client_ip

        # Even a value that used to configure proxy trust must not make the raw header count.
        monkeypatch.setenv("CK_TRUSTED_PROXIES", "0.0.0.0/0,::/0")

        def request(peer, forwarded):
            return Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/",
                    "headers": [(b"x-forwarded-for", forwarded.encode())],
                    "client": (peer, 1234) if peer else None,
                    "server": ("test", 80),
                    "scheme": "http",
                    "query_string": b"",
                }
            )

        assert _client_ip(request("10.1.2.3", "203.0.113.8")) == "10.1.2.3"
        assert _client_ip(request("::1", "2001:db8::9")) == "::1"
        assert _client_ip(request(None, "203.0.113.8")) == "unknown"

    @pytest.fixture(autouse=True)
    def _fresh(self, monkeypatch):
        from web.api import rate_limit

        monkeypatch.setattr(rate_limit, "_auth_counter", rate_limit._SlidingWindow())
        monkeypatch.setattr(rate_limit, "_request_counter", rate_limit._SlidingWindow())

    def test_forgot_password_rate_limited(self, monkeypatch):
        monkeypatch.delenv("CK_AUTH_RATE_LIMIT", raising=False)
        c = self._app()
        codes = [c.post("/api/auth/forgot-password").status_code for _ in range(11)]
        assert codes[:10] == [200] * 10
        assert codes[10] == 429

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("CK_AUTH_RATE_LIMIT", "2")
        c = self._app()
        codes = [c.post("/api/auth/forgot-password").status_code for _ in range(3)]
        assert codes == [200, 200, 429]

    def test_auth_endpoint_buckets_are_independent(self, monkeypatch):
        monkeypatch.setenv("CK_AUTH_RATE_LIMIT", "2")
        client = self._app()
        assert [client.post("/api/auth/login").status_code for _ in range(2)] == [200, 200]
        assert client.post("/api/auth/login").status_code == 429
        assert client.post("/api/auth/confirmed").status_code == 200

    def test_bad_env_falls_back(self, monkeypatch):
        from web.api import rate_limit

        monkeypatch.setenv("CK_AUTH_RATE_LIMIT", "abc")
        assert rate_limit._auth_rate_limit() == 10
