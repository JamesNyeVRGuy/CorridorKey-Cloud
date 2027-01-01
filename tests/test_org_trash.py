"""Soft-delete, 7-day restore, and safe purge for team organizations."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import BackgroundTasks, HTTPException

from backend.job_queue import GPUJob, GPUJobQueue, JobStatus, JobType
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
        clip_retention.ensure_clips_root_id(str(env.base))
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
        clip_retention.ensure_clips_root_id(str(env.base))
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
        clip_retention.ensure_clips_root_id(str(env.base))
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


class TestReviewFindings:
    def test_f1_retention_skips_deleted_org_files_and_cas(self, env):
        tid = _create_team(name="Trashed")["org_id"]
        clip_file = _write_clip_file(env.base, tid, size=100)
        out_file = env.base / tid / "proj" / "clips" / "c1" / "Output" / "fg.exr"
        out_file.parent.mkdir(parents=True)
        out_file.write_bytes(b"output")
        cas_file = env.base / tid / ".cas" / "blob.exr"
        cas_file.parent.mkdir(parents=True)
        cas_file.write_bytes(b"cas")
        tomb = env.base / tid / ".cas" / ".blob.exr.orphan"
        tomb.write_text("")
        old = time.time() - 7200
        os.utime(tomb, (old, old))

        org_routes.delete_org(tid, _req())
        policy = clip_retention.RetentionPolicy(enabled=True, delete_mode="full")
        with (
            patch.object(clip_retention, "get_retention_policy", return_value=policy),
            patch.object(clip_retention, "_get_clip_age_days", return_value=999),
        ):
            assert clip_retention.cleanup_once(str(env.base)) == {}

        assert os.path.isfile(clip_file)
        assert os.path.isfile(out_file)
        assert cas_file.is_file()

    def test_f2_symlinks_allowed_for_requests_and_root_refused_for_purge_org(self, env, tmp_path):
        real_root = tmp_path / "real_projects"
        real_root.mkdir()
        link_root = tmp_path / "link_projects"
        os.symlink(str(real_root), str(link_root))
        org_isolation.set_base_clips_dir(str(link_root))

        team = _create_team(name="SymRoot")["org_id"]
        # Normal request works through symlinked CK_CLIPS_DIR
        resolved = org_isolation.resolve_clips_dir(_req(org_id=team))
        assert resolved == os.path.join(str(link_root), team)

        # Normal request also works for a symlinked org folder
        real_org = tmp_path / "other_disk"
        real_org.mkdir()
        sym_team = _create_team(name="SymOrg")["org_id"]
        os.symlink(str(real_org), str(real_root / sym_team))
        assert org_isolation.resolve_clips_dir(_req(org_id=sym_team)) == os.path.join(str(link_root), sym_team)

        # Purge resolves symlinked root and succeeds for a real org dir under it
        _write_clip_file(link_root, team, size=32)
        org_routes.delete_org(team, _req())
        deleted_at = env.store.get_org(team, include_deleted=True).deleted_at
        assert clip_retention.purge_deleted_orgs(str(link_root), now=deleted_at + 8 * DAY) == [team]
        assert not (real_root / team).exists()

        # Purge refuses a symlinked org folder
        with pytest.raises(ValueError):
            org_isolation.org_clips_dir_strict(str(link_root), sym_team)

    def test_f3_redis_cancel_queued_claimed_meanwhile_and_active_status_check(self, monkeypatch):
        import fakeredis

        from web.api import redis_client, redis_state

        fake = fakeredis.FakeRedis(decode_responses=True)
        monkeypatch.setattr(redis_client, "get_redis", lambda: fake)
        monkeypatch.setattr(redis_state, "get_redis", lambda: fake)

        q = redis_state.RedisJobState()
        job = GPUJob(JobType.INFERENCE, "clip", org_id="o1")
        q.submit(job)
        stale_copy = GPUJob.from_dict(job.to_dict())
        assert stale_copy.status == JobStatus.QUEUED

        claimed = q.claim_job("node-1")
        assert claimed is not None and claimed.id == job.id

        # Cancelling the stale queued copy must NOT overwrite the running job state
        q.cancel_job(stale_copy)
        assert job.id in fake.smembers("ck:jobs:running")
        assert q.is_cancel_requested(claimed)
        stored = q.find_job_by_id(job.id)
        assert stored is not None and stored.status == JobStatus.RUNNING

        # _org_has_active_jobs counts only queued or running status
        cancelled_in_wrong_list = GPUJob(JobType.INFERENCE, "c", org_id="o2")
        cancelled_in_wrong_list.status = JobStatus.CANCELLED
        fake_queue = SimpleNamespace(queue_snapshot=[], running_jobs=[cancelled_in_wrong_list])
        monkeypatch.setattr("web.api.deps.get_queue", lambda: fake_queue)
        assert not clip_retention._org_has_active_jobs("o2")

    def test_f4_delete_survives_cancel_error_repeats_and_cleanup_enforces(self, env, monkeypatch):
        tid = _create_team(name="Flaky")["org_id"]
        job = GPUJob(JobType.INFERENCE, "c", org_id=tid)
        env.queue.submit(job)
        env.nodes.register(NodeInfo(node_id="n-flaky", name="n-flaky", host="h", org_id=tid))

        with patch.object(env.queue, "cancel_job", side_effect=RuntimeError("redis down")):
            assert org_routes.delete_org(tid, _req()) == {"status": "deleted"}
        assert any(a == "org.deleted" and t == tid for a, t, _ in env.audits)
        assert len(env.queue.queue_snapshot) == 1

        # Repeating DELETE on already-deleted org returns 200 and retries cancellation
        assert org_routes.delete_org(tid, _req()) == {"status": "deleted"}
        assert env.queue.queue_snapshot == []

        # Cleanup run also cancels jobs and unregisters nodes for deleted orgs
        late_job = GPUJob(JobType.INFERENCE, "late", org_id=tid)
        env.queue.submit(late_job)
        env.nodes.register(NodeInfo(node_id="n-late", name="n-late", host="h", org_id=tid))
        clip_retention.enforce_deleted_org_stops()
        assert env.queue.queue_snapshot == []
        assert env.nodes.get_node("n-late") is None

    def test_f5_worker_fails_bad_org_and_never_creates_deleted_dir(self, env, monkeypatch):
        from web.api import worker

        tid = _create_team(name="Gone")["org_id"]
        org_routes.delete_org(tid, _req())

        # resolve_node_clips_dir refuses deleted org and does not create a folder
        with pytest.raises(ValueError):
            org_isolation.resolve_node_clips_dir(tid)
        assert not (env.base / tid).exists()

        # _run_job_inner catches the ValueError and marks the job FAILED instead of stuck RUNNING
        job = GPUJob(JobType.INFERENCE, "shot", org_id=tid)
        env.queue.submit(job)
        claimed = env.queue.claim_job("local")
        worker._run_job_inner(SimpleNamespace(), claimed, env.queue, str(env.base))
        assert claimed.status == JobStatus.FAILED
        assert not (env.base / tid).exists()

        # upload.py uses resolve_org_id rather than raw X-Org-Id
        import inspect

        from web.api.routes import upload

        src = inspect.getsource(upload)
        assert "resolve_org_id(request)" in src
        assert 'request.headers.get("X-Org-Id"' not in src

    def test_f6_retry_shard_group_refuses_deleted_and_checks_group_org(self, env, monkeypatch):
        from web.api.routes import jobs as jobs_routes

        home = env.store.ensure_personal_org("u1", "owner@example.test")
        team = _create_team(name="Shards")["org_id"]
        j1 = GPUJob(JobType.INFERENCE, "shot", org_id=team, shard_group="grp-1", submitted_by="u1")
        env.queue.submit(j1)
        env.queue.claim_job("local")
        env.queue.fail_job(j1, "boom")

        monkeypatch.setattr(jobs_routes, "get_queue", lambda: env.queue)
        monkeypatch.setattr("web.api.auth.AUTH_ENABLED", True)
        # Exhaust group org's budget while leaving another org untouched -> 402
        add_consumed(team, 2 * HOUR)
        with pytest.raises(HTTPException) as exc:
            jobs_routes.retry_shard_group("grp-1", _req(org_id=home.org_id))
        assert exc.value.status_code == 402

        # Once the group's org is deleted -> 404
        org_routes.delete_org(team, _req())
        with pytest.raises(HTTPException) as exc:
            jobs_routes.retry_shard_group("grp-1", _req(org_id=home.org_id))
        assert exc.value.status_code == 404

    def test_f7_no_pipeline_chain_for_deleted_org_and_budget_finds_owner(self, env):
        from web.api import worker

        home = env.store.ensure_personal_org("u1", "owner@example.test")
        team = _create_team(name="Pipe")["org_id"]
        add_consumed(home.org_id, HOUR)

        org_routes.delete_org(team, _req())
        # get_budget on deleted org still finds owner and counts home's use
        budget = credit_guard.get_budget(team)
        assert [o.org_id for o in budget.others] == [home.org_id]
        assert budget.available() == 0

        # _chain_next_pipeline_step skips deleted org immediately
        job = GPUJob(JobType.VIDEO_EXTRACT, "shot", org_id=team, params={"pipeline": True})
        worker._chain_next_pipeline_step(job, env.queue, str(env.base), SimpleNamespace())
        assert env.queue.queue_snapshot == []

    def test_f8_purge_missing_folder_requires_matching_marker(self, env, caplog):
        import logging

        from backend.clip_state import scan_clips_dir

        home = env.store.ensure_personal_org("u1", "owner@example.test")
        t1 = _create_team(name="Empty1")["org_id"]
        t2 = _create_team(name="Empty2")["org_id"]
        add_consumed(t1, 300)
        org_routes.delete_org(t1, _req())
        org_routes.delete_org(t2, _req())
        deleted_at = env.store.get_org(t1, include_deleted=True).deleted_at

        # No DB id yet -> skips and logs once
        with caplog.at_level(logging.WARNING, logger="web.api.clip_retention"):
            assert clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 8 * DAY) == []
        assert len([r for r in caplog.records if "Skipping purge of deleted org(s)" in r.message]) == 1

        # Initialize marker and DB id together; second call does not overwrite existing DB id
        first_id = clip_retention.ensure_clips_root_id(str(env.base))
        assert first_id
        marker = env.base / clip_retention.CLIPS_ROOT_MARKER_FILE
        assert marker.read_text(encoding="utf-8").strip() == first_id
        assert clip_retention.ensure_clips_root_id(str(env.base)) == first_id

        # Marker is ignored by clip scanning (hidden file)
        assert scan_clips_dir(str(env.base), allow_standalone_videos=False) == []

        # Simulate unmounted empty root where a page view creates a live org folder
        unmounted = env.base.parent / f"unmounted-{t1}"
        unmounted.mkdir(exist_ok=True)
        org_isolation.set_base_clips_dir(str(unmounted))
        org_isolation.resolve_clips_dir(_req())
        assert (unmounted / home.org_id).is_dir()
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="web.api.clip_retention"):
            assert clip_retention.purge_deleted_orgs(str(unmounted), now=deleted_at + 8 * DAY) == []
        warnings = [r.message for r in caplog.records if "Skipping purge of deleted org(s)" in r.message]
        assert len(warnings) == 1
        assert clip_retention.CLIPS_ROOT_MARKER_FILE in warnings[0]
        assert clip_retention.CLIPS_ROOT_ID_SETTING in warnings[0]
        # Missing marker is never auto-repaired when DB already has an id
        clip_retention.ensure_clips_root_id(str(unmounted))
        assert not (unmounted / clip_retention.CLIPS_ROOT_MARKER_FILE).exists()

        # Wrong marker value -> skipped with one warning
        (unmounted / clip_retention.CLIPS_ROOT_MARKER_FILE).write_text("wrong-id\n", encoding="utf-8")
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="web.api.clip_retention"):
            assert clip_retention.purge_deleted_orgs(str(unmounted), now=deleted_at + 8 * DAY) == []
        assert len([r for r in caplog.records if "does not match" in r.message]) == 1

        # Real root with matching marker -> purges cleanly and settles credits
        org_isolation.set_base_clips_dir(str(env.base))
        assert set(clip_retention.purge_deleted_orgs(str(env.base), now=deleted_at + 8 * DAY)) == {t1, t2}
        assert get_org_credits(home.org_id).consumed_seconds == 300

    def test_f8_marker_concurrent_startup_db_wins(self, env):
        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(lambda _: clip_retention.ensure_clips_root_id(str(env.base)), range(4)))
        assert len(set(ids)) == 1
        saved = database.get_storage().get_setting(clip_retention.CLIPS_ROOT_ID_SETTING)
        marker = (env.base / clip_retention.CLIPS_ROOT_MARKER_FILE).read_text(encoding="utf-8").strip()
        assert saved == ids[0] == marker

    def test_f9_deleted_org_tokens_takeover_revoke_and_restore(self, env):
        from web.api.routes import nodes as nodes_routes

        team_a = _create_team(name="A")["org_id"]
        team_b = _create_team(name="B")["org_id"]
        tok_taken = env.tokens.generate(team_a, "rig-taken", "u1")
        tok_free = env.tokens.generate(team_a, "rig-free", "u1")
        env.tokens.mark_used_by_node(tok_taken.token, "node-shared")
        env.tokens.mark_used_by_node(tok_free.token, "node-free")

        tok_b = env.tokens.generate(team_b, "rig-b", "u1")
        org_routes.delete_org(team_a, _req())

        # Deleted org's token does not block registering node-shared for team_b
        req = SimpleNamespace(
            state=SimpleNamespace(node_token=tok_b.token, node_org_id=team_b, node_token_owner_id="u1")
        )
        nodes_routes._reject_node_takeover(req, "node-shared")
        env.tokens.mark_used_by_node(tok_b.token, "node-shared")

        # Restore revokes tok_taken (node id taken by live team_b) and keeps tok_free active
        org_routes.restore_org(team_a, _req())
        assert env.tokens.validate(tok_taken.token) is None
        assert env.tokens.validate(tok_free.token) is not None

        # Owner can revoke a deleted org's token; stranger gets 404
        org_routes.delete_org(team_a, _req())
        with pytest.raises(HTTPException) as exc:
            nodes_mgmt.revoke_node_token(tok_free.token[:8], _req("u2", "contributor"))
        assert exc.value.status_code == 404
        assert nodes_mgmt.revoke_node_token(tok_free.token[:8], _req("u1", "contributor")) == {"status": "revoked"}

    def test_f10_deleted_org_with_override_counts_in_shared_quota(self, env, monkeypatch):
        from web.api.database import get_storage

        gb = storage_quota._GB
        monkeypatch.setattr(storage_quota, "DEFAULT_TEAM_QUOTA", 200 * gb)
        used: dict[str, int] = {}
        monkeypatch.setattr(storage_quota, "get_org_disk_usage", lambda oid: used.get(oid, 0))

        first = _create_team(name="Override")["org_id"]
        get_storage().set_setting("storage_quotas", {first: 500})
        used[first] = 150 * gb
        org_routes.delete_org(first, _req())

        second = _create_team(name="New")["org_id"]
        info = storage_quota.get_org_storage_info(second)
        assert info["deleted_gb"] == 150.0
        assert info["shared_used_gb"] == 150.0
        assert info["remaining_gb"] == 50.0

    def test_f11_webhook_skips_deleted_and_ws_refreshes_members(self, env, monkeypatch):
        from web.api import webhooks, ws

        tid = _create_team(name="Live")["org_id"]
        monkeypatch.setattr(webhooks, "_validate_webhook_url", lambda _url: None)
        webhooks.create_webhook(tid, "https://example.invalid/hook", ["job_completed"], "json", "u1")
        delivered: list[str] = []
        monkeypatch.setattr(webhooks, "_deliver", lambda hook, event, data: delivered.append(event) or True)

        conn = SimpleNamespace(user_id="u1", org_ids=[tid])
        ws.manager._connections.append(conn)
        try:
            org_routes.delete_org(tid, _req())
            webhooks.fire_event("job_completed", tid, {"job_id": "j1"})
            assert delivered == []
            assert tid not in conn.org_ids

            org_routes.restore_org(tid, _req())
            assert tid in conn.org_ids
        finally:
            ws.manager._connections.remove(conn)

    def test_f12_admin_credits_metrics_and_activity_mark_deleted(self, env, monkeypatch):
        from web.api import metrics
        from web.api.routes import admin

        home = env.store.ensure_personal_org("u1", "owner@example.test")
        tid = _create_team(name="Old Team")["org_id"]
        add_consumed(home.org_id, HOUR)
        add_consumed(tid, 2 * HOUR)
        org_routes.delete_org(tid, _req())

        monkeypatch.setattr(admin, "get_user_store", lambda: env.users)
        monkeypatch.setattr(admin, "get_org_store", lambda: env.store)

        credits_resp = admin.list_all_credits()["credits"]
        deleted_row = next(c for c in credits_resp if c["org_id"] == tid)
        assert deleted_row["org_name"] == "Old Team"
        assert deleted_row["deleted"] is True

        activity = admin.get_user_activity("u1")
        assert activity["totals"]["consumed_hours"] == 3.0
        act_row = next(c for c in activity["credits"] if c["org_id"] == tid)
        assert act_row["org_name"] == "Old Team"
        assert act_row["deleted"] is True

        monkeypatch.setattr(metrics, "METRICS_ENABLED", True)
        monkeypatch.setattr(metrics, "_METRICS_TOKEN", "")
        prom = metrics.prometheus_metrics(_req("admin", "platform_admin")).body.decode()
        assert f'org="Old Team",org_id="{tid}",deleted="true"' in prom

    def test_f13_migration_018_warns_to_stop_old_replicas(self):
        import pathlib

        text = pathlib.Path("web/api/migrations/versions/018_org_soft_delete.py").read_text(encoding="utf-8")
        assert "Stop all old API replicas before upgrading" in text

    def test_f15_list_orgs_returns_grace_days(self, env, monkeypatch):
        monkeypatch.setenv("CK_ORG_DELETE_GRACE_DAYS", "3")
        assert org_routes.list_my_orgs(_req())["org_delete_grace_days"] == 3
        monkeypatch.setenv("CK_ORG_DELETE_GRACE_DAYS", "0")
        assert org_routes.list_my_orgs(_req())["org_delete_grace_days"] == 1
        monkeypatch.setattr(org_routes, "AUTH_ENABLED", False)
        assert org_routes.list_my_orgs(_req())["org_delete_grace_days"] == 1

    def test_r2_enforce_stops_rechecks_deleted_at_before_cancel_and_unregister(self, env):
        tid = _create_team(name="RestoredMidLoop")["org_id"]
        org_routes.delete_org(tid, _req())
        real_list = env.store.list_deleted_orgs

        def _restore_and_submit(*a, **kw):
            res = real_list(*a, **kw)
            org_routes.restore_org(tid, _req())
            job = GPUJob(JobType.INFERENCE, "c1", org_id=tid)
            env.queue.submit(job)
            env.nodes.register(NodeInfo(node_id="n-restored", name="n-restored", host="h", org_id=tid))
            return res

        with patch.object(env.store, "list_deleted_orgs", _restore_and_submit):
            clip_retention.enforce_deleted_org_stops()

        assert env.store.get_org(tid) is not None
        assert len(env.queue.queue_snapshot) == 1
        assert env.nodes.get_node("n-restored") is not None

    def test_r2_cleanup_once_rechecks_deleted_per_org(self, env):
        import datetime
        import json

        tid = _create_team(name="DeletedMidRun")["org_id"]
        proj = env.base / tid / "proj"
        clip = proj / "clips" / "c1"
        for sub in ("Output", "Source", "Frames"):
            (clip / sub).mkdir(parents=True, exist_ok=True)
            (clip / sub / "a.png").write_bytes(b"x" * 10)
        (proj / "project.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "created": (datetime.datetime.now() - datetime.timedelta(days=45)).isoformat(),
                    "clips": ["c1"],
                }
            )
        )
        cas_file = env.base / tid / ".cas" / "blob.exr"
        cas_file.parent.mkdir(parents=True)
        cas_file.write_bytes(b"cas")
        tomb = env.base / tid / ".cas" / ".blob.exr.orphan"
        tomb.write_text("")
        old = time.time() - 7200
        os.utime(tomb, (old, old))

        # Org is deleted AFTER cleanup_once begins scanning base_clips_dir
        real_listdir = os.listdir

        def _delete_before_scan(path):
            items = real_listdir(path)
            if str(path) == str(env.base):
                env.store.delete_org(tid)
            return items

        policy = clip_retention.RetentionPolicy(enabled=True, delete_mode="full")
        with (
            patch.object(clip_retention, "get_retention_policy", return_value=policy),
            patch("web.api.clip_retention.os.listdir", side_effect=_delete_before_scan),
        ):
            clip_retention.cleanup_once(str(env.base))

        assert (clip / "Output").is_dir()
        assert cas_file.is_file()

    def test_r2_node_and_worker_handle_deleted_org_lookup(self, env, monkeypatch):
        import asyncio
        import inspect

        from web.api import worker
        from web.api.routes import nodes as nodes_routes

        monkeypatch.setattr(nodes_routes, "get_queue", lambda: env.queue)
        monkeypatch.setattr(nodes_routes, "get_node_state", lambda: env.nodes)
        monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _d: []))
        monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *a: None)
        monkeypatch.setattr(nodes_routes.manager, "send_job_status", lambda *a, **k: None)
        monkeypatch.setattr("web.api.node_reputation.record_job_completed", lambda *a, **k: None)
        monkeypatch.setattr("web.api.node_reputation.record_job_failed", lambda *a, **k: None)

        tid = _create_team(name="Vanished")["org_id"]
        # 4b: report_job_result returns ok instead of 500
        j1 = GPUJob(JobType.INFERENCE, "c1", org_id=tid)
        env.queue.submit(j1)
        env.queue.claim_job("n9")
        env.store.delete_org(tid)
        res = nodes_routes.report_job_result(
            "n9", nodes_routes.JobResultRequest(job_id=j1.id, status="completed"), _req(), BackgroundTasks()
        )
        assert res == {"status": "ok"}

        # 4d: _clip_for_job raises the caller's 404 instead of ValueError/500
        with pytest.raises(HTTPException) as exc:
            nodes_routes._clip_for_job(j1, HTTPException(status_code=404, detail="missing"))
        assert exc.value.status_code == 404

        # 4c: get_next_job cancels the claimed job and returns no job
        env.nodes.register(NodeInfo(node_id="n10", name="n10", host="h", visibility="shared"))
        j2 = GPUJob(JobType.INFERENCE, "c2", org_id=tid)
        env.queue.submit(j2)
        nxt = asyncio.run(nodes_routes.get_next_job("n10", _req()))
        assert nxt == {"job": None}
        assert env.queue.running_jobs == []

        # 4a: _on_sp_completed catches ValueError from resolve_node_clips_dir
        src = inspect.getsource(worker.worker_loop)
        sp_block = src[src.index("def _on_sp_completed") : src.index("def _on_sp_failed")]
        assert "resolve_node_clips_dir(oid)" in sp_block
        assert "except ValueError:" in sp_block

    def test_r2_restore_keeps_duplicate_tokens_within_same_org(self, env):
        tid = _create_team(name="DupTok")["org_id"]
        a = env.tokens.generate(tid, "a", "u1")
        b = env.tokens.generate(tid, "b", "u1")
        env.tokens.mark_used_by_node(a.token, "n1")
        env.tokens.mark_used_by_node(b.token, "n1")
        org_routes.delete_org(tid, _req())
        org_routes.restore_org(tid, _req())
        assert env.tokens.validate(a.token) is not None
        assert env.tokens.validate(b.token) is not None
