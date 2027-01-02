"""Sentry events must never carry a session token."""

import json
import time
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import auth as auth_core
from web.api import sentry_setup, session_cookies
from web.api.routes import auth as auth_routes

sentry_sdk = pytest.importorskip("sentry_sdk")

SECRET = "test-secret-key-that-is-long-enough-for-hs256"
REFRESH_TOKEN = "live-refresh-token-5f1c"
NEW_REFRESH_TOKEN = "next-refresh-token-77aa"


def _access_token(secret):
    claims = {"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 3600}
    return jwt.encode(claims, secret, algorithm="HS256")


@pytest.fixture
def events(monkeypatch):
    """The repo's init_sentry(), sending everything to a list."""
    sent = []

    class Capture(sentry_sdk.Transport):
        def capture_envelope(self, envelope):
            sent.extend(item.payload.json for item in envelope.items if item.payload.json)

    real_init = sentry_sdk.init
    monkeypatch.setattr(
        sentry_sdk, "init", lambda **kw: real_init(**{**kw, "transport": Capture, "traces_sample_rate": 1.0})
    )
    monkeypatch.setattr(sentry_setup, "SENTRY_DSN", "https://key@sentry.invalid/1")
    sentry_setup.init_sentry()
    assert sentry_sdk.get_client().is_active()
    yield sent
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


@pytest.fixture
def client(events, monkeypatch):
    monkeypatch.setattr(auth_core, "JWT_SECRET", SECRET)
    monkeypatch.setenv("CK_GOTRUE_INTERNAL_URL", "http://127.0.0.1:1")  # nothing listens here
    app = FastAPI()
    app.include_router(auth_routes.router)
    return TestClient(app, raise_server_exceptions=False)


def _store_down(_uid):
    raise RuntimeError("down")


@pytest.mark.parametrize("by_cookie", [True, False])
@pytest.mark.parametrize("status", [502, 503, 500])
def test_failed_refresh_reports_no_token(client, events, monkeypatch, status, by_cookie):
    access = _access_token(SECRET if status != 500 else "another-secret-that-is-long-enough-too")
    session = {"access_token": access, "refresh_token": NEW_REFRESH_TOKEN, "user": {"id": "u1"}}
    get_user = _store_down if status == 503 else lambda _uid: None
    monkeypatch.setattr(auth_routes, "get_user_store", lambda: SimpleNamespace(get_user=get_user))
    if status != 502:
        monkeypatch.setattr(auth_routes, "_refresh_grant", lambda _token: session)

    bearer = _access_token("bearer-token-secret-that-is-long-enough")
    headers = {"X-CK-Session": "cookie", "Authorization": f"Bearer {bearer}", "x-ck-future-token": "future-5d2e"}
    if by_cookie:
        headers["Cookie"] = f"{session_cookies.refresh_cookie_name()}={REFRESH_TOKEN}"
    else:
        headers["X-Refresh-Token"] = REFRESH_TOKEN
    assert client.post("/api/auth/refresh", headers=headers).status_code == status

    sentry_sdk.flush()
    assert any("exception" in e for e in events)
    assert any(e.get("type") == "transaction" for e in events)
    text = json.dumps(events)
    for token in (REFRESH_TOKEN, NEW_REFRESH_TOKEN, access, bearer, "future-5d2e"):
        assert text.count(token) == 0


def test_secret_headers_are_removed_in_any_case():
    headers = {"AUTHORIZATION": "a", "cookie": "b", "X-Refresh-TOKEN": "c", "X-CK-New-Token": "d", "X-CK-Session": "e"}
    event = {"request": {"headers": headers, "url": "/x"}}
    cleaned = sentry_setup._drop_secret_headers(event, {})
    assert cleaned["request"] == {"headers": {"X-CK-Session": "e"}, "url": "/x"}
    assert sentry_setup._drop_secret_headers({"message": "no request"}, {}) == {"message": "no request"}
