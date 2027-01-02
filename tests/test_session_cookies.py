"""Browser sessions in HttpOnly cookies (web/api/session_cookies.py)."""

import hashlib
import io
import json
import logging
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from web.api import auth as auth_core
from web.api import gotrue_admin, node_tokens, session_cookies
from web.api.gotrue_admin import GoTrueError
from web.api.routes import auth as auth_routes
from web.api.routes import nodes as node_routes
from web.api.users import UserStore

SECRET = "test-secret-key-that-is-long-enough-for-hs256"
UID = "5b0e6f0e-0000-4000-8000-000000000001"
SITE = "https://ck.example"


def _names(host):
    suffix = hashlib.sha256(host.encode()).hexdigest()[:8]
    return f"ck_access_{suffix}", f"ck_refresh_{suffix}"


ACCESS, REFRESH = _names("ck.example")
COOKIE_MODE = {"X-CK-Session": "cookie", "Origin": SITE}
LOGIN = {"email": "a@example.com", "password": "pw-123456"}


def _token(session_id="sess-a", ttl=3600, **extra):
    now = int(time.time())
    claims = {
        "sub": UID,
        "email": "a@example.com",
        "aud": "authenticated",
        "role": "authenticated",
        "iat": now - 60,
        "exp": now + ttl,
        "session_id": session_id,
        "app_metadata": {"tier": "member"},
        **extra,
    }
    return jwt.encode(claims, SECRET, algorithm="HS256")


def _session(session_id="sess-a", refresh="refresh-1", **extra):
    return {
        "access_token": _token(session_id, **extra),
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_in": 3600,
        "expires_at": int(time.time()) + 3600,
        "user": {"id": UID, "email": "a@example.com", "app_metadata": {"tier": "member"}},
    }


class GoTrue:
    """Answers the refresh endpoint and records what the API asked for."""

    def __init__(self):
        self.refresh = _session("sess-a", "refresh-2")
        self.seen = []
        self.logouts = []
        self.logout_exc = None

    def urlopen(self, req, timeout=None):
        self.seen.append(json.loads(req.data)["refresh_token"])
        if isinstance(self.refresh, Exception):
            raise self.refresh
        return io.BytesIO(json.dumps(self.refresh).encode())

    def logout(self, token, *, scope="others"):
        if self.logout_exc:
            raise self.logout_exc
        try:
            jwt.decode(token, SECRET, algorithms=["HS256"], audience="authenticated")
        except jwt.InvalidTokenError:
            raise GoTrueError(403, '{"error_code":"bad_jwt"}') from None
        self.logouts.append((token, scope))


def _http_error(status):
    return urllib.error.HTTPError("http://gotrue", status, "no", {}, io.BytesIO(b"{}"))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "CK_COOKIE_SECURE",
        "CK_MEDIA_COOKIE_SECURE",
        "CK_COOKIE_DOMAIN",
        "CKWEB_FILE_BASE",
        "CK_CORS_ORIGINS",
        "SITE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CK_SITE_URL", SITE)


@pytest.fixture
def env(monkeypatch):
    from web.api import rate_limit

    store, gotrue = UserStore(), GoTrue()
    store.record_signup(UID, "a@example.com")
    store.set_tier(UID, "member")
    monkeypatch.setattr(rate_limit, "_password_change_counter", rate_limit._SlidingWindow())
    monkeypatch.setattr(auth_core, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth_core, "JWT_SECRET", SECRET)
    monkeypatch.setattr(auth_routes, "AUTH_ENABLED", True)
    monkeypatch.setattr(auth_routes, "get_user_store", lambda: store)
    monkeypatch.setattr("web.api.users.get_user_store", lambda: store)
    monkeypatch.setattr(urllib.request, "urlopen", gotrue.urlopen)
    monkeypatch.setattr(gotrue_admin, "logout", gotrue.logout)
    monkeypatch.setattr(gotrue_admin, "password_grant", lambda *_: _session())
    monkeypatch.setattr(gotrue_admin, "verify_token_hash", lambda *_: _session())
    auth_core._jwt_cache.clear()

    app = FastAPI(docs_url=None)
    app.add_middleware(auth_core.AuthMiddleware)
    app.include_router(auth_routes.router)
    app.include_router(node_routes.router)

    @app.get("/api/thing")
    @app.post("/api/thing")
    @app.get("/api/preview/thing")
    @app.get("/docs")
    def thing(request: Request):
        user = request.state.user
        return {"user_id": user and user.user_id}

    return SimpleNamespace(app=app, client=TestClient(app, base_url=SITE), gotrue=gotrue, store=store)


