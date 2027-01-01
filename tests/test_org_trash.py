"""Soft-delete, 7-day restore, and safe purge for team organizations."""

from __future__ import annotations

import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from backend.job_queue import GPUJob, GPUJobQueue, JobType
from tests.test_legacy_state_import_postgres import _rows, backend  # noqa: F401  (fixture)
from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import (
    clip_retention,
    credit_guard,
    database,
    node_tokens,
    org_isolation,
    storage_quota,
)
from web.api import orgs as orgs_mod
from web.api.auth import UserContext
from web.api.gpu_credits import add_consumed, add_contributed, get_org_credits, settle_deleted_org
from web.api.migrate import run_migrations
from web.api.nodes import NodeInfo, NodeRegistry
from web.api.orgs import OrgLimitReached, OrgStore, get_org_delete_grace_days
from web.api.routes import nodes_mgmt
from web.api.routes import orgs as org_routes
from web.api.users import UserStore

HOUR = 3600
DAY = 86400


@pytest.fixture(params=["json", "postgres"])
def env(request, tmp_path, monkeypatch):
    """Org store, job queue, node registry, and base clips dir on JSON and Postgres."""
    is_pg = request.param == "postgres"
    if is_pg:
        request.getfixturevalue("backend")

    monkeypatch.setattr(orgs_mod, "_org_store", None)
    monkeypatch.setattr(node_tokens, "_store", None)
    for mod in (credit_guard, org_isolation, org_routes, storage_quota, nodes_mgmt):
        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
    monkeypatch.setattr(credit_guard, "CREDIT_RATIO", 2.0)
    monkeypatch.setattr(credit_guard, "CREDIT_GRACE", HOUR)
    monkeypatch.setenv("CK_ORG_DELETE_GRACE_DAYS", "7")

    queue = GPUJobQueue()
    nodes = NodeRegistry()
    monkeypatch.setattr("web.api.deps.get_queue", lambda: queue)
    monkeypatch.setattr("web.api.deps.get_node_state", lambda: nodes)
    monkeypatch.setattr("web.api.ws.manager.send_node_offline", lambda *a, **k: None)

    audits: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        "web.api.audit.audit_log",
        lambda action, *, target_id="", details=None, **kw: audits.append((action, target_id, details or {})),
    )

    org_isolation.set_base_clips_dir(str(tmp_path))
    users = UserStore()
    users.record_signup("u1", "owner@example.test")
    users.set_tier("u1", "contributor")
    users.record_signup("u2", "stranger@example.test")
    users.set_tier("u2", "contributor")
    users.record_signup("admin", "admin@example.test")
    users.set_tier("admin", "platform_admin")
    monkeypatch.setattr("web.api.users.get_user_store", lambda: users)
    monkeypatch.setattr(org_routes, "get_user_store", lambda: users)

    storage_quota._usage_cache.clear()
    yield SimpleNamespace(
        store=orgs_mod.get_org_store(),
        tokens=node_tokens.get_node_token_store(),
        users=users,
        queue=queue,
        nodes=nodes,
        base=tmp_path,
        audits=audits,
        is_pg=is_pg,
    )
    orgs_mod._org_store = None
    node_tokens._store = None
    storage_quota._usage_cache.clear()


def _req(user_id: str = "u1", tier: str = "contributor", org_id: str = "", query: dict | None = None):
    return SimpleNamespace(
        headers={"X-Org-Id": org_id} if org_id else {},
        query_params=query or {},
        client=SimpleNamespace(host="127.0.0.1"),
        state=SimpleNamespace(user=UserContext(user_id=user_id, tier=tier, email=f"{user_id}@example.test")),
    )


def _create_team(user_id: str = "u1", tier: str = "contributor", name: str = "Team") -> dict:
    return org_routes.create_org(org_routes.CreateOrgRequest(name=name), _req(user_id=user_id, tier=tier))


def _write_clip_file(base, org_id: str, size: int = 1024, name: str = "shot.exr") -> str:
    path = base / org_id / "proj" / "clips" / "c1" / "Source" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return str(path)


