"""The /ws auth handshake: the token travels in the first message, never the URL."""

import time

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from web.api import auth, ws
from web.api.session_cookies import access_cookie_name

SECRET = "test-secret-key-that-is-long-enough-for-hs256"


def _token(secret: str = SECRET, ttl: int = 3600, sub: str = "u1") -> str:
    claims = {
        "sub": sub,
        "aud": "authenticated",
        "exp": int(time.time()) + ttl,
        "app_metadata": {"tier": "member"},
    }
    return jwt.encode(claims, secret, algorithm="HS256")


@pytest.fixture
def manager(monkeypatch):
    manager = ws.ConnectionManager()
    monkeypatch.setattr(ws, "manager", manager)
    return manager


@pytest.fixture
def client(manager):
    app = FastAPI()
    app.websocket("/ws")(ws.websocket_endpoint)
    return TestClient(app)


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth, "JWT_SECRET", SECRET)
    monkeypatch.setattr(auth, "account_state", lambda *_: ("member", False))
    monkeypatch.setattr("web.api.orgs.get_org_store", lambda: type("_O", (), {"list_user_orgs": lambda self, _: []})())


def _close_of(sock) -> tuple[int, str]:
    with pytest.raises(WebSocketDisconnect) as closed:
        sock.receive_json()
    return closed.value.code, closed.value.reason


def test_first_message_token_registers(client, manager, auth_on):
    with client.websocket_connect("/ws") as sock:
        assert manager.connection_count == 0
        sock.send_json({"type": "auth", "token": _token()})
        assert sock.receive_json()["type"] == "ready"
        assert [c.user_id for c in manager._connections] == ["u1"]
    assert manager.connection_count == 0
    assert ws._pending_auth == 0


@pytest.mark.parametrize(
    "first",
    [
        "not json",
        "[]",
        '{"type": "ping"}',
        '{"type": "auth"}',
        '{"type": "auth", "token": ""}',
        '{"type": "auth", "token": 5}',
    ],
)
def test_missing_token_closed(client, manager, auth_on, first):
    with client.websocket_connect("/ws") as sock:
        sock.send_text(first)
        assert _close_of(sock) == (4001, "Missing token")
    assert manager.connection_count == 0


SITE = {"Host": "ck.example", "Origin": "https://ck.example"}


def _with_cookie(headers, token=None):
    return {**headers, "Cookie": f"{access_cookie_name()}={token or _token()}"}


def test_session_cookie_is_used_for_an_empty_token(client, manager, auth_on):
    with client.websocket_connect("/ws", headers=_with_cookie(SITE)) as sock:
        sock.send_json({"type": "auth", "token": ""})
        assert sock.receive_json()["type"] == "ready"
        assert [c.user_id for c in manager._connections] == ["u1"]


def test_another_deployments_cookie_is_not_used(client, manager, auth_on, monkeypatch):
    main = _with_cookie(SITE, _token(sub="main-user"))["Cookie"]
    monkeypatch.setenv("CK_SITE_URL", "https://beta.ck.example")
    own = _with_cookie(SITE)["Cookie"]
    with client.websocket_connect("/ws", headers={**SITE, "Cookie": f"{own}; {main}"}) as sock:
        sock.send_json({"type": "auth", "token": ""})
        assert sock.receive_json()["type"] == "ready"
        assert [c.user_id for c in manager._connections] == ["u1"]


@pytest.mark.parametrize("origin", ["https://evil.example", "null", None])
def test_session_cookie_from_another_site_is_refused(client, manager, auth_on, origin):
    headers = {"Host": "ck.example"} | ({"Origin": origin} if origin else {})
    with client.websocket_connect("/ws", headers=_with_cookie(headers)) as sock:
        sock.send_json({"type": "auth", "token": ""})
        assert _close_of(sock) == (4001, "Missing token")
    assert manager.connection_count == 0


@pytest.mark.parametrize("first", ["not json", '{"type": "ping"}', '{"type": "auth"}', '{"type": "auth", "token": 5}'])
def test_session_cookie_still_needs_an_auth_message(client, manager, auth_on, first):
    with client.websocket_connect("/ws", headers=_with_cookie(SITE)) as sock:
        sock.send_text(first)
        assert _close_of(sock) == (4001, "Missing token")


def test_silent_client_with_a_session_cookie_times_out(client, manager, auth_on, monkeypatch):
    monkeypatch.setattr(ws, "AUTH_TIMEOUT_SECONDS", 0.05)
    with client.websocket_connect("/ws", headers=_with_cookie(SITE)) as sock:
        assert _close_of(sock) == (4001, "Missing token")


def test_message_token_wins_over_the_session_cookie(client, manager, auth_on):
    with client.websocket_connect("/ws", headers=_with_cookie(SITE)) as sock:
        sock.send_json({"type": "auth", "token": "garbage"})
        assert _close_of(sock) == (4001, "Invalid token")


def test_binary_first_frame_closed(client, manager, auth_on):
    with client.websocket_connect("/ws") as sock:
        sock.send_bytes(b"\x00")
        assert _close_of(sock) == (4001, "Missing token")


@pytest.mark.parametrize(
    "token",
    ["garbage", _token(secret="another-secret-that-is-long-enough-too"), _token(ttl=-60), _token(sub="")],
)
def test_invalid_token_closed(client, manager, auth_on, token):
    with client.websocket_connect("/ws") as sock:
        sock.send_json({"type": "auth", "token": token})
        assert _close_of(sock) == (4001, "Invalid token")
    assert manager.connection_count == 0


def test_silent_client_times_out(client, manager, auth_on, monkeypatch):
    monkeypatch.setattr(ws, "AUTH_TIMEOUT_SECONDS", 0.05)
    with client.websocket_connect("/ws") as sock:
        assert _close_of(sock) == (4001, "Missing token")
    assert manager.connection_count == 0
    assert ws._pending_auth == 0


def test_query_token_not_accepted(client, manager, auth_on, monkeypatch):
    monkeypatch.setattr(ws, "AUTH_TIMEOUT_SECONDS", 0.05)
    with client.websocket_connect(f"/ws?token={_token()}") as sock:
        assert _close_of(sock) == (4001, "Missing token")
    assert manager.connection_count == 0


def test_pending_sockets_are_capped(client, manager, auth_on, monkeypatch):
    monkeypatch.setattr(ws, "MAX_TOTAL_CONNECTIONS", 1)
    monkeypatch.setattr(ws, "_pending_auth", 1)
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/ws"):
            pass
    assert closed.value.code == 4029


def test_connection_limit_applies_after_auth(client, manager, auth_on):
    manager.MAX_CONNECTIONS_PER_USER = 1
    with client.websocket_connect("/ws") as first:
        first.send_json({"type": "auth", "token": _token()})
        assert first.receive_json()["type"] == "ready"
        with client.websocket_connect("/ws") as second:
            second.send_json({"type": "auth", "token": _token()})
            assert _close_of(second) == (4029, "Too many connections")


def test_no_auth_mode_needs_no_message(client, manager, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    with client.websocket_connect("/ws") as sock:
        assert sock.receive_json()["type"] == "ready"
        assert [c.is_admin for c in manager._connections] == [True]
        # The client still sends its auth message; it is ignored.
        sock.send_json({"type": "auth", "token": ""})
    assert manager.connection_count == 0