def _cookies(response):
    """Set-Cookie headers as {(name, domain): attributes}."""
    out = {}
    for line in response.headers.get_list("set-cookie"):
        pair, *attrs = line.split("; ")
        name, value = pair.split("=", 1)
        parsed = {"value": value.strip('"')}
        for attr in attrs:
            key, _, val = attr.partition("=")
            parsed[key.lower()] = val or True
        out[name, parsed.get("domain")] = parsed
    return out


def _signed_in(env, **extra):
    env.client.cookies.set(ACCESS, _token(**extra))
    return env.client


# ── Sign-in ──────────────────────────────────────────────────────────


def test_login_in_cookie_form(env):
    r = env.client.post("/api/auth/login", json=LOGIN, headers=COOKIE_MODE)
    assert r.status_code == 200
    assert "access_token" not in r.text and "refresh_token" not in r.text
    assert r.json()["user"]["id"] == UID and r.json()["expires_at"] > time.time()

    cookies = _cookies(r)
    access, refresh = cookies[ACCESS, None], cookies[REFRESH, None]
    for cookie in (access, refresh):
        assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "lax"
    assert access["path"] == "/" and access["max-age"] == "3600"
    assert refresh["path"] == "/api/auth" and refresh["max-age"] == str(30 * 86400)
    assert refresh["value"] == "refresh-1"

    assert env.client.get("/api/thing").json() == {"user_id": UID}
    assert env.client.get("/api/auth/me").json()["authenticated"] is True


def test_login_without_the_header_is_unchanged(env):
    r = env.client.post("/api/auth/login", json=LOGIN)
    assert r.json()["refresh_token"] == "refresh-1" and r.json()["access_token"]
    assert "set-cookie" not in r.headers


def test_login_on_a_lan_address_over_http(env, monkeypatch):
    monkeypatch.setenv("CKWEB_FILE_BASE", "files.ck.example")
    client = TestClient(env.app, base_url="http://192.168.1.20:3000")
    headers = {"X-CK-Session": "cookie", "Origin": "http://192.168.1.20:3000"}
    r = client.post("/api/auth/login", json=LOGIN, headers=headers)
    cookies = _cookies(r)
    assert set(cookies) == {(ACCESS, None), (REFRESH, None)}
    assert not any("secure" in c for c in cookies.values())
    assert client.get("/api/thing").status_code == 200


def test_long_signup_text_still_fits_in_a_cookie(env, monkeypatch):
    session = _session(user_metadata={"use_case": "x" * 6000}, amr=[{"method": "password"}])
    assert len(session["access_token"]) > 8000
    monkeypatch.setattr(gotrue_admin, "password_grant", lambda *_: session)
    r = env.client.post("/api/auth/login", json=LOGIN, headers=COOKIE_MODE)
    value = _cookies(r)[ACCESS, None]["value"]
    assert len(value) < 1000

    def claims(token):
        return jwt.decode(token, SECRET, algorithms=["HS256"], audience="authenticated")

    expected = claims(session["access_token"])
    del expected["user_metadata"]
    assert claims(value) == expected
    assert env.client.get("/api/thing").status_code == 200


def test_a_token_with_a_foreign_signature_is_never_signed(env, monkeypatch):
    forged = jwt.encode({"sub": UID}, "another-secret-that-is-long-enough-too", algorithm="HS256")
    monkeypatch.setattr(gotrue_admin, "password_grant", lambda *_: {**_session(), "access_token": forged})
    r = env.client.post("/api/auth/login", json=LOGIN, headers=COOKIE_MODE)
    assert r.status_code == 500 and "set-cookie" not in r.headers


def test_verify_signup_in_both_forms(env):
    body = {"token_hash": "h", "type": "signup"}
    r = env.client.post("/api/auth/verify", json=body)
    assert r.json()["refresh_token"] == "refresh-1" and "set-cookie" not in r.headers
    assert "expires_at" not in r.json()

    r = env.client.post("/api/auth/verify", json=body, headers=COOKIE_MODE)
    assert "access_token" not in r.text and "refresh_token" not in r.text
    assert r.json()["type"] == "signup" and r.json()["expires_at"] > time.time()
    assert env.client.get("/api/thing").status_code == 200