class TestSoftDeleteVisibilityAndAuth:
    def test_hidden_everywhere_after_delete(self, env):
        store = env.store
        home = store.ensure_personal_org("u1", "owner@example.test")
        team = _create_team(name="Alpha")
        tid = team["org_id"]
        store.add_member(tid, "u2", role="admin")
        tok = env.tokens.generate(tid, "box-1", "u1")
        _write_clip_file(env.base, tid)

        resp = org_routes.delete_org(tid, _req())
        assert resp == {"status": "deleted"}
        assert any(a == "org.deleted" and t == tid for a, t, _ in env.audits)

        # Store lookups treat it as nonexistent unless explicitly requested
        assert store.get_org(tid) is None
        assert store.get_org(tid, include_deleted=True) is not None
        assert tid not in {o.org_id for o in store.list_orgs()}
        assert tid in {o.org_id for o in store.list_orgs(include_deleted=True)}
        assert tid not in {o.org_id for o in store.list_user_orgs("u1")}
        assert tid not in {o.org_id for o in store.list_user_orgs("u2")}
        assert tid not in {o.org_id for o in store.list_owned_orgs("u1")}
        assert tid in {o.org_id for o in store.list_owned_orgs("u1", include_deleted=True)}
        assert store.list_members(tid) == []
        assert len(store.list_members(tid, include_deleted=True)) == 2
        assert store.get_member(tid, "u1") is None
        assert not store.is_member(tid, "u1")
        assert not store.is_org_admin(tid, "u2")
        assert store.rename_org(tid, "Renamed") is None
        assert not store.remove_member(tid, "u2")
        assert store.update_member_role(tid, "u2", "member") is None

        # API routes return 404 for both owner and platform admin
        for req in (_req("u1", "contributor"), _req("admin", "platform_admin")):
            with pytest.raises(HTTPException) as exc:
                org_routes.get_org(tid, req)
            assert exc.value.status_code == 404
            for fn in (
                lambda r=req: org_routes.list_members(tid, r),
                lambda r=req: org_routes.get_credits(tid, r),
                lambda r=req: org_routes.get_storage_info(tid, r),
                lambda r=req: org_routes.get_ip_allowlist(tid, r),
                lambda r=req: org_routes.list_org_webhooks(tid, r),
                lambda r=req: org_routes.delete_org_webhook(tid, "hook-1", r),
                lambda r=req: org_routes.test_org_webhook(tid, "hook-1", r),
                lambda r=req: org_routes.get_org_preferences(tid, r),
            ):
                with pytest.raises(HTTPException) as exc:
                    fn()
                assert exc.value.status_code == 404

        # Cannot switch to deleted org via header or query param (owner or admin)
        assert org_isolation.resolve_org_id(_req("u1", "contributor", org_id=tid)) == home.org_id
        assert org_isolation.resolve_org_id(_req("u1", "contributor", query={"org": tid})) == home.org_id
        admin_home = store.ensure_personal_org("admin", "admin@example.test")
        assert org_isolation.resolve_org_id(_req("admin", "platform_admin", org_id=tid)) == admin_home.org_id

        # Cannot access clip path of deleted org
        with pytest.raises(HTTPException) as exc:
            org_isolation.validate_clip_access(_req("u1", "contributor"), str(env.base / tid / "proj" / "clips" / "c1"))
        assert exc.value.status_code == 403

        # Node token is rejected while deleted and hidden from token listings
        assert env.tokens.validate(tok.token) is None
        assert env.tokens.list_for_org(tid) == []
        with pytest.raises(HTTPException) as exc:
            nodes_mgmt.list_node_tokens(_req("admin", "platform_admin"), org_id=tid)
        assert exc.value.status_code == 404
        assert nodes_mgmt.list_node_tokens(_req("admin", "platform_admin")) == {"tokens": []}

        # GET /api/orgs reports deleted_orgs only for the owner
        owner_list = org_routes.list_my_orgs(_req("u1", "contributor"))
        assert len(owner_list["deleted_orgs"]) == 1
        item = owner_list["deleted_orgs"][0]
        assert item["org_id"] == tid
        assert item["name"] == "Alpha"
        assert pytest.approx(item["purge_at"] - item["deleted_at"]) == 7 * DAY
        assert org_routes.list_my_orgs(_req("u2", "contributor"))["deleted_orgs"] == []

    def test_delete_cancels_jobs_unregisters_nodes_and_keeps_charges(self, env):
        home = env.store.ensure_personal_org("u1", "owner@example.test")
        team = _create_team(name="Render Team")
        other = _create_team(user_id="u2", name="Other Team")
        tid = team["org_id"]

        queued = GPUJob(JobType.INFERENCE, "clip_q", org_id=tid)
        running = GPUJob(JobType.INFERENCE, "clip_r", org_id=tid)
        other_job = GPUJob(JobType.INFERENCE, "clip_o", org_id=other["org_id"])
        env.queue.submit(queued)
        env.queue.submit(running)
        env.queue.submit(other_job)
        claimed = env.queue.claim_job("local")
        assert claimed is not None
        # Make sure the right one is running
        running_job = claimed
        env.nodes.register(NodeInfo(node_id="n-team", name="n-team", host="h", org_id=tid))
        env.nodes.register(NodeInfo(node_id="n-other", name="n-other", host="h", org_id=other["org_id"]))

        org_routes.delete_org(tid, _req())

        # Queued job cancelled immediately; running job has cancel requested; other org untouched
        assert env.queue.queue_snapshot == [other_job] or [j.id for j in env.queue.queue_snapshot] == [other_job.id]
        assert running_job.is_cancelled
        assert env.nodes.get_node("n-team") is None
        assert not env.nodes.is_dismissed("n-team")
        assert env.nodes.get_node("n-other") is not None

        # Use charged after delete still lands on the deleted org row and counts for the owner
        add_consumed(tid, HOUR)
        assert get_org_credits(tid).consumed_seconds == HOUR
        assert get_org_credits(home.org_id).consumed_seconds == 0
        budget = credit_guard.get_budget(home.org_id)
        assert budget.available() == 0
        assert not budget.allows(60)


