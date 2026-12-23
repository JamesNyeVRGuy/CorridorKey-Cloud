"""Tests for auth/admin routes with the GoTrue admin client mocked."""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import gotrue_admin
from web.api.auth import is_banned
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
        if self.password_exc:
            raise self.password_exc

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def env(tmp_path, monkeypatch):
    from web.api import database as db_mod
    from web.api import persist

    auth_routes._resend_cooldowns.clear()

    persist.init(str(tmp_path))
    db_mod._backend = None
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
        "find_user_id_by_email",
    ):
        monkeypatch.setattr(gotrue_admin, name, getattr(fake, name))
    monkeypatch.setattr(gotrue_admin, "service_key", lambda: "svc")
    monkeypatch.setattr(auth_routes, "AUTH_ENABLED", True)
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
    db_mod._backend = None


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


def test_reset_password(env):
    client, fake, _ = env
    r = client.post("/api/auth/reset-password", json={"access_token": "tok", "new_password": "new-pw-1234"})
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert ("set_password", "tok") in fake.calls


def test_reset_password_errors(env):
    client, fake, _ = env
    body = {"access_token": "tok", "new_password": "new-pw-1234"}
    r = client.post("/api/auth/reset-password", json={**body, "new_password": "x"})
    assert r.status_code == 400 and r.json()["code"] == "weak_password"
    fake.password_exc = GoTrueError(422, '{"error_code":"weak_password","msg":"Password is too weak"}')
    assert client.post("/api/auth/reset-password", json=body).json()["code"] == "weak_password"
    fake.password_exc = GoTrueError(401, '{"msg":"invalid JWT"}')
    r = client.post("/api/auth/reset-password", json=body)
    assert r.status_code == 401 and r.json()["code"] == "invalid_or_expired_link"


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


def test_verify_recovery_returns_session_without_activation(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    r = client.post("/api/auth/verify", json={"token_hash": "H", "type": "recovery"})
    assert r.status_code == 200 and r.json()["type"] == "recovery" and r.json()["access_token"] == "AT"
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
