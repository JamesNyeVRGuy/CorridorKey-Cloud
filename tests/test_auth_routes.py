"""Tests for auth/admin routes with the GoTrue admin client mocked."""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import gotrue_admin
from web.api.gotrue_admin import GoTrueError
from web.api.routes import admin as admin_routes
from web.api.routes import auth as auth_routes
from web.api.tier_guard import require_admin
from web.api.users import UserStore

UID = str(uuid.uuid4())


class FakeGoTrue:
    def __init__(self):
        self.calls = []
        self.create_result = {"id": UID}
        self.create_exc = None
        self.grants = []  # queue of dicts or exceptions
        self.recover_exc = None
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

    def recover(self, email):
        self.calls.append(("recover", email))
        if self.recover_exc:
            raise self.recover_exc

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def env(tmp_path, monkeypatch):
    from web.api import database as db_mod
    from web.api import persist

    persist.init(str(tmp_path))
    db_mod._backend = None
    store = UserStore()
    fake = FakeGoTrue()
    for name in ("create_user", "delete_user", "confirm_email", "password_grant", "recover", "find_user_id_by_email"):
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
    yield TestClient(app), fake, store
    db_mod._backend = None


class _FakeOrgs:
    def ensure_personal_org(self, *a, **k):
        class _Org:
            org_id = "o1"

        return _Org()


REG = {"email": "a@example.com", "password": "pw-123456", "name": "A"}


def test_register_creates_confirmed_and_local_pending(env):
    client, fake, store = env
    r = client.post("/api/auth/register", json=REG)
    assert r.status_code == 200
    assert "sign in" in r.json()["message"]
    assert ("create_user", "a@example.com", True) in fake.calls
    rec = store.get_user(UID)
    assert rec is not None and rec.tier == "pending"
    assert "delete_user" not in fake.names()


def test_register_record_signup_failure_deletes_gotrue_user(env, monkeypatch):
    client, fake, store = env

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "record_signup", boom)
    r = client.post("/api/auth/register", json=REG)
    assert r.status_code == 502
    assert ("delete_user", UID) in fake.calls


def test_register_missing_id_never_falls_back_to_email(env):
    client, fake, store = env
    fake.create_result = {}
    r = client.post("/api/auth/register", json=REG)
    assert r.status_code == 502
    assert store.get_user_by_email("a@example.com") is None


def test_register_duplicate_is_generic(env):
    client, fake, store = env
    fake.create_exc = GoTrueError(422, '{"msg":"A user with this email address has already been registered"}')
    r = client.post("/api/auth/register", json=REG)
    assert r.status_code == 200 and r.json()["status"] == "created"


def test_register_without_service_key(env, monkeypatch):
    client, fake, store = env
    monkeypatch.setattr(gotrue_admin, "service_key", lambda: "")
    assert client.post("/api/auth/register", json=REG).status_code == 500


def _make_invite(token="tok"):
    from web.api.database import get_storage

    storage = get_storage()
    storage.save_invite_token(token, {"created_at": 1.0, "used": False, "used_by": None})
    return storage


SIGNUP = {**REG, "invite_token": "tok"}


def test_invite_signup_no_otp_and_uuid(env):
    client, fake, store = env
    _make_invite()
    r = client.post("/api/auth/signup", json=SIGNUP)
    assert r.status_code == 200
    assert r.json()["user_id"] == UID
    uuid.UUID(r.json()["user_id"])
    assert store.get_user(UID).tier == "pending"
    assert fake.names() == ["create_user"]


def test_invite_signup_failure_deletes_user_and_reverts_invite(env, monkeypatch):
    client, fake, store = env
    storage = _make_invite()

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "record_signup", boom)
    r = client.post("/api/auth/signup", json=SIGNUP)
    assert r.status_code == 502
    assert ("delete_user", UID) in fake.calls
    assert storage.get_invite_tokens()["tok"]["used"] is False


def test_signup_without_service_key_500(env, monkeypatch):
    client, fake, store = env
    _make_invite()
    monkeypatch.setattr(gotrue_admin, "service_key", lambda: "")
    assert client.post("/api/auth/signup", json=SIGNUP).status_code == 500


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


def test_login_no_self_heal_for_rejected(env):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    store.set_tier(UID, "rejected")
    fake.grants = [UNCONFIRMED]
    r = client.post("/api/auth/login", json=LOGIN)
    assert r.status_code == 401 and r.json()["detail"] == "Invalid email or password."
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