# ── Cookie attributes ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "site, files, setting, host, domain",
    [
        (SITE, "", "", "ck.example", None),
        (SITE, "files.ck.example", "", "ck.example", "ck.example"),
        (SITE, "https://files.ck.example:8443/", "", "ck.example", "ck.example"),
        (SITE, "files.ck.example", "", "192.168.1.20", None),
        (SITE, "files.ck.example", "", "evilck.example", None),
        (SITE, "ck.example", "", "ck.example", None),
        ("https://www.ck.example", "files.ck.example", "", "www.ck.example", None),
        ("https://www.ck.example", "files.ck.example", ".CK.example", "www.ck.example", "ck.example"),
        (SITE, "", "other.example", "ck.example", None),
        (SITE, "", "https://CK.example", "ck.example", "ck.example"),
        (SITE, "", "ck.example:443", "ck.example", "ck.example"),
    ],
)
def test_cookie_domain(monkeypatch, site, files, setting, host, domain):
    monkeypatch.setenv("CK_SITE_URL", site)
    monkeypatch.setenv("CKWEB_FILE_BASE", files)
    monkeypatch.setenv("CK_COOKIE_DOMAIN", setting)
    request = SimpleNamespace(url=SimpleNamespace(hostname=host))
    assert session_cookies.cookie_domain(request) == domain


def test_only_the_access_cookie_reaches_the_file_host(env, monkeypatch):
    monkeypatch.setenv("CKWEB_FILE_BASE", "files.ck.example")
    cookies = _cookies(env.client.post("/api/auth/login", json=LOGIN, headers=COOKIE_MODE))
    assert set(cookies) == {(ACCESS, None), (ACCESS, "ck.example"), (REFRESH, None)}
    assert cookies[ACCESS, None]["max-age"] == "0"  # no second cookie of the same name
    assert cookies[ACCESS, "ck.example"]["max-age"] == "3600"

    # The page is on the site, the upload and the preview go to the file host.
    files = TestClient(env.app, base_url="https://files.ck.example")
    files.cookies.set(ACCESS, cookies[ACCESS, "ck.example"]["value"])
    assert files.post("/api/thing", headers={"Origin": SITE}).status_code == 200
    assert files.get("/api/preview/thing").status_code == 200


@pytest.mark.parametrize(
    "general, media, scheme, secure",
    [
        ("", "", "https", True),
        ("", "", "http", False),
        ("true", "false", "http", True),
        ("false", "true", "https", False),
        ("", "true", "http", True),
        ("auto", "true", "http", False),
    ],
)
def test_cookie_secure(monkeypatch, general, media, scheme, secure):
    monkeypatch.setenv("CK_COOKIE_SECURE", general)
    monkeypatch.setenv("CK_MEDIA_COOKIE_SECURE", media)
    assert session_cookies.cookie_secure(SimpleNamespace(url=SimpleNamespace(scheme=scheme))) is secure


@pytest.mark.parametrize(
    "files, setting, warns",
    [
        ("", "", False),
        ("files.ck.example", "", False),
        ("files.other.example", "", True),
        ("files.other.example", "ck.example", True),
        ("ck.example", "", False),
        ("", "ck.example:443", False),
        ("", "other.example", True),
        ("", "*.ck.example", True),
    ],
)
def test_startup_warning_for_a_domain_that_does_not_fit(monkeypatch, caplog, files, setting, warns):
    monkeypatch.setattr(auth_core, "AUTH_ENABLED", True)
    monkeypatch.setenv("CKWEB_FILE_BASE", files)
    monkeypatch.setenv("CK_COOKIE_DOMAIN", setting)
    caplog.set_level(logging.WARNING, logger="web.api.session_cookies")
    app = FastAPI()
    app.add_middleware(auth_core.AuthMiddleware)
    with TestClient(app):  # startup only, no request
        assert ("CK_COOKIE_DOMAIN" in caplog.text) is warns


# ── Requests from other sites ────────────────────────────────────────


