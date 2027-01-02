"""Tests for bans, the rejected -> banned migration, status filter and the admin overview."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import audit
from web.api import auth as auth_mod
from web.api.routes import admin as admin_routes
from web.api.routes import admin_users
from web.api.tier_guard import require_admin
from web.api.users import UserStore


@pytest.fixture
def store(migrated_postgres, monkeypatch):

    s = UserStore()
    monkeypatch.setattr("web.api.users.get_user_store", lambda: s)
    monkeypatch.setattr(admin_routes, "get_user_store", lambda: s)
    yield s


@pytest.fixture
def api(store, monkeypatch):
    events = []
    monkeypatch.setattr(audit, "audit_from_request", lambda action, request, **k: events.append((action, k)))
    monkeypatch.setattr(admin_routes, "get_current_user", lambda request: SimpleNamespace(user_id="admin-1"))
    monkeypatch.setattr(
        admin_routes,
        "get_org_store",
        lambda: SimpleNamespace(list_user_orgs=lambda uid: [], list_deleted_orgs=lambda owner_id=None: []),
    )
    app = FastAPI()
    app.include_router(admin_users.router)
    app.include_router(admin_routes.router)
    app.dependency_overrides[require_admin] = lambda: None
    return TestClient(app), store, events


def _member(store, uid, email="x@example.com", tier="member", at=None):
    store.record_signup(uid, email, name=uid)
    if tier != "pending":
        store.set_tier(uid, tier, approved_by="admin-0")
    if at is not None:
        from web.api.database import get_pg_conn

        with get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE ck.users SET signed_up_at = %s WHERE user_id = %s", (at, uid))


def _seed_legacy_pg(rows: dict[str, dict]) -> None:
    import json

    from web.api.database import get_pg_conn

    with get_pg_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS auth")
            cur.execute(
                """CREATE TABLE IF NOT EXISTS auth.users (
                    id uuid PRIMARY KEY, email text, raw_app_meta_data jsonb,
                    raw_user_meta_data jsonb, created_at timestamptz DEFAULT now()
                )"""
            )
            cur.execute(
                "INSERT INTO ck.settings (key, value) VALUES ('users', %s::jsonb) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (json.dumps(rows),),
            )
            for uid, rec in rows.items():
                cur.execute(
                    "INSERT INTO auth.users (id, email, raw_app_meta_data) VALUES (%s, %s, %s::jsonb) "
                    "ON CONFLICT (id) DO NOTHING",
                    (uid, rec["email"], json.dumps({"tier": rec.get("tier", "pending")})),
                )


class TestBanStore:
    def test_ban_unban_keeps_tier_and_approval(self, store):
        _member(store, "u1", tier="member")
        before = store.get_user("u1")
        banned = store.ban_user("u1", "admin-1", "spam")
        assert banned.banned and banned.banned_by == "admin-1" and banned.tier == "member"
        assert banned.approved_at == before.approved_at and banned.approved_by == "admin-0"
        un = store.unban_user("u1")
        assert not un.banned and un.ban_reason == "" and un.tier == "member"
        assert un.approved_at == before.approved_at and un.approved_by == "admin-0"

    def test_set_tier_preserves_first_approval(self, store):
        store.record_signup("u1", "u@example.com")
        first = store.set_tier("u1", "member", approved_by="first-admin")
        updated = store.set_tier("u1", "contributor", approved_by="later-admin")
        assert updated.approved_at == first.approved_at
        assert updated.approved_by == "first-admin"

    def test_unknown_user(self, store):
        assert store.ban_user("ghost", "a", "r") is None
        assert store.unban_user("ghost") is None

    def test_userdict_fields(self, store):
        _member(store, "u1")
        d = store.ban_user("u1", "admin-1", "why").to_dict()
        assert d["banned"] is True and d["banned_at"] > 0 and d["banned_by"] == "admin-1" and d["ban_reason"] == "why"
        assert store.get_user("u1").banned

    def test_legacy_migration_is_one_shot_and_unban_survives(self, store):
        legacy = "00000000-0000-0000-0000-000000000010"
        new_v2 = "00000000-0000-0000-0000-000000000011"
        _seed_legacy_pg({legacy: {"user_id": legacy, "email": "old@example.com", "tier": "rejected"}})
        migrated = store.get_user(legacy)
        assert migrated.tier == "pending" and migrated.banned_by == "migration"
        store.unban_user(legacy)
        store.record_signup(new_v2, "new@example.com")
        store._migrated = False
        store._ensure_migrated()
        assert not store.get_user(legacy).banned
        assert store.get_legacy_approval(new_v2) is None

    def test_activate_pending_is_atomic_under_concurrency(self, store, monkeypatch):
        from web.api.users import activate_user

        store.record_signup("pending", "p@example.com")
        grants = []
        monkeypatch.setattr(
            "web.api.orgs.get_org_store",
            lambda: SimpleNamespace(ensure_personal_org=lambda *a, **k: SimpleNamespace(org_id="org")),
        )
        monkeypatch.setattr("web.api.gpu_credits.add_contributed", lambda *a, **k: grants.append(1))
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: activate_user("pending"), range(16)))
        assert len(grants) == 1
        assert store.get_user("pending").tier == "member"

    def test_legacy_snapshot_retry_excludes_new_v2_signup(self, store):
        class Cursor:
            def execute(self, query, params):
                self.query, self.params = query, params

            def fetchall(self):
                return []

        cursor = Cursor()
        UserStore._snapshot_legacy(cursor, set(), {"new"})
        assert cursor.params[2] == ["new"]
        assert "NOT (user_id = ANY(%s))" in cursor.query

    def test_postgres_snapshot_retry_is_atomic_and_skips_new_signup(self, store, monkeypatch):
        from web.api import database

        class Cursor:
            def __init__(self, conn):
                self.conn = conn
                self.one = None
                self.many = []
                self.rowcount = 0

            def execute(self, query, params=None):
                normalized = " ".join(query.split())
                self.conn.statements.append(normalized)
                self.one, self.many = None, []
                self.rowcount = 0
                if "information_schema.columns" in query:
                    self.one = (3, 1)
                elif "SELECT 1 FROM ck.settings" in query:
                    self.one = None
                elif "SELECT value FROM ck.settings" in query:
                    self.one = None
                elif "SELECT id::text, email, raw_app_meta_data" in query:
                    self.many = self.conn.auth_rows
                elif "INSERT INTO ck.legacy_user_approvals" in query:
                    self.conn.snapshot_params.append(params)
                elif "SELECT COUNT(*) FROM auth.users" in query:
                    self.one = (len(self.conn.auth_rows),)
                elif "INSERT INTO ck.settings (key, value)" in query:
                    if self.conn.fail_marker:
                        raise RuntimeError("simulated process failure before completion marker")

            def fetchone(self):
                return self.one

            def fetchall(self):
                return self.many

            def close(self):
                pass

        class Connection:
            def __init__(self, auth_rows, fail_marker=False):
                self.auth_rows = auth_rows
                self.fail_marker = fail_marker
                self.snapshot_params = []
                self.statements = []
                self.committed = False
                self.rolled_back = False
                self.autocommit = True
                self.isolation_level = None

            def cursor(self):
                return Cursor(self)

            def commit(self):
                self.committed = True

            def rollback(self):
                self.rolled_back = True

            def set_session(self, isolation_level):
                self.isolation_level = isolation_level

        new_auth_row = ("new", "new@example.com", {"tier": "pending", "auth_v2_signup": True}, {}, None)
        first, second = Connection([], fail_marker=True), Connection([new_auth_row])
        connections = [first, second]

        @contextmanager
        def get_conn():
            conn = connections.pop(0)
            try:
                yield conn
            except Exception:
                conn.rollback()
                raise

        monkeypatch.setattr(database, "get_pg_conn", get_conn)
        store._ensure_migrated()
        assert not store._migrated and first.rolled_back
        store._ensure_migrated()
        assert store._migrated and second.committed
        assert second.snapshot_params[0][2] == ["new"]
        assert second.isolation_level == "DEFAULT"
        assert second.autocommit is True
        assert second.statements.index("SELECT value FROM ck.settings WHERE key = 'users'") < next(
            i for i, sql in enumerate(second.statements) if "INSERT INTO ck.legacy_user_approvals" in sql
        )


def test_admin_user_page_and_page_size(api, store):
    client, _, _ = api
    for i in range(5):
        _member(store, f"u{i}", f"u{i}@example.com")
    first = client.get("/api/admin/users?page=1&page_size=2").json()
    second = client.get("/api/admin/users?page=2&page_size=2").json()
    assert first["limit"] == 2 and first["offset"] == 0
    assert second["offset"] == 2
    assert {u["user_id"] for u in first["users"]}.isdisjoint({u["user_id"] for u in second["users"]})

    def test_activate_pending_is_atomic_under_concurrency(self, store, monkeypatch):
        from web.api.users import activate_user

        store.record_signup("pending", "p@example.com")
        grants = []
        monkeypatch.setattr(
            "web.api.orgs.get_org_store",
            lambda: SimpleNamespace(ensure_personal_org=lambda *a, **k: SimpleNamespace(org_id="org")),
        )
        monkeypatch.setattr("web.api.gpu_credits.add_contributed", lambda *a, **k: grants.append(1))
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: activate_user("pending"), range(16)))
        assert len(grants) == 1
        assert store.get_user("pending").tier == "member"

    def test_status_filter(self, store):
        _member(store, "p", tier="pending")
        _member(store, "m", tier="member")
        _member(store, "b", tier="member")
        _member(store, "bp", tier="pending")
        store.ban_user("b", "a", "r")
        store.ban_user("bp", "a", "r")
        ids = lambda **k: {u.user_id for u in store.list_users(**k)}  # noqa: E731
        assert ids(status="pending") == {"p"}
        assert ids(status="active") == {"m"}
        assert ids(status="banned") == {"b", "bp"}
        assert len(ids()) == 4
        assert store.count_users(status="banned") == 2
        assert store.count_users(status="pending") == 1

    def test_is_banned_for_login(self, store):
        _member(store, "u1")
        assert auth_mod.is_banned("u1") is False
        store.ban_user("u1", "a", "r")
        assert auth_mod.is_banned("u1") is True


class TestLegacyMigration:
    R1 = "00000000-0000-0000-0000-000000000001"
    M1 = "00000000-0000-0000-0000-000000000002"
    P1 = "00000000-0000-0000-0000-000000000003"

    def _seed(self, store):
        _seed_legacy_pg(
            {
                self.R1: {
                    "user_id": self.R1,
                    "email": "r@x.com",
                    "tier": "rejected",
                    "signed_up_at": 5.0,
                    "approved_by": "old",
                },
                self.M1: {
                    "user_id": self.M1,
                    "email": "m@x.com",
                    "tier": "member",
                    "approved_at": 9.0,
                    "approved_by": "adm",
                },
                self.P1: {"user_id": self.P1, "email": "p@x.com", "tier": "pending"},
            }
        )

    def test_rejected_becomes_banned_pending(self, store):
        self._seed(store)
        r = store.get_user(self.R1)
        assert r.tier == "pending" and r.banned and r.banned_by == "migration"
        assert r.ban_reason == "Rejected in legacy approval queue"
        assert r.approved_by == "old"  # approval data is never cleared

    def test_idempotent_run_twice(self, store):
        self._seed(store)
        first = store.get_user(self.R1)
        snap1 = store.get_legacy_approval(self.R1)
        # Change the live record between runs; the snapshot must not move.
        store.set_tier(self.R1, "member", approved_by="someone")
        again = store.get_user(self.R1)
        assert again.banned_at == first.banned_at and again.banned_by == "migration"
        assert store.get_legacy_approval(self.R1) == snap1
        assert store.get_legacy_approval(self.R1)["legacy_tier"] == "rejected"

    def test_snapshot_created(self, store):
        self._seed(store)
        store.list_users()
        m = store.get_legacy_approval(self.M1)
        assert m["legacy_tier"] == "member" and m["approved_at"] == 9.0 and m["approved_by"] == "adm"
        assert store.get_legacy_approval(self.P1)["legacy_tier"] == "pending"
        assert store.get_legacy_approval("nobody") is None

    def test_activity_exposes_legacy_approval(self, api):
        client, store, _ = api
        self._seed(store)
        r = client.get(f"/api/admin/users/{self.M1}/activity")
        assert r.status_code == 200
        assert r.json()["legacy_approval"]["approved_by"] == "adm"


class TestBanRoutes:
    def test_ban_and_unban_with_audit(self, api, monkeypatch):
        client, store, events = api
        _member(store, "u1")
        closed = []
        monkeypatch.setattr("web.api.ws.manager.close_user_sync", lambda user_id, code: closed.append((user_id, code)))
        r = client.post("/api/admin/users/u1/ban", json={"reason": "spam"})
        assert r.status_code == 200
        u = r.json()["user"]
        assert u["banned"] and u["ban_reason"] == "spam" and u["banned_by"] == "admin-1"
        r = client.post("/api/admin/users/u1/unban")
        assert r.status_code == 200 and r.json()["user"]["banned"] is False
        assert [e[0] for e in events] == ["user.banned", "user.unbanned"]
        assert closed == [("u1", 4003)]
        assert events[0][1]["target_id"] == "u1" and events[0][1]["details"]["reason"] == "spam"

    def test_flag_cache_clears_after_ban_and_unban_writes(self, api, monkeypatch):
        client, store, _ = api
        _member(store, "u1", "u1@example.com")
        sentinel = ("cached", 0.0, ({}, {}))
        monkeypatch.setattr(admin_users, "_flag_cache", sentinel)
        original_ban = store.ban_user

        def ban_after_write(*args, **kwargs):
            assert admin_users._flag_cache is sentinel
            return original_ban(*args, **kwargs)

        monkeypatch.setattr(store, "ban_user", ban_after_write)
        assert client.post("/api/admin/users/u1/ban", json={"reason": "spam"}).status_code == 200
        assert admin_users._flag_cache is None

        monkeypatch.setattr(admin_users, "_flag_cache", sentinel)
        original_unban = store.unban_user

        def unban_after_write(*args, **kwargs):
            assert admin_users._flag_cache is sentinel
            return original_unban(*args, **kwargs)

        monkeypatch.setattr(store, "unban_user", unban_after_write)
        assert client.post("/api/admin/users/u1/unban").status_code == 200
        assert admin_users._flag_cache is None

    def test_cannot_ban_self(self, api):
        client, store, events = api
        _member(store, "admin-1", tier="org_admin")
        assert client.post("/api/admin/users/admin-1/ban", json={"reason": "x"}).status_code == 400
        assert not store.get_user("admin-1").banned and events == []

    def test_cannot_ban_platform_admin(self, api):
        client, store, _ = api
        _member(store, "pa", tier="platform_admin")
        assert client.post("/api/admin/users/pa/ban", json={"reason": "x"}).status_code == 400
        assert not store.get_user("pa").banned

    def test_404(self, api):
        client, _, _ = api
        assert client.post("/api/admin/users/ghost/ban", json={"reason": "x"}).status_code == 404
        assert client.post("/api/admin/users/ghost/unban").status_code == 404

    def test_reject_alias_bans(self, api):
        client, store, events = api
        _member(store, "u1", tier="pending")
        r = client.post("/api/admin/users/u1/reject")
        assert r.status_code == 200
        assert store.get_user("u1").ban_reason == "Rejected by admin"
        assert events[0][0] == "user.banned"

    def test_approve_alias_calls_activate_user(self, api, monkeypatch):
        client, store, _ = api
        _member(store, "u1", tier="pending")
        calls = []

        def fake_activate(user_id, *, actor="", warnings=None):
            calls.append((user_id, actor))
            return store.activate(user_id, activated_by=actor)

        monkeypatch.setattr(admin_routes, "activate_user", fake_activate)
        r = client.post("/api/admin/users/u1/approve")
        assert r.status_code == 200 and r.json()["status"] == "approved"
        assert [c[0] for c in calls] == ["u1"] and store.get_user("u1").tier == "member"
        assert client.post("/api/admin/users/ghost/approve").status_code == 404

    def test_list_status_filter(self, api):
        client, store, _ = api
        _member(store, "u1")
        _member(store, "u2")
        store.ban_user("u2", "a", "r")
        r = client.get("/api/admin/users?status=banned")
        assert [u["user_id"] for u in r.json()["users"]] == ["u2"] and r.json()["total"] == 1
        assert client.get("/api/admin/users?status=bogus").status_code == 400


class _Job:
    def __init__(self, by, started, completed, frames, status="completed", job_type="inference"):
        self.submitted_by = by
        self.started_at = started
        self.completed_at = completed
        self.total_frames = frames
        self.current_frame = frames
        self.billable_frames = frames
        self.job_type = SimpleNamespace(value=job_type)
        self.params = {}
        self.phase = ""
        self.status = SimpleNamespace(value=status)


class TestOverview:
    def test_shape_and_content(self, api, monkeypatch):
        client, store, _ = api
        now = time.time()
        _member(store, "old", "old@example.com", at=now - 20 * 86400)
        _member(store, "new", "new@example.com", at=now - 3600)
        _member(store, "pend", "pend@example.com", tier="pending", at=now - 7200)
        _member(store, "bad", "bad@example.com", at=now - 600)
        store.ban_user("bad", "admin-1", "spam")

        queue = SimpleNamespace(
            running_jobs=[],
            history_snapshot=[
                _Job("old", now - 500, now - 400, 10),
                _Job("old", now - 300, now - 200, 5),
                _Job("new", now - 100, now - 90, 3),
                _Job("new", now - 5000, 0, 0, "cancelled"),  # no end time, must not count as still running
                _Job("old", now - 90 * 86400, now - 90 * 86400 + 5, 99),  # outside window
                _Job("ghost", now - 100, now - 50, 1),  # unknown user
            ],
        )
        monkeypatch.setattr("web.api.deps.get_queue", lambda: queue)

        seen = {}

        def fake_flags(accounts, *, now=None, with_metadata=False):
            seen["ids"] = {a.user_id for a in accounts}
            from web.api.account_flags import Flag

            return (
                {"new": [Flag("similar_email", "dup", ("old",))]},
                {"skipped_rules": [], "truncated_rules": [], "recent_window": {"days": 30, "cap": 80, "scanned": 3}},
            )

        monkeypatch.setattr(admin_users, "flag_accounts", fake_flags)

        body = client.get("/api/admin/users/overview?days=30").json()
        assert set(body) == {
            "counts",
            "top_users",
            "new_accounts",
            "flagged",
            "skipped_rules",
            "truncated_rules",
            "recent_window",
        }
        assert body["skipped_rules"] == []
        assert body["truncated_rules"] == []
        assert body["recent_window"] == {"days": 30, "cap": 80, "scanned": 3}
        assert body["counts"] == {"total": 4, "pending": 1, "banned": 1, "new_7d": 3}
        assert [t["user"]["user_id"] for t in body["top_users"]] == ["old", "new"]
        assert body["top_users"][0]["jobs"] == 2 and body["top_users"][0]["frames"] == 15
        assert body["top_users"][0]["credits_used"] == 22.5
        assert body["top_users"][1]["credits_used"] == 4.5
        assert [u["user_id"] for u in body["new_accounts"]] == ["bad", "new", "pend"]
        assert seen["ids"] == {"old", "new", "pend"}  # banned excluded
        assert body["flagged"] == [
            {
                "user": body["flagged"][0]["user"],
                "reasons": [{"code": "similar_email", "detail": "dup", "related_user_ids": ["old"]}],
            }
        ]
        assert body["flagged"][0]["user"]["user_id"] == "new"

    def test_real_flag_accounts_unmocked(self, api, monkeypatch):
        client, store, _ = api
        now = time.time()
        _member(store, "orig", "jane.doe@gmail.com", at=now - 20 * 86400)
        _member(store, "dupe", "janedoe+x@gmail.com", at=now - 3600)
        _member(store, "bannedtwin", "j.a.n.e.doe@gmail.com", at=now - 600)
        store.ban_user("bannedtwin", "admin-1", "spam")
        _member(store, "clean", "someone.else@acme.io", at=now - 5 * 86400)
        monkeypatch.setattr("web.api.deps.get_queue", lambda: SimpleNamespace(running_jobs=[], history_snapshot=[]))

        flagged = client.get("/api/admin/users/overview").json()["flagged"]
        by_id = {f["user"]["user_id"]: f["reasons"] for f in flagged}
        assert set(by_id) == {"orig", "dupe"}  # banned account neither flagged nor related
        for uid, other in (("orig", "dupe"), ("dupe", "orig")):
            assert [(r["code"], r["related_user_ids"]) for r in by_id[uid]] == [("similar_email", [other])]

    def test_flagged_status_filter(self, api):
        client, store, _ = api
        now = time.time()
        _member(store, "orig", "jane.doe@gmail.com", at=now - 20 * 86400)
        _member(store, "dupe", "janedoe+x@gmail.com", at=now - 3600)
        _member(store, "both", "j.anedoe@mailinator.com", at=now - 30 * 86400)
        _member(store, "bannedtwin", "j.a.n.e.doe@gmail.com", at=now - 600)
        store.ban_user("bannedtwin", "admin-1", "spam")
        _member(store, "clean", "someone.else@acme.io", at=now - 5 * 86400)

        def ids(query=""):
            body = client.get(f"/api/admin/users?status=flagged{query}").json()
            return [u["user_id"] for u in body["users"]], body["total"]

        everyone, total = ids()
        assert set(everyone) == {"orig", "dupe", "both"} and total == 3
        assert everyone.index("dupe") < everyone.index("orig")  # same number of reasons: newest first
        assert ids("&q=janedoe%2Bx") == (["dupe"], 1)
        assert ids("&page=2&page_size=2") == (everyone[2:], 3)
        assert "orgs" in client.get("/api/admin/users?status=flagged").json()["users"][0]

    def test_flagged_accounts_with_more_reasons_come_first(self, api, monkeypatch):
        from web.api.account_flags import Flag

        client, store, _ = api
        now = time.time()
        _member(store, "one", "one@acme.io", at=now - 60)
        _member(store, "two", "two@acme.io", at=now - 9000)
        flags = {"one": [Flag("a", "x")], "two": [Flag("a", "x"), Flag("b", "y")]}
        monkeypatch.setattr(admin_users, "flag_accounts", lambda *a, **k: (flags, {}))
        body = client.get("/api/admin/users?status=flagged").json()
        assert [u["user_id"] for u in body["users"]] == ["two", "one"]