def test_forgot_password_503_without_smtp(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr("web.api.email._SMTP_HOST", "")
    r = client.post("/api/auth/forgot-password", json={"email": "a@b.com"})
    assert r.status_code == 503


def test_forgot_password_502_on_gotrue_5xx(env, monkeypatch):
    client, fake, _ = env
    monkeypatch.setattr("web.api.email._SMTP_HOST", "smtp.test")
    fake.recover_exc = GoTrueError(500, "boom")
    assert client.post("/api/auth/forgot-password", json={"email": "a@b.com"}).status_code == 502


def test_forgot_password_generic_200(env, monkeypatch):
    client, fake, _ = env
    monkeypatch.setattr("web.api.email._SMTP_HOST", "smtp.test")
    assert client.post("/api/auth/forgot-password", json={"email": "a@b.com"}).json() == {"status": "sent"}
    fake.recover_exc = GoTrueError(404, "not found")
    assert client.post("/api/auth/forgot-password", json={"email": "x@b.com"}).status_code == 200


def test_approve_calls_confirm_email(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    monkeypatch.setattr("web.api.email.send_approval_email", lambda *a: False)
    r = client.post(f"/api/admin/users/{UID}/approve")
    assert r.status_code == 200, r.text
    body = r.json()
    assert ("confirm_email", UID) in fake.calls
    assert body["email_confirmed"] is True and body["otp_email_sent"] is False


def test_approve_confirm_failure_is_warning(env, monkeypatch):
    client, fake, store = env
    store.record_signup(UID, "a@example.com")
    fake.confirm_exc = GoTrueError(500, "x")
    monkeypatch.setattr("web.api.email.send_approval_email", lambda *a: False)
    body = client.post(f"/api/admin/users/{UID}/approve").json()
    assert body["status"] == "approved"
    assert "email_confirm_failed" in body["warnings"] and body["email_confirmed"] is False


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


def test_approve_email_keyed_record_confirms_uuid(env, monkeypatch):
    client, fake, store = env
    _legacy_record(store)
    fake.lookup = {LEGACY_EMAIL: UID}
    monkeypatch.setattr("web.api.email.send_approval_email", lambda *a: False)
    r = client.post(f"/api/admin/users/{LEGACY_EMAIL}/approve")
    assert r.status_code == 200, r.text
    assert r.json()["email_confirmed"] is True
    assert ("confirm_email", UID) in fake.calls
    assert ("confirm_email", LEGACY_EMAIL) not in fake.calls
    rec = store.get_user(UID)
    assert rec is not None and rec.tier == "member"
    assert store.get_user(LEGACY_EMAIL) is None


def test_approve_email_keyed_unresolvable_is_warning(env, monkeypatch):
    client, fake, store = env
    _legacy_record(store)
    monkeypatch.setattr("web.api.email.send_approval_email", lambda *a: False)
    body = client.post(f"/api/admin/users/{LEGACY_EMAIL}/approve").json()
    assert body["status"] == "approved"
    assert body["email_confirmed"] is False and "email_confirm_failed" in body["warnings"]
    assert "confirm_email" not in fake.names()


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


def test_invite_signup_rollback_delete_user_raises(env, monkeypatch):
    client, fake, store = env
    storage = _make_invite()
    monkeypatch.setattr(store, "record_signup", _boom)
    fake.delete_exc = GoTrueError(500, "x")
    r = client.post("/api/auth/signup", json=SIGNUP)
    assert r.status_code == 502
    assert ("delete_user", UID) in fake.calls
    assert storage.get_invite_tokens()["tok"]["used"] is False


def test_invite_signup_rollback_invite_revert_raises(env, monkeypatch):
    client, fake, store = env
    storage = _make_invite()
    monkeypatch.setattr(store, "record_signup", _boom)
    real_save = storage.save_invite_token
    saves = []

    def flaky_save(token, data):
        saves.append(dict(data))
        if len(saves) > 1:  # the consume succeeds, the revert fails
            raise RuntimeError("storage down")
        real_save(token, data)

    monkeypatch.setattr(storage, "save_invite_token", flaky_save)
    monkeypatch.setattr(auth_routes, "get_storage", lambda: storage)
    r = client.post("/api/auth/signup", json=SIGNUP)
    assert r.status_code == 502
    assert ("delete_user", UID) in fake.calls
    assert len(saves) == 2 and saves[1]["used"] is False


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
