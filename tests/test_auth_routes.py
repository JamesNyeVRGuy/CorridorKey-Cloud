"""Tests for auth/admin routes with the GoTrue admin client mocked."""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import gotrue_admin
from web.api.auth import AccountStoreUnavailable, is_banned
from web.api.gotrue_admin import GoTrueError
from web.api.routes import admin as admin_routes
from web.api.routes import auth as auth_routes
from web.api.routes.auth import AuthError
from web.api.tier_guard import require_admin
from web.api.users import UserStore

UID = str(uuid.uuid4())
AUDIT: list = []


def test_turnstile_rejects_missing_token_when_configured(monkeypatch):
    monkeypatch.setattr(auth_routes, "_TURNSTILE_SECRET", "test-secret")
    with pytest.raises(AuthError, match="CAPTCHA verification required"):
        auth_routes._verify_captcha("")


def test_turnstile_rejects_invalid_token_when_configured(monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import patch

    @contextmanager
    def rejected(*_args, **_kwargs):
        class Response:
            def read(self):
                return b'{"success": false, "error-codes": ["invalid-input-response"]}'

        yield Response()

    monkeypatch.setattr(auth_routes, "_TURNSTILE_SECRET", "test-secret")
    with patch("urllib.request.urlopen", rejected), pytest.raises(AuthError, match="CAPTCHA verification failed"):
        auth_routes._verify_captcha("invalid")


def test_turnstile_is_skipped_when_secret_is_unset(monkeypatch):
    monkeypatch.setattr(auth_routes, "_TURNSTILE_SECRET", "")
    auth_routes._verify_captcha("")


class FakeGoTrue:
    def __init__(self):
        self.calls = []
        self.create_result = {"id": UID}
        self.create_exc = None
        self.grants = []  # queue of dicts or exceptions
        self.link_exc = None
        self.verify_exc = None
        self.link_calls = []
        self.confirmed = True
        self.password_exc = None
        self.logout_exc = None  # exception or queue of dicts/exceptions
        self.logout_calls = []
        self.get_user_exc = None
        self.users = {}  # uid -> dict
        self.confirm_exc = None
        self.delete_exc = None
        self.lookup = {}  # email -> GoTrue UUID for find_user_id_by_email

    def find_user_id_by_email(self, email):
        self.calls.append(("find_user_id_by_email", email))
        return self.lookup.get(email.lower())

    def create_user(self, email, password, *, confirmed, app_metadata=None, user_metadata=None):
        self.calls.append(("create_user", email, confirmed))
        if self.create_exc:
            raise self.create_exc
        return self.create_result

    def delete_user(self, uid):
        self.calls.append(("delete_user", uid))
        if self.delete_exc:
            raise self.delete_exc

    def confirm_email(self, uid):
        self.calls.append(("confirm_email", uid))
        if self.confirm_exc:
            raise self.confirm_exc

    def password_grant(self, email, password):
        self.calls.append(("password_grant", email))
        r = self.grants.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def generate_token_hash(self, link_type, email):
        self.calls.append(("generate_link", link_type, email))
        self.link_calls.append((link_type, email))
        if self.link_exc:
            raise self.link_exc
        return "HASH123"

    def verify_token_hash(self, link_type, token_hash):
        self.calls.append(("verify", link_type, token_hash))
        if self.verify_exc:
            raise self.verify_exc
        return {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600, "user": {"id": UID}}

    def email_confirmed(self, uid):
        self.calls.append(("email_confirmed", uid))
        return self.confirmed

    def set_password(self, token, pw):
        self.calls.append(("set_password", token))
        self.last_password = pw
        if self.password_exc:
            raise self.password_exc

    def update_user(self, uid, **fields):
        self.calls.append(("update_user", uid, tuple(sorted(fields))))
        if "password" in fields:
            self.last_password = fields["password"]
            if self.password_exc:
                raise self.password_exc
        return {"id": uid}

    def logout(self, token, *, scope="others"):
        self.calls.append(("logout", token, scope))
        self.logout_calls.append((token, scope))
        exc = self.logout_exc
        if isinstance(exc, list):
            exc = exc.pop(0) if exc else None
        if isinstance(exc, Exception):
            raise exc

    def get_user(self, uid):
        self.calls.append(("get_user", uid))
        if self.get_user_exc:
            raise self.get_user_exc
        return self.users.get(uid, {})

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def env(migrated_postgres, tmp_path, monkeypatch):
    from web.api import rate_limit

    auth_routes._resend_cooldowns.clear()
    monkeypatch.setattr(rate_limit, "_password_change_counter", rate_limit._SlidingWindow())

    store = UserStore()
    fake = FakeGoTrue()
    for name in (
        "create_user",
        "delete_user",
        "confirm_email",
        "password_grant",
        "generate_token_hash",
        "verify_token_hash",
        "email_confirmed",
        "set_password",
        "update_user",
        "logout",
        "get_user",
        "find_user_id_by_email",
    ):
        monkeypatch.setattr(gotrue_admin, name, getattr(fake, name))
    monkeypatch.setattr(gotrue_admin, "service_key", lambda: "svc")
    monkeypatch.setattr(auth_routes, "AUTH_ENABLED", True)
    monkeypatch.setattr("web.api.auth.JWT_SECRET", "test-secret-for-reset-tickets-0123456789")
    monkeypatch.setattr("web.api.redis_client.get_redis", lambda: None)
    auth_routes._used_reset_tickets.clear()
    monkeypatch.setattr(auth_routes, "get_user_store", lambda: store)
    monkeypatch.setattr(admin_routes, "get_user_store", lambda: store)
    monkeypatch.setattr("web.api.users.get_user_store", lambda: store)

    app = FastAPI()
    app.include_router(auth_routes.router)
    app.include_router(admin_routes.router)

    class Admin:
        user_id = "admin-1"

    app.dependency_overrides[require_admin] = lambda: None
    monkeypatch.setattr(admin_routes, "get_current_user", lambda request: Admin())
    monkeypatch.setattr(admin_routes, "audit_from_request", lambda *a, **k: None)
    monkeypatch.setattr(admin_routes, "get_org_store", lambda: _FakeOrgs())
    monkeypatch.setattr("web.api.orgs.get_org_store", lambda: _FakeOrgs())
    monkeypatch.setattr("web.api.audit.audit_log", lambda *a, **k: AUDIT.append((a, k)))
    AUDIT.clear()
    monkeypatch.delenv("CK_REQUIRE_EMAIL_CONFIRMATION", raising=False)
    yield TestClient(app), fake, store


class _FakeOrgs:
    def ensure_personal_org(self, *a, **k):
        class _Org:
            org_id = "o1"

        return _Org()


REG = {"email": "a@example.com", "password": "pw-123456", "name": "A"}


def _make_invite(token="tok"):
    from web.api.database import get_storage

    storage = get_storage()
    storage.save_invite_token(token, {"created_at": 1.0, "used": False, "used_by": None})
    return storage


SIGNUP = {**REG, "invite_token": "tok"}


def test_invite_consume_gone(env):
    client, *_ = env
    assert client.post("/api/auth/invite/consume?token=x&email=a@b.com").status_code == 410


LOGIN = {"email": "a@example.com", "password": "pw-123456"}
UNCONFIRMED = GoTrueError(400, '{"error_description":"Email not confirmed"}')
BAD_PW = GoTrueError(400, '{"error_description":"Invalid login credentials"}')


def _grant(tier="pending"):
    return {"access_token": "t", "user": {"id": UID, "app_metadata": {"tier": tier}}}


def test_login_self_heal_confirms_and_retries(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    fake.grants = [UNCONFIRMED, _grant()]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 200
    assert fake.names() == ["password_grant", "confirm_email", "password_grant"]


def test_login_no_self_heal_for_banned(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    store.ban_user(UID, "admin-1", "spam")
    fake.grants = [UNCONFIRMED]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 403 and r.json()["code"] == "banned"
    assert "confirm_email" not in fake.names()


def test_login_no_self_heal_for_unknown(env):
    client, fake, store = env
    fake.grants = [UNCONFIRMED]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 401 and r.json()["detail"] == "Invalid email or password."
    assert "confirm_email" not in fake.names()


def test_login_wrong_password_unconfirmed_still_401(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    fake.grants = [UNCONFIRMED, BAD_PW]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 401 and r.json()["detail"] == "Invalid email or password."


def test_login_wrong_password_plain(env):
    client, fake, store = env
    fake.grants = [BAD_PW]
    assert client.post("/api/auth/login", json=LOGIN).status_code == 401


def test_login_overlays_local_tier(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    store.set_tier(UID, "member")
    fake.grants = [_grant("pending")]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.json()["user"]["app_metadata"]["tier"] == "member"


def _tier_unreadable(monkeypatch):
    """Only the last lookup, the one for the tier, hits an unreachable database."""

    def unavailable(_user_id, _claims):
        raise AccountStoreUnavailable

    monkeypatch.setattr("web.api.auth.account_state", unavailable)


def test_login_and_me_answer_503_when_the_tier_cannot_be_read(env, monkeypatch):
    """Not "pending": that sends a confirmed member to the confirm-your-email page."""
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    store.set_tier(UID, "member")
    fake.grants = [_grant("member")]
    headers = _as_user(monkeypatch)
    _tier_unreadable(monkeypatch)
    login = client.post("/api/auth/login", json=LOGIN)
    assert login.status_code == 503
    assert "access_token" not in login.text
    assert client.get("/api/auth/me", headers=headers).status_code == 503


def test_approve_alias_activates_without_overwriting_approval(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    r = client.post(f"/api/admin/users/{UID}/approve")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "approved" and body["user"]["tier"] == "member"
    assert store.get_user(UID).tier == "member"
    assert fake.names().count("confirm_email") == 1


def test_approve_alias_unknown_user_404(env):
    client, _, _ = env
    assert client.post("/api/admin/users/ghost/approve").status_code == 404


# --- Legacy email-keyed records (pre-fix invite signups stored user_id = email) ---

LEGACY_EMAIL = "a@example.com"


def _legacy_record(store, tier="pending"):
    store.record_signup(LEGACY_EMAIL, LEGACY_EMAIL)
    if tier != "pending":
        store.set_tier(LEGACY_EMAIL, tier)


def test_login_self_heal_email_keyed_record(env):
    client, fake, store = env
    _legacy_record(store)
    fake.lookup = {LEGACY_EMAIL: UID}
    fake.grants = [UNCONFIRMED, _grant()]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 200, r.text
    assert ("confirm_email", UID) in fake.calls
    assert ("confirm_email", LEGACY_EMAIL) not in fake.calls
    assert store.get_user(UID) is not None
    assert store.get_user(LEGACY_EMAIL) is None


def test_login_self_heal_email_keyed_unresolvable_is_generic_401(env):
    client, fake, store = env
    _legacy_record(store)
    fake.grants = [UNCONFIRMED]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 401 and r.json()["detail"] == "Invalid email or password."
    assert "confirm_email" not in fake.names()


def test_login_self_heal_store_error_is_generic_401(env, monkeypatch):
    client, fake, store = env

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "get_user_by_email", boom)
    fake.grants = [UNCONFIRMED]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 401 and r.json()["detail"] == "Invalid email or password."


def test_set_tier_email_keyed_record_confirms_uuid(env, monkeypatch):
    client, fake, store = env
    _legacy_record(store)
    fake.lookup = {LEGACY_EMAIL: UID}
    monkeypatch.setattr("web.api.gpu_credits.STARTER_CREDITS", 0)
    r = client.post(f"/api/admin/users/{LEGACY_EMAIL}/tier", json={"tier": "member"})
    assert r.status_code == 200, r.text
    assert ("confirm_email", UID) in fake.calls
    assert store.get_user(UID).tier == "member"


# --- Signup rollback robustness ---


def _boom(*a, **k):
    raise RuntimeError("db down")


def test_find_user_id_by_email_pages_and_ignores_case(monkeypatch):
    import io
    import json as _json

    pages = {
        1: [{"id": f"id-{i}", "email": f"u{i}@x.com"} for i in range(100)],
        2: [{"id": UID, "email": "A@Example.com"}],
    }
    seen = []

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        page = int(req.full_url.split("page=")[1].split("&")[0])
        seen.append((req.get_method(), page))
        return _Resp(_json.dumps({"users": pages.get(page, [])}).encode())

    monkeypatch.setattr(gotrue_admin, "_urlopen", fake_urlopen)
    monkeypatch.setattr(gotrue_admin, "service_key", lambda: "svc")
    assert gotrue_admin.find_user_id_by_email("a@example.com") == UID
    assert seen == [("GET", 1), ("GET", 2)]
    assert gotrue_admin.find_user_id_by_email("nobody@example.com") is None


# --- auth v2: open signup, email confirmation, reset ---


@pytest.fixture
def mail(monkeypatch):
    sent = []
    monkeypatch.setattr("web.api.email._SMTP_HOST", "smtp.test")
    monkeypatch.setattr("web.api.email._FROM_EMAIL", "noreply@test")
    monkeypatch.setattr(
        "web.api.email.send_email", lambda to, subj, html, text=None: sent.append((to, subj, text)) or True
    )
    return sent


def _confirm_on(monkeypatch):
    monkeypatch.setenv("CK_REQUIRE_EMAIL_CONFIRMATION", "true")


def test_signup_flag_off_activates_immediately(env):
    client, fake, store = env
    r = client.post("/api/auth/signup", json=REG)
    assert r.status_code == 201 and r.json() == {"status": "active"}
    assert ("create_user", "a@example.com", True) in fake.calls
    rec = store.get_user(UID)
    assert rec.tier == "member"
    assert any(a[0] == "user.activated" for a, _ in AUDIT)


def test_signup_flag_on_creates_unconfirmed_pending_and_mails(env, mail, monkeypatch):
    client, fake, store = env
    _confirm_on(monkeypatch)
    monkeypatch.setenv("CK_SITE_URL", "https://ck.test/")
    r = client.post("/api/auth/signup", json=REG)
    assert r.status_code == 201
    assert r.json() == {"status": "confirmation_required", "email": "a@example.com"}
    assert ("create_user", "a@example.com", False) in fake.calls
    assert store.get_user(UID).tier == "pending"
    assert fake.link_calls == [("signup", "a@example.com")]
    link = "https://ck.test/auth/confirm?token_hash=HASH123&type=signup"
    assert len(mail) == 1 and mail[0][0] == "a@example.com" and link in mail[0][2]


def test_signup_flag_on_without_smtp_refused(env, monkeypatch):
    client, fake, store = env
    _confirm_on(monkeypatch)
    monkeypatch.setattr("web.api.email._SMTP_HOST", "")
    r = client.post("/api/auth/signup", json=REG)
    assert r.status_code == 503 and r.json()["code"] == "smtp_not_configured"
    assert "create_user" not in fake.names()


def test_signup_without_invite_ok_and_profile_fields_stored(env):
    client, fake, store = env
    r = client.post("/api/auth/signup", json={**REG, "company": "<b>Acme</b>", "role": "vfx", "use_case": "keys"})
    assert r.status_code == 201
    rec = store.get_user(UID)
    assert (rec.company, rec.role, rec.use_case) == ("Acme", "vfx", "keys")


def test_register_is_alias(env):
    client, fake, store = env
    r = client.post("/api/auth/register", json=REG)
    assert r.status_code == 201 and r.json() == {"status": "active"}


def test_signup_email_taken_locally_and_in_gotrue(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    r = client.post("/api/auth/signup", json=REG)
    assert r.status_code == 409 and r.json()["code"] == "email_taken"
    store.delete_user(UID)
    fake.create_exc = GoTrueError(422, '{"msg":"A user with this email address has already been registered"}')
    r = client.post("/api/auth/signup", json=REG)
    assert r.status_code == 409 and r.json()["code"] == "email_taken"


def test_signup_weak_password(env):
    client, fake, _ = env
    r = client.post("/api/auth/signup", json={**REG, "password": "short"})
    assert r.status_code == 400 and r.json()["code"] == "weak_password"
    fake.create_exc = GoTrueError(422, '{"error_code":"weak_password","msg":"Password is too weak"}')
    r = client.post("/api/auth/signup", json=REG)
    assert r.status_code == 400 and r.json()["code"] == "weak_password"


def test_signup_captcha_failed_code(env, monkeypatch):
    client, fake, _ = env
    monkeypatch.setattr(auth_routes, "_TURNSTILE_SECRET", "s")
    r = client.post("/api/auth/signup", json=REG)
    assert r.status_code == 400 and r.json()["code"] == "captcha_failed"
    assert "create_user" not in fake.names()


def test_signup_without_service_key_500(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr(gotrue_admin, "service_key", lambda: "")
    assert client.post("/api/auth/signup", json=REG).status_code == 500


def test_signup_optional_invite_consumed_and_reverted(env, monkeypatch):
    client, fake, store = env
    storage = _make_invite()
    assert client.post("/api/auth/signup", json=SIGNUP).status_code == 201
    assert storage.get_invite_tokens()["tok"]["used"] is True
    assert client.post("/api/auth/signup", json={**SIGNUP, "email": "b@example.com"}).json()["code"] == "invalid_invite"

    storage2 = _make_invite("tok2")
    monkeypatch.setattr(store, "record_signup", _boom)
    r = client.post("/api/auth/signup", json={**SIGNUP, "email": "c@example.com", "invite_token": "tok2"})
    assert r.status_code == 502
    assert ("delete_user", UID) in fake.calls
    assert storage2.get_invite_tokens()["tok2"]["used"] is False


def test_signup_record_failure_deletes_gotrue_user(env, monkeypatch):
    client, fake, store = env
    monkeypatch.setattr(store, "record_signup", _boom)
    assert client.post("/api/auth/signup", json=REG).status_code == 502
    assert ("delete_user", UID) in fake.calls


def test_login_unconfirmed_flag_on_403_no_self_heal(env, monkeypatch):
    client, fake, store = env
    _confirm_on(monkeypatch)
    store.record_signup(UID, "a@example.com")
    fake.grants = [UNCONFIRMED]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 403
    assert r.json() == {
        "detail": "Please confirm your email address.",
        "code": "email_not_confirmed",
        "email": "a@example.com",
    }
    assert "confirm_email" not in fake.names()


def test_login_wrong_password_flag_on_stays_401(env, monkeypatch):
    client, fake, store = env
    _confirm_on(monkeypatch)
    store.record_signup(UID, "a@example.com")
    fake.grants = [BAD_PW]
    assert client.post("/api/auth/login", json=LOGIN).status_code == 401


def test_login_banned_refused(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    rec = store.get_user(UID)
    rec.banned_at = 1.0
    store.get_user = lambda uid: rec if uid == UID else None
    fake.grants = [_grant("member")]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 403 and r.json() == {"detail": "This account has been suspended.", "code": "banned"}


def test_login_activates_pending_confirmed_user(env, monkeypatch):
    client, fake, store = env
    _confirm_on(monkeypatch)
    store.record_signup(UID, "a@example.com")
    fake.grants = [_grant("pending")]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 200 and r.json()["user"]["app_metadata"]["tier"] == "member"
    assert store.get_user(UID).tier == "member"


def test_is_banned_accepts_record():
    class R:
        pass

    r = R()
    assert is_banned(r) is False
    r.banned_at = 5.0
    assert is_banned(r) is True
    r.banned_at = None
    assert is_banned(r) is False


def _as_user(monkeypatch, uid=UID):
    monkeypatch.setattr("web.api.auth._decode_jwt", lambda t: {"sub": uid, "email": "a@example.com"})
    return {"Authorization": "Bearer t"}


def test_confirmed_activates(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    r = client.post("/api/auth/confirmed", headers=_as_user(monkeypatch))
    assert r.status_code == 200
    assert r.json()["user"]["tier"] == "member" and r.json()["user"]["banned"] is False
    # idempotent: second call does not re-run side effects
    n = len(AUDIT)
    assert client.post("/api/auth/confirmed", headers=_as_user(monkeypatch)).status_code == 200
    assert len(AUDIT) == n


def test_confirmed_not_confirmed_409_and_requires_bearer(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    fake.confirmed = False
    r = client.post("/api/auth/confirmed", headers=_as_user(monkeypatch))
    assert r.status_code == 409 and r.json()["code"] == "email_not_confirmed"
    assert store.get_user(UID).tier == "pending"
    assert client.post("/api/auth/confirmed").status_code == 401


def test_confirmed_provider_error_log_is_sanitized(env, monkeypatch, caplog):
    client, _, store = env
    store.record_signup(UID, "a@example.com")
    error = GoTrueError(503, "provider response leaked@example.com")
    monkeypatch.setattr("web.api.routes.auth.gotrue_admin.email_confirmed", lambda _uid: (_ for _ in ()).throw(error))
    caplog.set_level("ERROR", logger="web.api.routes.auth")
    response = client.post("/api/auth/confirmed", headers=_as_user(monkeypatch))
    assert response.status_code == 502
    assert "leaked@example.com" not in caplog.text


def test_me_activates_confirmed_pending_and_reports_banned(env, monkeypatch):
    client, fake, store = env
    _confirm_on(monkeypatch)
    store.record_signup(UID, "a@example.com")
    r = client.get("/api/auth/me", headers=_as_user(monkeypatch))
    body = r.json()
    assert body["tier"] == "member" and body["banned"] is False and "queue_position" not in body


def test_me_refuses_banned(env, monkeypatch):
    client, _, store = env
    _confirm_on(monkeypatch)
    store.record_signup(UID, "a@example.com")
    store.ban_user(UID, "admin-1", "spam")
    r = client.get("/api/auth/me", headers=_as_user(monkeypatch))
    assert r.status_code == 403 and r.json()["code"] == "banned"
    assert store.get_user(UID).tier == "pending"


def test_activate_user_idempotent_preserves_approval_data(env):
    from web.api.users import activate_user

    _, _, store = env
    store.record_signup(UID, "a@example.com")
    store.set_tier(UID, "pending")
    rec = activate_user(UID)
    assert rec.tier == "member" and rec.approved_at > 0
    assert sum(1 for a, _ in AUDIT if a[0] == "user.activated") == 1
    first = rec.approved_at
    activate_user(UID)
    assert store.get_user(UID).approved_at == first
    assert sum(1 for a, _ in AUDIT if a[0] == "user.activated") == 1
    assert activate_user("nope") is None


def test_activate_user_keeps_existing_approved_fields(env):
    from web.api.users import activate_user

    _, _, store = env
    store.record_signup(UID, "a@example.com")
    store.set_tier(UID, "member", approved_by="old-admin")
    store.set_tier(UID, "pending")
    old = store.get_user(UID)
    activate_user(UID, actor="x")
    new = store.get_user(UID)
    assert new.tier == "member" and new.approved_at == old.approved_at and new.approved_by == "old-admin"


def test_resend_confirmation(env, mail):
    client, fake, store = env
    fake.confirmed = False
    store.record_signup(UID, "a@example.com")
    r = client.post("/api/auth/resend-confirmation", json={"email": "a@example.com"})
    assert r.status_code == 200 and r.json() == {"status": "sent"}
    assert len(mail) == 1
    first_link_count = len(fake.link_calls)
    assert client.post("/api/auth/resend-confirmation", json={"email": "a@example.com"}).json() == {"status": "sent"}
    assert len(fake.link_calls) == first_link_count and len(mail) == 1
    # unknown and already-confirmed (GoTrue 422) emails get the same answer, no mail
    assert client.post("/api/auth/resend-confirmation", json={"email": "x@example.com"}).json() == {"status": "sent"}
    fake.link_exc = GoTrueError(422, "email_exists")
    assert client.post("/api/auth/resend-confirmation", json={"email": "a@example.com"}).json() == {"status": "sent"}
    assert len(mail) == 1
    store.set_tier(UID, "member")
    fake.confirmed = True
    fake.link_exc = None
    client.post("/api/auth/resend-confirmation", json={"email": "a@example.com"})
    assert len(mail) == 1


def test_resend_provider_state_error_is_generic_and_keeps_cooldown(env, mail, monkeypatch, caplog):
    client, _, store = env
    store.record_signup(UID, "a@example.com")
    failure = GoTrueError(503, "provider response leaked@example.com")
    monkeypatch.setattr("web.api.routes.auth.gotrue_admin.email_confirmed", lambda _uid: (_ for _ in ()).throw(failure))
    caplog.set_level("WARNING", logger="web.api.routes.auth")
    assert auth_routes._gotrue_confirmed(UID) is None
    response = client.post("/api/auth/resend-confirmation", json={"email": "a@example.com"})
    assert response.status_code == 200 and response.json() == {"status": "sent"}
    assert not mail and "a@example.com" in auth_routes._resend_cooldowns
    assert "leaked@example.com" not in caplog.text
    repeated = client.post("/api/auth/resend-confirmation", json={"email": "a@example.com"})
    assert repeated.status_code == 200 and not mail


def test_resend_confirmation_503_without_smtp(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr("web.api.email._SMTP_HOST", "")
    r = client.post("/api/auth/resend-confirmation", json={"email": "a@example.com"})
    assert r.status_code == 503 and r.json()["code"] == "smtp_not_configured"


def test_refresh_refuses_banned_user(env, monkeypatch):
    import io
    import json
    import urllib.request

    client, _, store = env
    store.record_signup(UID, "a@example.com")
    store.ban_user(UID, "admin", "test")

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    payload = json.dumps({"access_token": "a", "refresh_token": "r", "user": {"id": UID}}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Response(payload))
    response = client.post("/api/auth/refresh", headers={"X-Refresh-Token": "refresh"})
    assert response.status_code == 403 and response.json() == {"code": "banned"}


def test_forgot_password_503_without_smtp(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr("web.api.email._SMTP_HOST", "")
    assert client.post("/api/auth/forgot-password", json={"email": "a@b.com"}).status_code == 503


def test_forgot_password_sends_recovery_link(env, mail, monkeypatch):
    client, fake, _ = env
    monkeypatch.setenv("CK_SITE_URL", "https://ck.test")
    assert client.post("/api/auth/forgot-password", json={"email": "a@b.com"}).json() == {"status": "sent"}
    assert fake.link_calls == [("recovery", "a@b.com")]
    assert "https://ck.test/auth/confirm?token_hash=HASH123&type=recovery" in mail[0][2]
    assert "gotrue" not in mail[0][2].lower()


def test_forgot_password_errors(env, mail):
    client, fake, _ = env
    fake.link_exc = GoTrueError(500, "boom")
    assert client.post("/api/auth/forgot-password", json={"email": "a@b.com"}).status_code == 502
    fake.link_exc = GoTrueError(404, "not found")
    r = client.post("/api/auth/forgot-password", json={"email": "x@b.com"})
    assert r.status_code == 200 and not mail


def test_forgot_password_smtp_failure_502(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr("web.api.email._SMTP_HOST", "smtp.test")
    monkeypatch.setattr("web.api.email._FROM_EMAIL", "noreply@test")
    monkeypatch.setattr("web.api.email.send_email", lambda *a, **k: False)
    assert client.post("/api/auth/forgot-password", json={"email": "a@b.com"}).status_code == 502


def _reset_ticket(client, store):
    store.record_signup(UID, "a@example.com")
    r = client.post("/api/auth/verify", json={"token_hash": "H", "type": "recovery"})
    assert r.status_code == 200, r.text
    return r.json()["reset_token"]


def test_reset_password(env):
    client, fake, store = env
    ticket = _reset_ticket(client, store)
    r = client.post("/api/auth/reset-password", json={"reset_token": ticket, "new_password": "new-pw-1234"})
    assert r.status_code == 200 and r.json() == {"status": "ok", "other_sessions_revoked": True}
    assert ("update_user", UID, ("password",)) in fake.calls
    assert fake.last_password == "new-pw-1234"
    assert "set_password" not in fake.names()


def test_reset_password_ticket_is_single_use(env):
    client, fake, store = env
    ticket = _reset_ticket(client, store)
    body = {"reset_token": ticket, "new_password": "new-pw-1234"}
    assert client.post("/api/auth/reset-password", json=body).status_code == 200
    r = client.post("/api/auth/reset-password", json={**body, "new_password": "other-pw-1234"})
    assert r.status_code == 401 and r.json()["code"] == "invalid_or_expired_link"
    assert fake.last_password == "new-pw-1234"


def test_reset_password_rejects_session_tokens(env):
    """A normal access token (or any other JWT) must not reset the password."""
    import jwt as pyjwt

    from web.api import auth as auth_core

    client, fake, store = env
    session_like = pyjwt.encode({"sub": UID, "aud": "authenticated", "exp": 9999999999}, auth_core.JWT_SECRET)
    media = auth_core._encode_media_token(auth_core.UserContext(user_id=UID, email="a@b", tier="member"))
    wrong_key = pyjwt.encode(
        {
            "sub": UID,
            "aud": "ck_password_reset",
            "iss": "corridorkey-auth",
            "scope": "password_reset",
            "jti": "j",
            "exp": 9999999999,
        },
        "not-the-server-secret-0123456789abcdef",
    )
    for tok in ("AT", "tok", session_like, media, wrong_key):
        for key in ("reset_token", "access_token"):
            r = client.post("/api/auth/reset-password", json={key: tok, "new_password": "new-pw-1234"})
            assert r.status_code in (401, 422), (key, r.status_code)
    assert "update_user" not in fake.names() and "set_password" not in fake.names()


def test_reset_password_expired_ticket(env, monkeypatch):
    import time as _time
    import types

    client, fake, store = env
    past = _time.time() - auth_routes.RESET_TICKET_TTL - 120
    with monkeypatch.context() as m:
        m.setattr(auth_routes, "time", types.SimpleNamespace(time=lambda: past))
        ticket = auth_routes._issue_reset_ticket(UID)
    r = client.post("/api/auth/reset-password", json={"reset_token": ticket, "new_password": "new-pw-1234"})
    assert r.status_code == 401 and r.json()["code"] == "invalid_or_expired_link"
    assert "update_user" not in fake.names()


def test_reset_password_errors(env):
    client, fake, store = env
    ticket = _reset_ticket(client, store)
    body = {"reset_token": ticket, "new_password": "new-pw-1234"}
    r = client.post("/api/auth/reset-password", json={**body, "new_password": "x"})
    assert r.status_code == 400 and r.json()["code"] == "weak_password"
    fake.password_exc = GoTrueError(422, '{"error_code":"weak_password","msg":"Password is too weak"}')
    assert client.post("/api/auth/reset-password", json=body).json()["code"] == "weak_password"
    # A weak password doesn't burn the ticket.
    fake.password_exc = None
    assert client.post("/api/auth/reset-password", json=body).status_code == 200


def test_reset_password_banned(env):
    client, fake, store = env
    ticket = _reset_ticket(client, store)
    rec = store.get_user(UID)
    rec.banned_at = 1.0
    store.get_user = lambda uid: rec
    r = client.post("/api/auth/reset-password", json={"reset_token": ticket, "new_password": "new-pw-1234"})
    assert r.status_code == 403 and r.json()["code"] == "banned"
    assert "update_user" not in fake.names()


def test_status_reports_confirmation_flag(env, monkeypatch):
    client, *_ = env
    assert client.get("/api/auth/status").json()["email_confirmation_required"] is False
    _confirm_on(monkeypatch)
    assert client.get("/api/auth/status").json()["email_confirmation_required"] is True


def test_startup_check(monkeypatch):
    from web.api import email as email_mod

    monkeypatch.setenv("CK_REQUIRE_EMAIL_CONFIRMATION", "true")
    monkeypatch.setattr(email_mod, "_SMTP_HOST", "")
    with pytest.raises(RuntimeError, match="SMTP_HOST"):
        email_mod.validate_startup_config()
    monkeypatch.setattr(email_mod, "_SMTP_HOST", "smtp.test")
    monkeypatch.setattr(email_mod, "_FROM_EMAIL", "")
    with pytest.raises(RuntimeError, match="SMTP_ADMIN_EMAIL"):
        email_mod.validate_startup_config()
    monkeypatch.setattr(email_mod, "_FROM_EMAIL", "noreply@example.com")
    email_mod.validate_startup_config()
    monkeypatch.setattr(email_mod, "_SMTP_HOST", "")
    monkeypatch.setenv("CK_REQUIRE_EMAIL_CONFIRMATION", "false")
    email_mod.validate_startup_config()


def _fake_urlopen_factory(seen, payload):
    import io
    import json as _json

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"], seen["body"], seen["auth"] = req.full_url, _json.loads(req.data), req.get_header("Authorization")
        return Resp(_json.dumps(payload).encode())

    return fake_urlopen


def test_generate_token_hash_request_shape(monkeypatch):
    seen = {}
    payload = {"action_link": "https://gotrue/verify?token=1", "hashed_token": "H1"}
    monkeypatch.setattr(gotrue_admin, "_urlopen", _fake_urlopen_factory(seen, payload))
    monkeypatch.setattr(gotrue_admin, "service_key", lambda: "svc")
    assert gotrue_admin.generate_token_hash("signup", "a@b.com") == "H1"
    assert seen["url"].endswith("/admin/generate_link")
    assert seen["body"] == {"type": "signup", "email": "a@b.com"}
    assert seen["auth"] == "Bearer svc"
    monkeypatch.setattr(gotrue_admin, "_urlopen", _fake_urlopen_factory(seen, {"action_link": "x"}))
    with pytest.raises(GoTrueError):
        gotrue_admin.generate_token_hash("signup", "a@b.com")


def test_verify_token_hash_request_shape(monkeypatch):
    seen = {}
    monkeypatch.setattr(gotrue_admin, "_urlopen", _fake_urlopen_factory(seen, {"access_token": "AT"}))
    assert gotrue_admin.verify_token_hash("recovery", "H1") == {"access_token": "AT"}
    assert seen["url"].endswith("/verify")
    assert seen["body"] == {"type": "recovery", "token_hash": "H1"}
    assert seen["auth"] is None


def test_verify_signup_activates_and_returns_session(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    r = client.post("/api/auth/verify", json={"token_hash": "H", "type": "signup"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["type"] == "signup" and body["access_token"] == "AT" and body["refresh_token"] == "RT"
    assert body["expires_in"] == 3600 and body["user"]["tier"] == "member" and body["user"]["banned"] is False
    assert ("verify", "signup", "H") in fake.calls
    assert store.get_user(UID).tier == "member"


def test_verify_recovery_returns_ticket_not_session(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    r = client.post("/api/auth/verify", json={"token_hash": "H", "type": "recovery"})
    body = r.json()
    assert r.status_code == 200 and body["type"] == "recovery" and body["reset_token"]
    assert "access_token" not in body and "refresh_token" not in body
    assert ("logout", "AT", "local") in fake.calls
    assert store.get_user(UID).tier == "pending"


def test_verify_expired_and_bad_type(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    fake.verify_exc = GoTrueError(403, '{"error_code":"otp_expired","msg":"Email link is invalid or has expired"}')
    r = client.post("/api/auth/verify", json={"token_hash": "H", "type": "signup"})
    assert r.status_code == 401 and r.json()["code"] == "invalid_or_expired_link"
    assert store.get_user(UID).tier == "pending"
    fake.verify_exc = None
    for bad in ("magiclink", "invite", ""):
        r = client.post("/api/auth/verify", json={"token_hash": "H", "type": bad})
        assert r.status_code == 401 and r.json()["code"] == "invalid_or_expired_link"
    assert [c for c in fake.calls if c[0] == "verify"] == [("verify", "signup", "H")]
    fake.verify_exc = GoTrueError(500, "boom")
    assert client.post("/api/auth/verify", json={"token_hash": "H", "type": "signup"}).status_code == 502


def test_verify_banned_403(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    rec = store.get_user(UID)
    rec.banned_at = 1.0
    store.get_user = lambda uid: rec
    for t in ("signup", "recovery"):
        r = client.post("/api/auth/verify", json={"token_hash": "H", "type": t})
        assert r.status_code == 403 and r.json()["code"] == "banned"
    assert rec.tier == "pending"


# --- Change Password security tests (CKC-55) ---


def _pw_auth(monkeypatch, uid=UID, email="spoofed@example.com"):
    monkeypatch.setattr("web.api.auth._decode_jwt", lambda t: {"sub": uid, "email": email, "session_id": "caller"})
    return {"Authorization": "Bearer caller-token"}


def _pw_client_with_ip(ip: str):
    from fastapi import Request

    app = FastAPI()
    app.include_router(auth_routes.router)

    @app.middleware("http")
    async def set_ip(request: Request, call_next):
        request.scope["client"] = (ip, 12345)
        return await call_next(request)

    return TestClient(app)


def test_change_password_requires_bearer_token(env):
    client, fake, _store = env
    r = client.put("/api/auth/password", json={"current_password": "old-password", "password": "new-password"})
    assert r.status_code == 401
    assert fake.calls == []


def test_change_password_rejects_missing_or_empty_current_password(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)
    r_missing = client.put("/api/auth/password", headers=headers, json={"password": "new-password"})
    assert r_missing.status_code == 422
    r_empty = client.put(
        "/api/auth/password", headers=headers, json={"current_password": "", "password": "new-password"}
    )
    assert r_empty.status_code == 400
    assert r_empty.json()["code"] == "missing_current_password"
    assert fake.calls == []


def test_change_password_rejects_short_and_same_password(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)

    r_short = client.put(
        "/api/auth/password", headers=headers, json={"current_password": "old-password", "password": "short"}
    )
    assert r_short.status_code == 400
    assert r_short.json()["code"] == "weak_password"

    r_same = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "same-password", "password": "same-password"},
    )
    assert r_same.status_code == 400
    assert r_same.json()["code"] == "same_password"
    assert fake.calls == []


def test_change_password_wrong_current_password_403_and_audited(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch, email="attacker@example.com")
    fake.grants = [BAD_PW]

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "wrong-password", "password": "new-password-1"},
    )
    assert r.status_code == 403
    assert r.json()["code"] == "invalid_current_password"
    assert r.json()["detail"] == "Current password is incorrect."
    assert fake.calls == [("password_grant", "owner@example.com")]
    assert any(args[0] == "user.password_change_failed" for args, _ in AUDIT)


def test_change_password_rate_limit_per_user_and_per_ip(env, monkeypatch):
    _client, fake, store = env
    uid2 = str(uuid.uuid4())
    store.record_signup(UID, "owner@example.com")
    store.record_signup(uid2, "other@example.com")

    # Per-user limit across different client IPs
    fake.grants = [BAD_PW] * 10
    monkeypatch.setattr("web.api.auth._decode_jwt", lambda t: {"sub": UID, "email": "owner@example.com"})
    for i in range(5):
        c = _pw_client_with_ip(f"10.0.0.{i + 1}")
        r = c.put(
            "/api/auth/password",
            headers={"Authorization": "Bearer caller-token"},
            json={"current_password": "wrong-password", "password": "new-password-1"},
        )
        assert r.status_code == 403
    r_limited = _pw_client_with_ip("10.0.0.99").put(
        "/api/auth/password",
        headers={"Authorization": "Bearer caller-token"},
        json={"current_password": "wrong-password", "password": "new-password-1"},
    )
    assert r_limited.status_code == 429
    assert r_limited.json()["code"] == "rate_limited"
    assert r_limited.headers.get("Retry-After") == "900"

    # Per-IP limit across different users
    from web.api import rate_limit

    monkeypatch.setattr(rate_limit, "_password_change_counter", rate_limit._SlidingWindow())
    fake.grants = [BAD_PW] * 10
    c_shared = _pw_client_with_ip("10.0.1.1")
    for i in range(5):
        target_uid = UID if i % 2 == 0 else uid2
        monkeypatch.setattr("web.api.auth._decode_jwt", lambda t, u=target_uid: {"sub": u})
        r = c_shared.put(
            "/api/auth/password",
            headers={"Authorization": "Bearer caller-token"},
            json={"current_password": "wrong-password", "password": "new-password-1"},
        )
        assert r.status_code == 403
    uid3 = str(uuid.uuid4())
    store.record_signup(uid3, "third@example.com")
    monkeypatch.setattr("web.api.auth._decode_jwt", lambda t: {"sub": uid3})
    r_ip_limited = c_shared.put(
        "/api/auth/password",
        headers={"Authorization": "Bearer caller-token"},
        json={"current_password": "wrong-password", "password": "new-password-1"},
    )
    assert r_ip_limited.status_code == 429


def test_change_password_success_revokes_others_notifies_and_audits(env, monkeypatch):
    from web.api import email as email_mod

    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch, email="spoofed@example.com")
    fake.grants = [{"access_token": "temp-token", "user": {"id": UID}}]

    sent = []
    monkeypatch.setattr(auth_routes, "is_smtp_configured", lambda: True)
    monkeypatch.setattr(email_mod, "is_smtp_configured", lambda: True)
    monkeypatch.setattr(
        email_mod, "send_email", lambda to, subject, html, text=None: sent.append((to, subject, html, text)) or True
    )

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={
            "current_password": "old-password",
            "password": "new-password-1",
            "email": "attacker@example.com",
            "app_metadata": {"tier": "platform_admin"},
        },
    )
    assert r.status_code == 200
    assert r.json() == {"status": "updated", "other_sessions_revoked": True}
    assert fake.calls == [
        ("password_grant", "owner@example.com"),
        ("set_password", "caller-token"),
        ("logout", "caller-token", "others"),
    ]
    assert len(sent) == 1
    assert sent[0][0] == "owner@example.com"
    assert "http://" not in sent[0][2] and "https://" not in sent[0][2]
    assert "http://" not in (sent[0][3] or "") and "https://" not in (sent[0][3] or "")
    changed_events = [k for args, k in AUDIT if args[0] == "user.password_changed"]
    assert len(changed_events) == 1
    assert changed_events[0]["details"] == {"other_sessions_revoked": True}


def test_change_password_uses_gotrue_email_when_no_local_record(env, monkeypatch):
    client, fake, _store = env
    fake.users[UID] = {"id": UID, "email": "real@example.com"}
    fake.grants = [{"access_token": "temp-token", "user": {"id": UID}}]
    headers = _pw_auth(monkeypatch, email="spoofed@example.com")

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r.status_code == 200
    assert fake.calls == [
        ("get_user", UID),
        ("password_grant", "real@example.com"),
        ("set_password", "caller-token"),
        ("logout", "caller-token", "others"),
    ]


def test_change_password_rotates_tokens_if_gotrue_invalidates_current_session(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)
    fake.grants = [
        {"access_token": "temp-token", "user": {"id": UID}},
        {"access_token": "fresh-at", "refresh_token": "fresh-rt", "user": {"id": UID, "app_metadata": {}}},
    ]
    fake.logout_exc = [GoTrueError(401, '{"msg":"session revoked"}'), None]

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "updated"
    assert body["access_token"] == "fresh-at"
    assert body["refresh_token"] == "fresh-rt"
    assert fake.logout_calls == [("caller-token", "others"), ("fresh-at", "others")]


def test_change_password_ends_other_sessions_even_if_the_tier_cannot_be_read(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)
    fake.grants = [
        {"access_token": "temp-token", "user": {"id": UID}},
        {"access_token": "fresh-at", "refresh_token": "fresh-rt", "user": {"id": UID, "app_metadata": {}}},
    ]
    fake.logout_exc = [GoTrueError(401, '{"msg":"session revoked"}'), None]
    _tier_unreadable(monkeypatch)

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r.status_code == 200
    assert r.json()["other_sessions_revoked"] is True
    assert fake.logout_calls == [("caller-token", "others"), ("fresh-at", "others")]


def test_change_password_revokes_temp_session_when_update_fails(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)
    fake.grants = [{"access_token": "temp-token", "user": {"id": UID}}]
    fake.password_exc = GoTrueError(422, '{"error_code":"weak_password","msg":"Password is too weak"}')

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r.status_code == 400
    assert r.json()["code"] == "weak_password"
    assert fake.logout_calls == [("temp-token", "local")]


def test_change_password_rejects_banned_and_unconfirmed_users(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    store.ban_user(UID, "admin-1", "abuse")
    headers = _pw_auth(monkeypatch)

    r_banned = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r_banned.status_code == 403
    assert r_banned.json()["code"] == "banned"
    assert fake.calls == []

    store.unban_user(UID)
    _confirm_on(monkeypatch)
    r_unconf = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r_unconf.status_code == 403
    assert r_unconf.json()["code"] == "email_not_confirmed"
    assert fake.calls == []


def test_change_password_email_failure_does_not_fail_request(env, monkeypatch):
    from web.api import email as email_mod

    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)
    monkeypatch.setattr(auth_routes, "is_smtp_configured", lambda: True)

    fake.grants = [{"access_token": "temp-token", "user": {"id": UID}}]
    monkeypatch.setattr(email_mod, "send_password_changed_email", lambda _to, **_kw: False)
    r1 = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r1.status_code == 200 and r1.json()["status"] == "updated"

    fake.grants = [{"access_token": "temp-token-2", "user": {"id": UID}}]

    def boom(_to, **_kw):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(email_mod, "send_password_changed_email", boom)
    r2 = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "new-password-1", "password": "new-password-2"},
    )
    assert r2.status_code == 200 and r2.json()["status"] == "updated"


def test_gotrue_set_password_and_logout_wire_shape(monkeypatch):
    import io
    import json as _json

    seen = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen.append(
            (
                req.get_method(),
                req.full_url,
                _json.loads(req.data) if req.data else None,
                req.get_header("Authorization"),
            )
        )
        return Resp(b"")

    monkeypatch.setattr(gotrue_admin, "_urlopen", fake_urlopen)
    gotrue_admin.set_password("tok-1", "pw-123456")
    gotrue_admin.logout("tok-1", scope="others")

    assert seen[0][0] == "PUT"
    assert seen[0][1].endswith("/user")
    assert seen[0][2] == {"password": "pw-123456"}
    assert seen[0][3] == "Bearer tok-1"

    assert seen[1][0] == "POST"
    assert seen[1][1].endswith("/logout?scope=others")
    assert seen[1][2] is None
    assert seen[1][3] == "Bearer tok-1"

    with pytest.raises(ValueError):
        gotrue_admin.logout("tok-1", scope="invalid")


def test_change_password_retries_revocation_once_on_transient_failure(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)
    fake.grants = [{"access_token": "temp-token", "user": {"id": UID}}]
    fake.logout_exc = [GoTrueError(503, "unavailable"), None]

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r.status_code == 200
    assert r.json() == {"status": "updated", "other_sessions_revoked": True}
    assert fake.logout_calls == [("caller-token", "others"), ("caller-token", "others")]


def test_change_password_reports_partial_success_when_revocation_keeps_failing(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)
    fake.grants = [{"access_token": "temp-token", "user": {"id": UID}}]
    fake.logout_exc = [GoTrueError(500, "boom"), TimeoutError("timed out")]

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "new-password-1"},
    )
    assert r.status_code == 200
    assert r.json() == {"status": "updated", "other_sessions_revoked": False}
    assert len(fake.logout_calls) == 2
    changed = [k for args, k in AUDIT if args[0] == "user.password_changed"]
    assert changed[-1]["details"] == {"other_sessions_revoked": False}


def test_change_password_user_limit_denial_does_not_use_ip_quota():
    from web.api import rate_limit

    counter = rate_limit._SlidingWindow()
    keys = lambda user, ip: [f"user:{user}:pw_change", f"ip:{ip}:pw_change"]  # noqa: E731
    for _ in range(2):
        assert counter.check_and_record_all(keys("a", "1.1.1.1"), 2, 900)
    # User "a" is now limited; further attempts from the shared IP are denied
    # without recording against that IP.
    for _ in range(5):
        assert not counter.check_and_record_all(keys("a", "1.1.1.1"), 2, 900)
    # IP has 2 recorded attempts and a limit of 2, so another user is limited too,
    # but only because of the 2 allowed attempts, not the 5 denied ones.
    assert not counter.check_and_record_all(keys("b", "1.1.1.1"), 2, 900)
    assert counter.check_and_record_all(keys("b", "1.1.1.1"), 3, 900)


def test_change_password_passes_whitespace_through_unchanged(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "owner@example.com")
    headers = _pw_auth(monkeypatch)
    fake.grants = [{"access_token": "temp-token", "user": {"id": UID}}]

    r = client.put(
        "/api/auth/password",
        headers=headers,
        json={"current_password": "old-password", "password": "  new password 1  "},
    )
    assert r.status_code == 200
    assert fake.last_password == "  new password 1  "


def test_password_changed_email_matches_revocation_outcome(monkeypatch):
    from web.api import email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "send_email", lambda to, subject, html, text=None: sent.append((html, text)) or True)
    email_mod.send_password_changed_email("owner@example.com", sessions_revoked=True)
    email_mod.send_password_changed_email("owner@example.com", sessions_revoked=False)
    assert "were signed out" in sent[0][0] and "were signed out" in sent[0][1]
    assert "could not be signed out" in sent[1][0] and "could not be signed out" in sent[1][1]
    assert "{" not in sent[0][0] and "{" not in sent[1][1]


# --- Old access tokens after a password change (CKC-67) ---

SECRET = "test-secret-for-reset-tickets-0123456789"
NEW_PASSWORD = {"current_password": "old-password", "password": "new-password-1"}
REVOKED = {"detail": "Session ended. Please sign in again.", "code": "session_revoked"}


def _access_token(session_id, iat=None):
    import time

    import jwt as pyjwt

    now = int(time.time())
    claims = {"sub": UID, "email": "owner@example.com", "aud": "authenticated", "exp": now + 3600}
    claims |= {"iat": now - 60 if iat is None else iat, "session_id": session_id}
    return pyjwt.encode(claims, SECRET, algorithm="HS256")


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def browsers(env, monkeypatch):
    """The routes behind the real middleware, with browsers A and B signed in."""
    from fastapi import Request

    from web.api import auth as auth_core
    from web.api.ws import manager

    _, fake, store = env
    store.record_signup(UID, "owner@example.com")
    store.set_tier(UID, "member")
    monkeypatch.setattr(auth_core, "AUTH_ENABLED", True)
    closed = []
    monkeypatch.setattr(manager, "close_user_sync", lambda *a, **k: closed.append((a, k)))
    auth_core._jwt_cache.clear()
    app = FastAPI()
    app.add_middleware(auth_core.AuthMiddleware)
    app.include_router(auth_routes.router)

    @app.get("/api/thing")
    @app.get("/api/preview/thing")
    def thing(request: Request):
        return {"ok": True}

    fake.grants = [{"access_token": "temp-token", "user": {"id": UID}}]
    return TestClient(app), fake, store, _access_token("sess-a"), _access_token("sess-b"), closed


def test_password_change_refuses_other_browsers_at_once(browsers):
    client, _fake, store, a, b, closed = browsers
    assert client.get("/api/thing", headers=_bearer(b)).status_code == 200  # now in _jwt_cache

    r = client.put("/api/auth/password", headers=_bearer(a), json=NEW_PASSWORD)
    assert r.json() == {"status": "updated", "other_sessions_revoked": True}
    assert closed == [((UID, 4001), {"keep_session": "sess-a"})]

    r = client.get("/api/thing", headers=_bearer(b))
    assert r.status_code == 401 and r.json() == REVOKED
    assert client.get("/api/thing", headers=_bearer(a)).status_code == 200
    assert client.get("/api/auth/me", headers=_bearer(b)).json() == {"authenticated": False, "tier": None}
    assert client.get("/api/auth/me", headers=_bearer(a)).json()["authenticated"] is True
    r = client.post("/api/auth/confirmed", headers=_bearer(b))
    assert r.status_code == 401 and r.json()["code"] == "session_revoked"


def test_password_change_covers_preview_cookies(browsers):
    from web.api.auth import MEDIA_COOKIE_NAME

    client, _fake, _store, a, b, _closed = browsers

    def cookie(token):
        client.cookies.clear()
        assert client.post("/api/auth/media-cookie", headers=_bearer(token)).status_code == 204
        return client.cookies.get(MEDIA_COOKIE_NAME)

    def preview(value):
        client.cookies.clear()
        return client.get("/api/preview/thing", headers={"Cookie": f"{MEDIA_COOKIE_NAME}={value}"}).status_code

    cookie_a, cookie_b = cookie(a), cookie(b)
    assert client.put("/api/auth/password", headers=_bearer(a), json=NEW_PASSWORD).status_code == 200
    assert preview(cookie_b) == 401
    assert preview(cookie_a) == 200
    assert preview(cookie(a)) == 200


def test_password_change_moves_the_exemption_to_a_rotated_session(browsers):
    client, fake, store, a, _b, closed = browsers
    fresh = _access_token("sess-new")
    fake.grants.append({"access_token": fresh, "refresh_token": "rt", "user": {"id": UID}})
    fake.logout_exc = [GoTrueError(401, '{"msg":"session revoked"}'), None]

    r = client.put("/api/auth/password", headers=_bearer(a), json=NEW_PASSWORD)
    assert r.json()["other_sessions_revoked"] is True
    assert store.get_user(UID).kept_session_id == "sess-new"
    assert closed[-1] == ((UID, 4001), {"keep_session": "sess-new"})
    assert client.get("/api/thing", headers=_bearer(fresh)).status_code == 200
    assert client.get("/api/thing", headers=_bearer(a)).status_code == 401


def test_password_change_warns_when_the_cutoff_cannot_be_saved(browsers, monkeypatch):
    client, _fake, store, a, _b, _closed = browsers
    attempts = []

    def fail(*args):
        attempts.append(args)
        raise RuntimeError("down")

    monkeypatch.setattr(store, "revoke_tokens", fail)
    r = client.put("/api/auth/password", headers=_bearer(a), json=NEW_PASSWORD)
    assert r.json() == {"status": "updated", "other_sessions_revoked": False}
    assert len(attempts) == 2


def test_reset_password_refuses_every_earlier_token(browsers):
    from web.api.database import get_pg_conn

    client, _fake, store, a, b, closed = browsers
    ticket = auth_routes._issue_reset_ticket(UID)
    r = client.post("/api/auth/reset-password", json={"reset_token": ticket, "new_password": "new-pw-1234"})
    assert r.json() == {"status": "ok", "other_sessions_revoked": True}
    assert closed == [((UID, 4001), {"keep_session": ""})]
    for token in (a, b):
        assert client.get("/api/thing", headers=_bearer(token)).json() == REVOKED
    # Backdate the cut-off so the later sign-in token is not in the future.
    with get_pg_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ck.users SET tokens_valid_after = tokens_valid_after - 10 WHERE user_id = %s", (UID,))
    newer = _access_token("sess-c", iat=int(store.get_user(UID).tokens_valid_after) + 1)
    assert client.get("/api/thing", headers=_bearer(newer)).status_code == 200


def test_cutoff_is_saved_after_gotrue_has_the_new_password(browsers, monkeypatch):
    client, fake, store, a, _b, _closed = browsers
    seen = []
    monkeypatch.setattr(gotrue_admin, "set_password", lambda *_: seen.append(store.get_user(UID).tokens_valid_after))
    assert client.put("/api/auth/password", headers=_bearer(a), json=NEW_PASSWORD).status_code == 200
    assert seen == [0.0] and store.get_user(UID).tokens_valid_after > 0


def test_failed_save_for_a_rotated_session_is_reported(browsers, monkeypatch):
    client, fake, store, a, _b, _closed = browsers
    fake.grants.append({"access_token": _access_token("sess-new"), "user": {"id": UID}})
    fake.logout_exc = [GoTrueError(401, '{"msg":"session revoked"}'), None]
    save = store.revoke_tokens

    def fail_for_new_session(user_id, keep_session=""):
        if keep_session == "sess-new":
            raise RuntimeError("down")
        return save(user_id, keep_session)

    monkeypatch.setattr(store, "revoke_tokens", fail_for_new_session)
    r = client.put("/api/auth/password", headers=_bearer(a), json=NEW_PASSWORD)
    assert r.json()["other_sessions_revoked"] is False


def test_banned_answer_wins_over_a_revoked_token(browsers):
    client, _fake, store, _a, b, _closed = browsers
    store.revoke_tokens(UID)
    store.ban_user(UID, "admin-1", "spam")
    r = client.post("/api/auth/confirmed", headers=_bearer(b))
    assert r.status_code == 403 and r.json()["code"] == "banned"
    r = client.get("/api/auth/me", headers=_bearer(b))
    assert r.status_code == 403 and r.json()["code"] == "banned"


def test_reset_without_a_local_record_has_nothing_to_warn_about(env):
    client, *_ = env
    body = {"reset_token": auth_routes._issue_reset_ticket(UID), "new_password": "new-pw-1234"}
    assert client.post("/api/auth/reset-password", json=body).json()["other_sessions_revoked"] is True


def test_cutoff_never_moves_back(env):
    from web.api.database import get_pg_conn

    _, _fake, store = env
    store.record_signup(UID, "owner@example.com")
    # Seed a cut-off ahead of Postgres's clock_timestamp(), like a faster replica wrote.
    future = 4_000_000_000
    with get_pg_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ck.users SET tokens_valid_after = %s, kept_session_id = 'first' WHERE user_id = %s",
                (future, UID),
            )
    store.revoke_tokens(UID, "second")
    record = store.get_user(UID)
    assert (record.tokens_valid_after, record.kept_session_id) == (future, "second")