class TestQuotaAndSlotLimit:
    def test_upload_delete_upload_cannot_pass_quota(self, env, monkeypatch):
        gb = storage_quota._GB
        monkeypatch.setattr(storage_quota, "DEFAULT_TEAM_QUOTA", 10 * gb)
        used: dict[str, int] = {}
        monkeypatch.setattr(storage_quota, "get_org_disk_usage", lambda oid: used.get(oid, 0))

        first = _create_team(name="First")["org_id"]
        used[first] = 8 * gb
        storage_quota.check_storage_quota(_req(org_id=first), 2 * gb)
        storage_quota.finish_upload(_req(org_id=first))

        org_routes.delete_org(first, _req())
        second = _create_team(name="Second")["org_id"]
        used[second] = 0

        # Slot is free immediately, but deleted team's 8 GB still counts
        info = storage_quota.get_org_storage_info(second)
        assert info["deleted_gb"] == 8.0
        assert info["shared_used_gb"] == 8.0
        assert info["remaining_gb"] == 2.0

        with pytest.raises(HTTPException) as exc:
            storage_quota.check_storage_quota(_req(org_id=second), 3 * gb)
        assert exc.value.status_code == 413

        # After purge, quota is free again and deleted_gb returns to 0
        deleted = env.store.get_org(first, include_deleted=True)
        clip_retention.purge_deleted_orgs(str(env.base), now=deleted.deleted_at + 8 * DAY)
        info_after = storage_quota.get_org_storage_info(second)
        assert info_after["deleted_gb"] == 0.0
        assert info_after["shared_used_gb"] == 0.0
        assert info_after["remaining_gb"] == 10.0

    def test_slot_free_immediately_on_delete(self, env):
        first = _create_team(name="T1")["org_id"]
        _create_team(name="T2")
        with pytest.raises(HTTPException) as exc:
            _create_team(name="T3")
        assert exc.value.status_code == 403

        org_routes.delete_org(first, _req())
        listed = org_routes.list_my_orgs(_req())
        assert (listed["team_orgs_owned"], listed["team_orgs_limit"]) == (1, 2)
        _create_team(name="T3")