@pytest.mark.parametrize(
    "origin",
    [None, "null", "https://evil.example", "https://ck.example.evil.example", "https://ck.example:8443", "x:y"],
)
def test_cookie_write_needs_our_origin(env, origin):
    client = _signed_in(env)
    headers = {"Origin": origin} if origin else {}
    r = client.post("/api/thing", headers=headers)
    assert r.status_code == 403 and r.json()["code"] == "bad_origin"
    assert client.get("/api/thing", headers=headers).status_code == 200
    bearer = {"Authorization": f"Bearer {_token()}"}
    assert client.post("/api/thing", headers={**headers, **bearer}).status_code == 200


@pytest.mark.parametrize("path", ["login", "verify", "refresh", "logout"])
def test_public_auth_routes_check_the_origin_too(env, path):
    headers = {"X-CK-Session": "cookie", "Origin": "https://evil.example"}
    r = env.client.post(f"/api/auth/{path}", json=LOGIN, headers=headers)
    assert r.status_code == 403 and r.json()["code"] == "bad_origin" and "set-cookie" not in r.headers


def test_refresh_cookie_alone_is_checked(env):
    env.client.cookies.set(REFRESH, "refresh-1")
    assert env.client.post("/api/auth/refresh").json()["code"] == "bad_origin"
    assert env.gotrue.seen == []


