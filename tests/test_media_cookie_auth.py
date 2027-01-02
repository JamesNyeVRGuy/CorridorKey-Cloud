"""Tests for scoped browser media authentication."""

from __future__ import annotations

import time
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

from web.api import auth as auth_module
from web.api import org_isolation
from web.api.auth import MEDIA_COOKIE_ISSUER, MEDIA_COOKIE_NAME, MEDIA_COOKIE_PATH, AuthMiddleware
from web.api.routes import auth as routes_auth
from web.api.routes import preview as preview_route

TEST_SECRET = "test_media_cookie_secret_long_enough_123"


def _session_token(user_id: str = "user-a", *, email: str = "") -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": user_id,
            "email": email,
            "aud": "authenticated",
            "iat": now,
            "exp": now + 3600,
            "app_metadata": {"tier": "member", "org_ids": ["org-a"]},
        },
        TEST_SECRET,
        algorithm="HS256",
    )


@pytest.fixture
def media_client(monkeypatch, tmp_path):
    monkeypatch.setattr(auth_module, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth_module, "JWT_SECRET", TEST_SECRET)
    monkeypatch.setattr(routes_auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(org_isolation, "AUTH_ENABLED", True)
    monkeypatch.setenv("CK_MEDIA_COOKIE_SECURE", "false")
    auth_module._jwt_cache.clear()
    org_isolation.set_base_clips_dir(str(tmp_path))

    class OrgStore:
        @staticmethod
        def list_user_orgs(user_id: str):
            assert user_id == "user-a"
            return [SimpleNamespace(org_id="org-a")]

    monkeypatch.setattr(org_isolation, "get_org_store", lambda: OrgStore())
    monkeypatch.setattr("web.api.users.get_user_store", lambda: SimpleNamespace(get_user=lambda _uid: None))
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(routes_auth.router)

    @app.get("/api/preview/test")
    def preview(request: Request):
        return {"user_id": request.state.user.user_id}

    @app.get("/api/preview/test/alpha-hint")
    def alpha_hint_preview(request: Request):
        return {"user_id": request.state.user.user_id}

    @app.get("/api/preview/{org_id}/clip")
    def org_preview(request: Request, org_id: str):
        org_isolation.validate_clip_access(request, str(tmp_path / org_id / "clip"))
        return {"allowed": True}

    @app.post("/api/preview/test")
    def preview_post():
        return {"changed": True}

    @app.get("/api/protected")
    def protected(request: Request):
        return {"user_id": request.state.user.user_id}

    return TestClient(app)


def test_media_cookie_is_short_lived_http_only_and_required(media_client):
    response = media_client.post("/api/auth/media-cookie", headers={"Authorization": f"Bearer {_session_token()}"})
    assert response.status_code == 204
    set_cookie = response.headers["set-cookie"].lower()
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie
    assert f"path={MEDIA_COOKIE_PATH}" in set_cookie
    assert "secure" not in set_cookie
    assert "max-age=900" in set_cookie
    assert media_client.get("/api/preview/test").json() == {"user_id": "user-a"}
    assert media_client.get("/api/preview/test/alpha-hint").json() == {"user_id": "user-a"}

    claims = jwt.decode(
        media_client.cookies.get(MEDIA_COOKIE_NAME),
        TEST_SECRET,
        algorithms=["HS256"],
        audience="ck_media",
        issuer=MEDIA_COOKIE_ISSUER,
    )
    assert claims["scope"] == "media"
    assert claims["aud"] == "ck_media"
    assert claims["exp"] - claims["iat"] == 900
    assert "refresh_token" not in claims

    media_client.cookies.clear()
    assert media_client.get("/api/preview/test").status_code == 401
    assert (
        media_client.get("/api/preview/test", headers={"Authorization": f"Bearer {_session_token()}"}).status_code
        == 200
    )


def test_media_cookie_obeys_org_isolation_and_is_not_general_api_auth(media_client):
    media_token = auth_module._encode_media_token(auth_module.UserContext("user-a", tier="member", org_ids=["org-a"]))
    media_client.cookies.set(MEDIA_COOKIE_NAME, media_token, path=MEDIA_COOKIE_PATH)
    assert media_client.get("/api/preview/org-a/clip").status_code == 200
    assert media_client.get("/api/preview/org-b/clip").status_code == 403
    assert media_client.get("/api/protected").status_code == 401
    assert media_client.get("/api/clips/test").status_code == 401
    assert media_client.get("/api/clips/test/alpha-hint").status_code == 401
    assert media_client.post("/api/preview/test").status_code == 401


def test_expired_media_cookie_and_legacy_query_token_are_rejected(media_client):
    now = int(time.time())
    expired = jwt.encode(
        {
            "sub": "user-a",
            "aud": "ck_media",
            "iss": MEDIA_COOKIE_ISSUER,
            "scope": "media",
            "iat": now - 120,
            "exp": now - 60,
        },
        TEST_SECRET,
        algorithm="HS256",
    )
    media_client.cookies.set(MEDIA_COOKIE_NAME, expired, path=MEDIA_COOKIE_PATH)
    assert media_client.get("/api/preview/test").status_code == 401
    media_client.cookies.clear()
    assert media_client.get(f"/api/preview/test?token={_session_token()}").status_code == 401


def test_logout_clears_media_cookie(media_client):
    media_client.cookies.set(MEDIA_COOKIE_NAME, "opaque", path=MEDIA_COOKIE_PATH)
    response = media_client.post("/api/auth/media-cookie/clear")
    assert response.status_code == 204
    cleared = response.headers["set-cookie"].lower()
    assert f"{MEDIA_COOKIE_NAME}=" in cleared
    assert f"path={MEDIA_COOKIE_PATH}" in cleared
    assert "max-age=0" in cleared


def test_preview_responses_are_private_and_bypass_cloudflare():
    headers = preview_route._preview_headers('"etag"')
    assert headers["Cache-Control"].startswith("private,")
    assert headers["Cloudflare-CDN-Cache-Control"] == "no-store"
    assert headers["Vary"] == "Cookie"


def test_cookie_secure_defaults_to_https_and_allows_local_override(monkeypatch):
    https_request = StarletteRequest(
        {
            "type": "http",
            "scheme": "https",
            "path": "/api/auth/media-cookie",
            "query_string": b"",
            "server": ("example.test", 443),
            "headers": [],
        }
    )
    monkeypatch.delenv("CK_MEDIA_COOKIE_SECURE", raising=False)
    assert routes_auth._media_cookie_secure(https_request)
    monkeypatch.setenv("CK_MEDIA_COOKIE_SECURE", "false")
    assert not routes_auth._media_cookie_secure(https_request)


@pytest.mark.parametrize("session_id, status", [("sess-a", 200), ("sess-b", 401), (None, 401)])
def test_media_cookie_follows_the_password_cutoff(media_client, monkeypatch, session_id, status):
    record = SimpleNamespace(tier="member", banned_at=0.0, tokens_valid_after=time.time() + 1, kept_session_id="sess-a")
    monkeypatch.setattr("web.api.users.get_user_store", lambda: SimpleNamespace(get_user=lambda _uid: record))
    claims = {"session_id": session_id} if session_id else {}
    user = auth_module.UserContext("user-a", tier="member", org_ids=["org-a"], raw_claims=claims)
    media_client.cookies.set(MEDIA_COOKIE_NAME, auth_module._encode_media_token(user), path=MEDIA_COOKIE_PATH)
    assert media_client.get("/api/preview/test").status_code == status


def test_media_cookie_minted_after_a_cutoff_keeps_the_age_of_its_token(media_client, monkeypatch):
    now = int(time.time())
    record = SimpleNamespace(tier="member", banned_at=0.0, tokens_valid_after=now - 5, kept_session_id="")
    monkeypatch.setattr("web.api.users.get_user_store", lambda: SimpleNamespace(get_user=lambda _uid: record))
    user = auth_module.UserContext("user-a", tier="member", org_ids=["org-a"], raw_claims={"iat": now - 60})
    token = auth_module._encode_media_token(user)
    media_client.cookies.set(MEDIA_COOKIE_NAME, token, path=MEDIA_COOKIE_PATH)
    assert media_client.get("/api/preview/test").status_code == 401

    claims = jwt.decode(token, TEST_SECRET, algorithms=["HS256"], audience="ck_media")
    assert claims["exp"] - claims["iat"] == 900 and claims["iat"] >= now