class TestRestore:
    def test_restore_brings_back_members_clips_tokens_and_settings(self, env):
        tid = _create_team(name="Comeback")["org_id"]
        env.store.add_member(tid, "u2", role="admin")
        tok = env.tokens.generate(tid, "rig", "u1")
        clip_file = _write_clip_file(env.base, tid, size=512)

        org_routes.delete_org(tid, _req())
        assert env.store.get_org(tid) is None
        assert env.tokens.validate(tok.token) is None

        restored = org_routes.restore_org(tid, _req())
        assert restored["org_id"] == tid
        assert restored["name"] == "Comeback"
        assert env.store.get_org(tid) is not None
        assert env.store.is_org_admin(tid, "u2")
        assert env.tokens.validate(tok.token) is not None
        assert os.path.isfile(clip_file)
        assert any(a == "org.restored" and t == tid for a, t, _ in env.audits)

    def test_restore_access_and_error_cases(self, env):
        t1 = _create_team(name="T1")["org_id"]
        # Not deleted -> 409
        with pytest.raises(HTTPException) as exc:
            org_routes.restore_org(t1, _req())
        assert exc.value.status_code == 409

        org_routes.delete_org(t1, _req())

        # Stranger -> 403
        with pytest.raises(HTTPException) as exc:
            org_routes.restore_org(t1, _req("u2", "contributor"))
        assert exc.value.status_code == 403

        # Fill both contributor slots -> restore fails with 403
        _create_team(name="T2")
        t3 = _create_team(name="T3")["org_id"]
        with pytest.raises(HTTPException) as exc:
            org_routes.restore_org(t1, _req())
        assert exc.value.status_code == 403
        assert "team organization" in exc.value.detail

        # Platform admin also respects the owner's slot limit
        with pytest.raises(HTTPException) as exc:
            org_routes.restore_org(t1, _req("admin", "platform_admin"))
        assert exc.value.status_code == 403

        # Free a slot and admin can restore
        org_routes.delete_org(t3, _req())
        assert org_routes.restore_org(t1, _req("admin", "platform_admin"))["org_id"] == t1

        # Past grace window -> 410
        org_routes.delete_org(t1, _req())
        deleted = env.store.get_org(t1, include_deleted=True)
        with patch("web.api.routes.orgs.time.time", return_value=deleted.deleted_at + 7 * DAY + 1):
            with pytest.raises(HTTPException) as exc:
                org_routes.restore_org(t1, _req())
            assert exc.value.status_code == 410

        # After purge -> 404
        clip_retention.purge_deleted_orgs(str(env.base), now=deleted.deleted_at + 8 * DAY)
        with pytest.raises(HTTPException) as exc:
            org_routes.restore_org(t1, _req())
        assert exc.value.status_code == 404

    def test_parallel_restore_cannot_pass_slot_limit(self, backend):  # noqa: F811
        store = OrgStore()
        store.create_team_org("Live", "u1", 2)
        d1 = store.create_team_org("D1", "u1", 2).org_id
        d2 = store.create_team_org("D2", "u1", None).org_id
        store.delete_org(d1)
        store.delete_org(d2)

        def _try(oid):
            try:
                return store.restore_org(oid, 2, grace_days=7)
            except OrgLimitReached:
                return None

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(_try, [d1, d2]))
        assert sum(r is not None for r in results) == 1
        assert _rows("SELECT COUNT(*) FROM ck.orgs WHERE owner_id = 'u1' AND deleted_at IS NULL") == [(2,)]