def test_another_site_cannot_sign_the_browser_out(env):
    # The browser sends no Lax cookie here, but would obey the Set-Cookie answer.
    r = env.client.post("/api/auth/logout", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and "set-cookie" not in r.headers


@pytest.mark.parametrize(
    "host, origin, allowed",
    [
        ("ck.example", "http://ck.example", True),  # TLS proxy in front
        ("ck.example:443", "https://ck.example", True),
        ("[::1]:3000", "http://[::1]:3000", True),
        ("files.ck.example", SITE, True),
        ("localhost:3000", "http://localhost:3200", False),
        ("ck.example", "https://ck.example:bad", False),
        ("ck.example", "file://ck.example", False),
        ("ck.example", "*", False),
    ],
)
def test_origin_allowed(monkeypatch, host, origin, allowed):
    monkeypatch.setenv("CK_CORS_ORIGINS", f"*,{SITE}")
    assert session_cookies.origin_allowed(SimpleNamespace(headers={"Host": host, "Origin": origin})) is allowed


@pytest.mark.parametrize(
    "scheme, host, origin, allowed",
    [
        ("https", "ck.example", "https://ck.example", True),
        ("https", "ck.example", "http://ck.example", False),
        ("wss", "ck.example", "https://ck.example", True),
        ("wss", "ck.example", "http://ck.example", False),
        # Behind a TLS proxy without CK_EDGE_TRUSTED_PROXIES the API sees http/ws.
        ("http", "ck.example", "https://ck.example", True),
        ("ws", "ck.example", "https://ck.example", True),
        ("http", "ck.example", "http://ck.example", True),
        ("http", "localhost:3000", "http://localhost:3000", True),
    ],
)
def test_origin_allowed_scheme(monkeypatch, scheme, host, origin, allowed):
    monkeypatch.setenv("CK_ENVIRONMENT", "production")
    monkeypatch.setenv("CK_SITE_URL", SITE)
    conn = SimpleNamespace(url=SimpleNamespace(scheme=scheme), headers={"Host": host, "Origin": origin})
    assert session_cookies.origin_allowed(conn) is allowed


def test_http_origin_rejected_on_https_cookie_write(env, monkeypatch):
    monkeypatch.setenv("CK_ENVIRONMENT", "production")
    client = _signed_in(env)
    r = client.post("/api/thing", headers={"Origin": "http://ck.example"})
    assert r.status_code == 403 and r.json()["code"] == "bad_origin"


def test_https_origin_allowed_behind_untrusted_proxy(env, monkeypatch):
    monkeypatch.setenv("CK_ENVIRONMENT", "production")
    proxy_client = TestClient(env.app, base_url="http://ck.example")
    proxy_client.cookies.set(ACCESS, _token())
    r = proxy_client.post("/api/thing", headers={"Origin": SITE})
    assert r.status_code == 200


# ── What a cookie opens ──────────────────────────────────────────────


def test_bearer_wins_over_the_cookie(env):
    client = _signed_in(env)
    assert client.get("/api/thing", headers={"Authorization": "Bearer garbage"}).status_code == 401
    assert client.get("/api/preview/thing", headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_preview_order_is_session_then_media_cookie(env):
    other = auth_core.UserContext("media-user", tier="member")
    client = env.client
    client.cookies.set("ck_media", auth_core._encode_media_token(other))
    assert client.get("/api/preview/thing").json() == {"user_id": "media-user"}
    assert client.get("/api/thing").status_code == 401
    assert _signed_in(env).get("/api/preview/thing").json() == {"user_id": UID}


def test_docs_and_profile_accept_the_cookie(env, monkeypatch):
    monkeypatch.setattr(auth_core, "PUBLIC_PATHS", auth_core.PUBLIC_PATHS - {"/docs"})
    client = _signed_in(env)
    assert client.get("/docs").json() == {"user_id": UID}
    orgs = SimpleNamespace(get_personal_org=lambda _uid: None)
    monkeypatch.setattr("web.api.orgs.get_org_store", lambda: orgs)
    r = client.patch("/api/auth/me", json={"name": "New"}, headers={"Origin": SITE})
    assert r.status_code == 200 and env.store.get_user(UID).name == "New"


def test_ban_and_password_cutoff_apply_to_the_cookie(env):
    client = _signed_in(env)
    env.store.revoke_tokens(UID, "sess-other")
    assert client.get("/api/thing").json()["code"] == "session_revoked"
    env.store.revoke_tokens(UID, "sess-a")
    assert client.get("/api/thing").status_code == 200
    env.store.ban_user(UID, "admin", "spam")
    assert client.get("/api/thing").json()["code"] == "banned"


def test_cookie_never_authenticates_a_node_call(env, monkeypatch):
    monkeypatch.setattr(node_routes, "_AUTH_TOKEN", "node-secret")
    client, url = _signed_in(env), "/api/nodes/n1/heartbeat"
    assert client.post(url, json={}, headers={"Origin": SITE}).status_code == 401
    # An agent sends its own token, and needs no Origin.
    node = SimpleNamespace(org_id="o1", created_by=None, node_id="n1", token="node-token", token_hash="h")
    accept = lambda _self, token, **_kw: node if token == "node-token" else None  # noqa: E731
    monkeypatch.setattr(node_tokens.NodeTokenStore, "validate", accept)
    agent = client.post(url, json={}, headers={"Authorization": "Bearer node-token"})
    assert agent.status_code not in (401, 403)


# ── Two deployments, one browser ────────────────────────────────────

BETA = "https://beta.ck.example"


@pytest.fixture
def beta(env, monkeypatch):
    """The API as the deployment on a subdomain of ck.example."""
    monkeypatch.setenv("CK_SITE_URL", BETA)
    return TestClient(env.app, base_url=BETA)


def _both(first, second):
    return {"Cookie": "; ".join(f"{name}={value}" for name, value in (first, second)), "Origin": BETA}


@pytest.mark.parametrize("secret", [SECRET, "the-main-site-has-its-own-secret-0123456789"])
@pytest.mark.parametrize("parent_last", [True, False])
def test_main_site_cookie_does_not_reach_into_a_subdomain(beta, secret, parent_last):
    main_user = {"sub": "main-user", "aud": "authenticated", "exp": int(time.time()) + 3600}
    main = (ACCESS, jwt.encode(main_user, secret, algorithm="HS256"))

    # Sign in on the subdomain, then send what a browser would: its cookie and the main site's.
    r = beta.post("/api/auth/login", json=LOGIN, headers={**COOKIE_MODE, "Origin": BETA})
    own = next((name, c["value"]) for (name, _), c in _cookies(r).items() if name.startswith("ck_access"))
    beta.cookies.clear()
    headers = _both(own, main) if parent_last else _both(main, own)
    assert beta.get("/api/thing", headers=headers).json() == {"user_id": UID}
    assert beta.get("/api/auth/me", headers=headers).json()["user_id"] == UID
    assert beta.post("/api/thing", headers=headers).json() == {"user_id": UID}

    # The main site's session alone opens nothing here.
    assert beta.get("/api/thing", headers={"Cookie": f"{ACCESS}={main[1]}"}).status_code == 401


def test_main_site_cookie_does_not_block_previews_on_a_subdomain(beta):
    media = ("ck_media", auth_core._encode_media_token(auth_core.UserContext("media-user", tier="member")))
    headers = _both((ACCESS, "unusable"), media)
    assert beta.get("/api/preview/thing", headers=headers).json() == {"user_id": "media-user"}


def test_unusable_session_cookie_falls_back_to_the_media_cookie(env):
    client, url = env.client, "/api/preview/thing"
    client.cookies.set("ck_media", auth_core._encode_media_token(auth_core.UserContext("media-user", tier="member")))
    client.cookies.set(ACCESS, _token(ttl=-5))
    assert client.get(url).json() == {"user_id": "media-user"}
    env.store.revoke_tokens(UID, "sess-other")
    client.cookies.set(ACCESS, _token())
    assert client.get(url).json() == {"user_id": "media-user"}
    client.cookies.set("ck_media", "garbage")
    r = client.get(url)
    assert r.status_code == 401 and r.json()["code"] == "session_revoked"


def test_cookie_names_come_from_the_settings(env, monkeypatch):
    # Every replica and every address of one deployment must use the same names.
    monkeypatch.setenv("CK_SITE_URL", "https://CK.example:443/")
    assert (session_cookies.access_cookie_name(), session_cookies.refresh_cookie_name()) == (ACCESS, REFRESH)
    lan = TestClient(env.app, base_url="http://192.168.1.20:3000")
    headers = {"X-CK-Session": "cookie", "Origin": "http://192.168.1.20:3000"}
    assert set(_cookies(lan.post("/api/auth/login", json=LOGIN, headers=headers))) == {(ACCESS, None), (REFRESH, None)}
    assert lan.get("/api/thing").status_code == 200


# ── Refresh ──────────────────────────────────────────────────────────


def test_refresh_from_the_cookie_never_returns_tokens(env):
    env.client.cookies.set(REFRESH, "refresh-1")
    r = env.client.post("/api/auth/refresh", headers={"Origin": SITE})
    assert r.status_code == 200 and env.gotrue.seen == ["refresh-1"]
    assert "access_token" not in r.text and "refresh_token" not in r.text and r.json()["expires_at"]
    cookies = _cookies(r)
    assert cookies[REFRESH, None]["value"] == "refresh-2"
    assert cookies[REFRESH, None]["max-age"] == str(30 * 86400)


def test_refresh_header_is_unchanged_for_scripts(env):
    r = env.client.post("/api/auth/refresh", headers={"X-Refresh-Token": "refresh-1"})
    assert r.json()["refresh_token"] == "refresh-2" and r.json()["access_token"]
    assert "set-cookie" not in r.headers
    assert env.client.post("/api/auth/refresh").status_code == 400


def test_old_session_is_converted_to_cookies(env):
    r = env.client.post("/api/auth/refresh", headers={**COOKIE_MODE, "X-Refresh-Token": "old"})
    assert env.gotrue.seen == ["old"] and "access_token" not in r.text
    assert env.client.get("/api/thing").status_code == 200


def test_refresh_without_any_token_ends_a_cookie_session(env):
    assert env.client.post("/api/auth/refresh", headers=COOKIE_MODE).status_code == 401


@pytest.mark.parametrize(
    "answer, status",
    [
        (_http_error(400), 401),
        (_http_error(403), 401),
        (_http_error(429), 502),
        (_http_error(500), 502),
        (urllib.error.URLError("refused"), 502),
        ({}, 502),
    ],
)
def test_refresh_failures(env, answer, status):
    env.gotrue.refresh = answer
    env.client.cookies.set(REFRESH, "refresh-1")
    r = env.client.post("/api/auth/refresh", headers=COOKIE_MODE)
    assert r.status_code == status
    assert "set-cookie" not in r.headers  # another tab may have just stored newer ones


def test_refresh_keeps_the_session_when_the_user_store_is_down(env, monkeypatch):
    def down(_uid):
        raise RuntimeError("down")

    monkeypatch.setattr(env.store, "get_user", down)
    r = env.client.post("/api/auth/refresh", headers={"X-Refresh-Token": "refresh-1"})
    assert r.status_code == 503


# ── Sign-out ─────────────────────────────────────────────────────────

CLEARED = {(ACCESS, None), (ACCESS, "ck.example"), (REFRESH, None), ("ck_media", None)}


def _assert_cleared(response):
    assert response.status_code == 204
    cookies = _cookies(response)
    assert set(cookies) == CLEARED and all(c["max-age"] == "0" for c in cookies.values())
    assert cookies[REFRESH, None]["path"] == "/api/auth"
    assert cookies["ck_media", None]["path"] == "/api/preview"


@pytest.fixture
def split_host(monkeypatch):
    monkeypatch.setenv("CKWEB_FILE_BASE", "files.ck.example")


def test_logout_ends_only_this_gotrue_session(env, split_host):
    token = _token()
    env.client.cookies.set(ACCESS, token)
    _assert_cleared(env.client.post("/api/auth/logout", headers={"Origin": SITE}))
    assert env.gotrue.logouts == [(token, "local")] and env.gotrue.seen == []


@pytest.mark.parametrize("expired", [True, False])
def test_logout_after_the_access_token_expired(env, split_host, expired):
    if expired:
        env.client.cookies.set(ACCESS, _token(ttl=-5))
    env.client.cookies.set(REFRESH, "refresh-1")
    _assert_cleared(env.client.post("/api/auth/logout", headers={"Origin": SITE}))
    assert env.gotrue.seen == ["refresh-1"]
    assert env.gotrue.logouts == [(env.gotrue.refresh["access_token"], "local")]


@pytest.mark.parametrize("by_cookie", [True, False])
def test_logout_when_the_token_expired_but_is_still_cached(env, split_host, by_cookie):
    token = _token(ttl=-5)
    auth_core._jwt_cache[token] = (time.time(), jwt.decode(token, options={"verify_signature": False}))
    headers = {"Origin": SITE}
    if by_cookie:
        headers["Cookie"] = f"{ACCESS}={token}; {REFRESH}=refresh-1"
    else:
        headers |= {"Authorization": f"Bearer {token}", "X-Refresh-Token": "refresh-1"}
    _assert_cleared(env.client.post("/api/auth/logout", headers=headers))
    assert env.gotrue.seen == ["refresh-1"]
    assert env.gotrue.logouts == [(env.gotrue.refresh["access_token"], "local")]


def test_logout_clears_cookies_when_gotrue_fails(env, split_host):
    env.gotrue.logout_exc = GoTrueError(0, "refused")
    _assert_cleared(_signed_in(env).post("/api/auth/logout", headers={"Origin": SITE}))
    env.gotrue.refresh = _http_error(400)
    env.client.cookies.clear()
    env.client.cookies.set(REFRESH, "old")
    _assert_cleared(env.client.post("/api/auth/logout", headers={"Origin": SITE}))


# ── Password change ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "by_cookie, mode, cookie_form", [(True, {}, True), (False, COOKIE_MODE, True), (False, {}, False)]
)
def test_rotated_password_session_uses_the_callers_form(env, monkeypatch, by_cookie, mode, cookie_form):
    grants = [_session("temp"), _session("sess-new", "refresh-new")]
    monkeypatch.setattr(gotrue_admin, "password_grant", lambda *_: grants.pop(0))
    used = []
    monkeypatch.setattr(gotrue_admin, "set_password", lambda token, _pw: used.append(token))
    answers = [GoTrueError(401, "session gone")]

    def logout(*_a, **_k):
        if answers:
            raise answers.pop()

    monkeypatch.setattr(gotrue_admin, "logout", logout)
    monkeypatch.setattr("web.api.audit.audit_log", lambda *a, **k: None)
    token = _token()
    headers = {"Origin": SITE, **mode}
    if by_cookie:
        env.client.cookies.set(ACCESS, token)
    else:
        headers["Authorization"] = f"Bearer {token}"
    body = {"current_password": "old-pw-123", "password": "new-pw-1234"}
    r = env.client.put("/api/auth/password", json=body, headers=headers)
    assert r.status_code == 200 and r.json()["other_sessions_revoked"] is True
    assert used == [token]
    if cookie_form:
        assert "access_token" not in r.text and "refresh_token" not in r.text
        assert _cookies(r)[REFRESH, None]["value"] == "refresh-new"
    else:
        assert r.json()["refresh_token"] == "refresh-new" and "set-cookie" not in r.headers
