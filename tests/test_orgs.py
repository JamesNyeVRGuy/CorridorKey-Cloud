"""Tests for the organization model (CRKY-4)."""

from contextlib import contextmanager

import pytest

from tests._memory_storage import MemoryStorage
from web.api import database
from web.api import orgs as orgs_mod
from web.api.orgs import Org, OrgMember, OrgStore, heal_missing_personal_orgs


@pytest.fixture
def org_store(migrated_postgres, monkeypatch):
    """Create an OrgStore backed by migrated Postgres."""
    monkeypatch.setattr(orgs_mod, "_org_store", None)
    yield OrgStore()
    orgs_mod._org_store = None


class TestOrgCRUD:
    def test_create_org(self, org_store):
        org = org_store.create_org("Test Studio", "user-1")
        assert org.name == "Test Studio"
        assert org.owner_id == "user-1"
        assert not org.personal
        assert len(org.org_id) == 12

    def test_get_org(self, org_store):
        org = org_store.create_org("Studio A", "user-1")
        fetched = org_store.get_org(org.org_id)
        assert fetched is not None
        assert fetched.name == "Studio A"

    def test_get_nonexistent_org(self, org_store):
        assert org_store.get_org("nonexistent") is None

    def test_list_orgs(self, org_store):
        org_store.create_org("A", "user-1")
        org_store.create_org("B", "user-2")
        orgs = org_store.list_orgs()
        assert len(orgs) == 2
        names = {o.name for o in orgs}
        assert names == {"A", "B"}

    def test_delete_org(self, org_store):
        org = org_store.create_org("Doomed", "user-1")
        assert org_store.delete_org(org.org_id)
        assert org_store.get_org(org.org_id) is None

    def test_delete_nonexistent(self, org_store):
        assert not org_store.delete_org("nope")

    def test_delete_removes_memberships(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        org_store.add_member(org.org_id, "user-2")
        org_store.delete_org(org.org_id)
        assert org_store.list_members(org.org_id) == []


class TestMembership:
    def test_owner_auto_added(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        members = org_store.list_members(org.org_id)
        assert len(members) == 1
        assert members[0].user_id == "user-1"
        assert members[0].role == "owner"

    def test_add_member(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        member = org_store.add_member(org.org_id, "user-2", role="member")
        assert member.user_id == "user-2"
        assert member.role == "member"
        assert len(org_store.list_members(org.org_id)) == 2

    def test_add_duplicate_is_noop(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        org_store.add_member(org.org_id, "user-2")
        org_store.add_member(org.org_id, "user-2")  # duplicate
        members = org_store.list_members(org.org_id)
        user2_members = [m for m in members if m.user_id == "user-2"]
        assert len(user2_members) == 1

    def test_remove_member(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        org_store.add_member(org.org_id, "user-2")
        assert org_store.remove_member(org.org_id, "user-2")
        assert len(org_store.list_members(org.org_id)) == 1

    def test_remove_nonexistent(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        assert not org_store.remove_member(org.org_id, "ghost")

    def test_is_member(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        assert org_store.is_member(org.org_id, "user-1")
        assert not org_store.is_member(org.org_id, "outsider")

    def test_is_org_admin(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        org_store.add_member(org.org_id, "user-2", role="admin")
        org_store.add_member(org.org_id, "user-3", role="member")
        assert org_store.is_org_admin(org.org_id, "user-1")  # owner
        assert org_store.is_org_admin(org.org_id, "user-2")  # admin
        assert not org_store.is_org_admin(org.org_id, "user-3")  # member

    def test_update_member_role(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        org_store.add_member(org.org_id, "user-2", role="member")
        updated = org_store.update_member_role(org.org_id, "user-2", "admin")
        assert updated is not None
        assert updated.role == "admin"

    def test_update_role_nonexistent(self, org_store):
        org = org_store.create_org("Studio", "user-1")
        assert org_store.update_member_role(org.org_id, "ghost", "admin") is None


class TestUserOrgs:
    def test_list_user_orgs(self, org_store):
        org_store.create_org("Studio A", "user-1")
        org2 = org_store.create_org("Studio B", "user-2")
        org_store.add_member(org2.org_id, "user-1")
        orgs = org_store.list_user_orgs("user-1")
        assert len(orgs) == 2

    def test_list_user_orgs_empty(self, org_store):
        org_store.create_org("Studio", "user-1")
        assert org_store.list_user_orgs("outsider") == []


class TestPersonalOrg:
    def test_ensure_personal_org_creates(self, org_store):
        org = org_store.ensure_personal_org("user-1", "alice@studio.com")
        assert org.personal
        assert org.owner_id == "user-1"
        assert "alice" in org.name

    def test_ensure_personal_org_idempotent(self, org_store):
        org1 = org_store.ensure_personal_org("user-1", "alice@studio.com")
        org2 = org_store.ensure_personal_org("user-1", "alice@studio.com")
        assert org1.org_id == org2.org_id

    def test_get_personal_org(self, org_store):
        org_store.ensure_personal_org("user-1", "bob@test.com")
        personal = org_store.get_personal_org("user-1")
        assert personal is not None
        assert personal.personal

    def test_personal_org_not_confused_with_regular(self, org_store):
        org_store.create_org("Regular Org", "user-1")
        assert org_store.get_personal_org("user-1") is None


class TestDataclasses:
    def test_org_to_dict(self):
        org = Org(org_id="abc", name="Test", owner_id="u1", personal=True, created_at=123.0)
        d = org.to_dict()
        assert d["org_id"] == "abc"
        assert d["personal"] is True

    def test_org_member_to_dict(self):
        m = OrgMember(user_id="u1", org_id="o1", role="admin", joined_at=456.0)
        d = m.to_dict()
        assert d["role"] == "admin"
        assert d["joined_at"] == 456.0


class TestRequiresPostgres:
    @pytest.fixture(autouse=True)
    def _no_postgres(self, monkeypatch):
        storage = MemoryStorage()

        @contextmanager
        def _none_conn():
            yield None

        monkeypatch.setattr(database, "get_storage", lambda: storage)
        monkeypatch.setattr(database, "get_pg_conn", _none_conn)
        monkeypatch.setattr(orgs_mod, "_org_store", None)
        self.storage = storage

    def test_every_org_method_raises_without_postgres(self):
        store = OrgStore()
        calls = [
            lambda: store.create_org("Studio", "u1"),
            lambda: store.create_team_org("Team", "u1", 2),
            lambda: store.list_owned_orgs("u1"),
            lambda: store.list_deleted_orgs(),
            lambda: store.get_org("o1"),
            lambda: store.rename_org("o1", "New"),
            lambda: store.list_orgs(),
            lambda: store.list_user_orgs("u1"),
            lambda: store.get_personal_org("u1"),
            lambda: store.ensure_personal_org("u1", "u1@example.test"),
            lambda: store.add_member("o1", "u1"),
            lambda: store.remove_member("o1", "u1"),
            lambda: store.list_members("o1"),
            lambda: store.get_member("o1", "u1"),
            lambda: store.is_org_admin("o1", "u1"),
            lambda: store.is_member("o1", "u1"),
            lambda: store.update_member_role("o1", "u1", "admin"),
            lambda: store.delete_org("o1"),
            lambda: store.restore_org("o1", 2),
            lambda: store.purge_org("o1"),
            lambda: store.try_purge_org("o1", 0.0),
            heal_missing_personal_orgs,
        ]
        for call in calls:
            with pytest.raises(RuntimeError, match="needs Postgres"):
                call()
        assert self.storage.settings == {}

    def test_retention_skips_org_when_db_unavailable(self, tmp_path, monkeypatch):
        from web.api import clip_retention

        org_dir = tmp_path / "org-1"
        cas_dir = org_dir / ".cas"
        cas_dir.mkdir(parents=True)
        sentinel = cas_dir / "keep.bin"
        sentinel.write_bytes(b"data")

        assert clip_retention._get_org_tier("org-1") is None
        monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: clip_retention.RetentionPolicy())
        stats: dict = {}
        result = clip_retention.cleanup_once(str(tmp_path), stats=stats)
        assert sentinel.exists()
        assert result == {}
        assert stats["bytes_freed"] == 0

    def test_no_deletion_notice_when_the_tier_is_unknown(self, tmp_path):
        from web.api.clip_retention import RetentionContext, RetentionPolicy

        context = RetentionContext(RetentionPolicy(enabled=True), default_org_id="org-1")
        assert context.policy_for_org() is None
        assert context.for_clip(str(tmp_path)) is None

    def test_ws_closes_1013_instead_of_using_stale_jwt_orgs(self, monkeypatch):
        import asyncio
        from unittest.mock import AsyncMock

        from web.api import ws as ws_mod

        monkeypatch.setattr("web.api.auth.AUTH_ENABLED", True)
        monkeypatch.setattr(
            ws_mod,
            "_validate_ws_token",
            lambda _tok: {
                "sub": "u1",
                "exp": 9_999_999_999,
                "app_metadata": {"tier": "member", "org_ids": ["stale-org"]},
            },
        )
        monkeypatch.setattr("web.api.auth.account_state", lambda _uid, _claims: ("member", False))
        connect_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(ws_mod.manager, "connect", connect_mock)

        sock = AsyncMock()
        sock.query_params = {"token": "jwt"}
        sock.headers = {}
        sock.cookies = {}
        sock.receive_text = AsyncMock(return_value='{"type": "auth", "token": "jwt"}')

        asyncio.run(ws_mod.websocket_endpoint(sock))
        sock.close.assert_awaited_once_with(code=1013, reason="Try again later")
        connect_mock.assert_not_awaited()

    def test_node_clip_lookup_does_not_turn_db_error_into_404(self):
        from types import SimpleNamespace

        from fastapi import HTTPException

        from web.api.routes import nodes as nodes_routes

        job = SimpleNamespace(org_id="org-1", clip_name="shot")
        not_found = HTTPException(status_code=404, detail="missing")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("web.api.org_isolation.AUTH_ENABLED", True)
            mp.setattr("web.api.org_isolation._base_clips_dir", "/tmp")
            with pytest.raises(RuntimeError, match="needs Postgres"):
                nodes_routes._clip_for_job(job, not_found)

    def test_no_login_mode_starts_and_lists_without_org_blob_store(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        from web.api.app import create_app

        monkeypatch.setenv("CK_AUTH_ENABLED", "false")
        monkeypatch.setenv("CK_GPU_MOCK", "true")
        monkeypatch.setenv("CK_CLIPS_DIR", str(tmp_path))
        monkeypatch.setattr(database, "_backend", self.storage)

        app = create_app()
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            assert client.get("/api/projects").status_code == 200
            assert client.get("/api/jobs").status_code == 200
            assert client.get("/api/orgs").status_code == 200
            assert client.post("/api/projects", json={"name": "local"}).status_code == 200
        assert "orgs" not in self.storage.settings
        assert "org_members" not in self.storage.settings