class TestPurge:
    def test_grace_days_minimum_is_one(self, monkeypatch):
        monkeypatch.setenv("CK_ORG_DELETE_GRACE_DAYS", "0")
        assert get_org_delete_grace_days() == 1
        monkeypatch.setenv("CK_ORG_DELETE_GRACE_DAYS", "-5")
        assert get_org_delete_grace_days() == 1
        monkeypatch.setenv("CK_ORG_DELETE_GRACE_DAYS", "bad")
        assert get_org_delete_grace_days() == 7

    def test_purge_timing_files_credits_and_idempotency(self, env):
        home = env.store.ensure_personal_org("u1", "owner@example.test")
        tid = _create_team(name="Doomed")["org_id"]
        env.store.add_member(tid, "u2", role="member")
        tok = env.tokens.generate(tid, "rig", "u1")
        _write_clip_file(env.base, tid, size=2048)

        # Org-keyed download cache dir
        real_org_dir = os.path.realpath(str(env.base / tid))
        dl_key = hashlib.sha256(real_org_dir.encode()).hexdigest()[:16]
        dl_dir = env.base / ".cache" / "preview_videos" / "downloads" / dl_key
        dl_dir.mkdir(parents=True)
        (dl_dir / "dl_tmp.zip").write_bytes(b"zip")

        # Unknown org folder (deleted before soft-delete existed) must not be touched
        unknown = env.base / "legacydead01" / "file.txt"
        unknown.parent.mkdir(parents=True)
        unknown.write_bytes(b"keep")

        add_contributed(tid, HOUR)
        add_consumed(tid, 3 * HOUR)  # 2h earned + 1h free

        org_routes.delete_org(tid, _req())
        deleted_at = env.store.get_org(tid, include_deleted=True).deleted_at

        # Before 7 days: nothing purged
        assert clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 6 * DAY) == []
        assert (env.base / tid).is_dir()
        assert dl_dir.is_dir()
        assert env.store.get_org(tid, include_deleted=True) is not None
        assert get_org_credits(home.org_id).consumed_seconds == 0

        # At/after 7 days: purged cleanly
        purged = clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 7 * DAY + 1)
        assert purged == [tid]
        assert not (env.base / tid).exists()
        assert not dl_dir.exists()
        assert unknown.is_file()
        assert env.store.get_org(tid, include_deleted=True) is None
        assert env.store.list_members(tid, include_deleted=True) == []
        assert env.tokens.list_all() == []
        assert env.tokens.validate(tok.token) is None
        assert get_org_credits(home.org_id).consumed_seconds == HOUR
        assert any(a == "org.purged" and t == tid for a, t, _ in env.audits)

        # Running purge a second time and settling again is harmless and settles once
        assert clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 9 * DAY) == []
        assert settle_deleted_org(tid, home.org_id, 2.0) is False
        assert get_org_credits(home.org_id).consumed_seconds == HOUR

    def test_purge_skips_active_jobs_and_survives_crash_retry(self, env):
        home = env.store.ensure_personal_org("u1", "owner@example.test")
        tid = _create_team(name="Busy")["org_id"]
        _write_clip_file(env.base, tid, size=100)
        add_consumed(tid, 600)

        org_routes.delete_org(tid, _req())
        deleted_at = env.store.get_org(tid, include_deleted=True).deleted_at

        # Simulate a running job that has not finished yet
        job = GPUJob(JobType.INFERENCE, "shot", org_id=tid)
        env.queue.submit(job)
        env.queue.claim_job("local")
        assert clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 8 * DAY) == []
        assert (env.base / tid).is_dir()
        assert env.store.get_org(tid, include_deleted=True) is not None

        # Finish job, then simulate a crash after files were deleted (before row commit)
        env.queue.mark_cancelled(job)
        real_delete = clip_retention._delete_org_files

        def _crash_after_delete(base, oid):
            real_delete(base, oid)
            raise RuntimeError("simulated crash")

        with patch.object(clip_retention, "_delete_org_files", side_effect=_crash_after_delete):
            assert clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 8 * DAY) == []
        assert not (env.base / tid).exists()
        assert env.store.get_org(tid, include_deleted=True) is not None
        assert get_org_credits(home.org_id).consumed_seconds == 0

        # Next cycle completes the purge cleanly and settles credits once
        assert clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 8 * DAY) == [tid]
        assert env.store.get_org(tid, include_deleted=True) is None
        assert get_org_credits(home.org_id).consumed_seconds == 600

    def test_purge_runs_even_when_clip_retention_disabled(self, env):
        disabled = clip_retention.RetentionPolicy(enabled=False, check_interval=0)
        stop_event = threading.Event()
        calls: list[str] = []

        def _record_purge(base, *, should_stop):
            calls.append(base)
            stop_event.set()
            return []

        with (
            patch.object(clip_retention, "get_retention_policy", return_value=disabled),
            patch.object(clip_retention, "_acquire_lock", return_value="tok"),
            patch.object(clip_retention, "_release_lock"),
            patch("web.api.cache_runs.run_retention", return_value=None),
            patch("web.api.cache_runs.run_sweep", return_value={}),
            patch.object(clip_retention, "purge_deleted_orgs", side_effect=_record_purge),
        ):
            clip_retention.cleanup_loop(str(env.base), stop_event)
        assert calls == [str(env.base)]

    def test_restore_wins_against_purge_race(self, env):
        tid = _create_team(name="Race")["org_id"]
        _write_clip_file(env.base, tid, size=64)
        org_routes.delete_org(tid, _req())
        deleted_at = env.store.get_org(tid, include_deleted=True).deleted_at
        cutoff = deleted_at + 8 * DAY

        # Between list_deleted_orgs and try_purge_org, the owner restores the org
        real_try = env.store.try_purge_org

        def _restore_then_purge(oid, cut, **kw):
            env.store.restore_org(oid, 2, grace_days=100)
            return real_try(oid, cut, **kw)

        with patch.object(env.store, "try_purge_org", side_effect=_restore_then_purge):
            assert clip_retention.purge_deleted_orgs(str(env.base), now=cutoff) == []
        assert env.store.get_org(tid) is not None
        assert (env.base / tid).is_dir()

    @pytest.mark.parametrize("bad_id", ["", ".", "..", "../escape", "a/b", ".hidden"])
    def test_path_safety_rejects_bad_org_ids(self, tmp_path, bad_id):
        with pytest.raises(ValueError):
            org_isolation.org_clips_dir(str(tmp_path), bad_id)

    def test_path_safety_rejects_symlink_and_personal_org(self, env, tmp_path):
        target = tmp_path / "outside"
        target.mkdir()
        sentinel = target / "important.txt"
        sentinel.write_bytes(b"safe")

        link_org = "symorg123456"
        os.symlink(str(target), str(env.base / link_org))
        with pytest.raises(ValueError):
            clip_retention._delete_org_files(str(env.base), link_org)
        assert sentinel.is_file()

        # Personal org is never purged even if marked deleted directly
        home = env.store.ensure_personal_org("u1", "owner@example.test")
        _write_clip_file(env.base, home.org_id, size=100)
        assert env.store.delete_org(home.org_id)
        deleted_at = env.store.get_org(home.org_id, include_deleted=True).deleted_at
        assert clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 10 * DAY) == []
        assert (env.base / home.org_id).is_dir()
        assert env.store.get_org(home.org_id, include_deleted=True) is not None

    def test_user_delete_and_ban_do_not_hide_team_orgs(self, env):
        team = _create_team(name="Keep Me")["org_id"]
        env.users.ban_user("u1", "admin", "test")
        assert env.store.get_org(team) is not None
        assert env.users.delete_user("u1")
        assert env.store.get_org(team) is not None


def test_migration_018_and_legacy_import(tmp_path, backend):  # noqa: F811
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("DROP INDEX IF EXISTS ck.idx_ck_orgs_deleted_at")
        cur.execute("ALTER TABLE ck.orgs DROP COLUMN IF EXISTS deleted_at")
        cur.execute("UPDATE ck.alembic_version SET version_num = '017'")
    assert run_migrations()

    from web.api.legacy_state_import import import_legacy_state

    state_file = tmp_path / "corridorkey_server_state.json"
    import json

    state_file.write_text(
        json.dumps({"orgs": {"olddel": {"name": "Old", "owner_id": "u1", "created_at": 1, "deleted_at": 1234.5}}}),
        encoding="utf-8",
    )
    assert import_legacy_state(str(tmp_path), backend, force=True) == ["orgs"]
    assert _rows("SELECT org_id, deleted_at FROM ck.orgs WHERE org_id = 'olddel'") == [("olddel", 1234.5)]
