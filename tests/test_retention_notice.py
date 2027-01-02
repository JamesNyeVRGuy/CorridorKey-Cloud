"""Tests for retention notice computation, API responses, and cleanup agreement."""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np
import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient

from backend import project as project_mod
from backend.clip_state import ClipEntry, ClipState
from backend.errors import JobCancelledError
from backend.job_queue import GPUJob, GPUJobQueue, JobType
from backend.project import (
    RETENTION_STAMP_FILE,
    add_clips_to_project,
    read_retention_stamp,
    stamp_retention,
    write_project_json,
)
from web.api import auth as auth_mod
from web.api import clip_retention, worker
from web.api import org_isolation as iso_mod
from web.api import tier_guard as tg_mod
from web.api.clip_retention import (
    RetentionPolicy,
    cleanup_once,
    get_clip_retention,
    load_retention_context,
    retention_policy_for_tier,
)
from web.api.nodes import NodeRegistry
from web.api.orgs import Org, OrgStore
from web.api.redis_state import RedisJobState
from web.api.routes import admin as admin_routes
from web.api.routes import clips as clips_routes
from web.api.routes import nodes as nodes_routes
from web.api.routes import projects as projects_routes
from web.api.routes import upload as upload_routes
from web.api.state import InMemoryJobState
from web.api.users import UserRecord, UserStore


def _write_png(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((8, 8, 3), 100, dtype=np.uint8)
    ok, buf = cv2.imencode(".png", arr)
    assert ok
    path.write_bytes(buf.tobytes())


def _make_v2_clip(
    org_dir: Path,
    project_name: str,
    clip_name: str,
    *,
    created: str | None = None,
    with_output: bool = True,
    folder_name: str | None = None,
    mtime: float | None = None,
) -> tuple[Path, Path, ClipEntry]:
    project_dir = org_dir / project_name
    if folder_name:
        clip_dir = project_dir / "folders" / folder_name / clip_name
    else:
        clip_dir = project_dir / "clips" / clip_name
    _write_png(clip_dir / "Frames" / "frame_000000.png")
    if with_output:
        _write_png(clip_dir / "Output" / "Comp" / "frame_000000.png")
    (project_dir / "clips").mkdir(parents=True, exist_ok=True)
    if created is not None:
        write_project_json(
            str(project_dir),
            {"version": 2, "display_name": project_name, "created": created, "clips": [clip_name]},
        )
    if mtime is not None:
        os.utime(clip_dir, (mtime, mtime))
    entry = ClipEntry(
        name=clip_name,
        root_path=str(clip_dir),
        state=ClipState.COMPLETE if with_output else ClipState.READY,
        folder_name=folder_name,
        project_name=project_name,
    )
    entry.find_assets()
    return project_dir, clip_dir, entry


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Set up auth-enabled TestClient with in-memory org and user stores."""
    from tests._memory_storage import MemoryStorage

    storage = MemoryStorage()
    monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
    monkeypatch.setattr("web.api.database.get_pg_conn", _null_pg_conn)

    user_store = UserStore()
    org_store = OrgStore()
    base = tmp_path / "projects"
    base.mkdir()

    monkeypatch.setattr(auth_mod, "AUTH_ENABLED", True)
    monkeypatch.setattr(iso_mod, "AUTH_ENABLED", True)
    monkeypatch.setattr(tg_mod, "AUTH_ENABLED", True)
    iso_mod.set_base_clips_dir(str(base))
    clips_routes.set_clips_dir(str(base))

    monkeypatch.setattr("web.api.orgs.get_org_store", lambda: org_store)
    monkeypatch.setattr("web.api.users.get_user_store", lambda: user_store)
    monkeypatch.setattr("web.api.org_isolation.get_org_store", lambda: org_store)
    monkeypatch.setattr("web.api.routes.admin.get_org_store", lambda: org_store)
    monkeypatch.setattr("web.api.routes.admin.get_user_store", lambda: user_store)

    return base, user_store, org_store


@contextmanager
def _null_pg_conn():
    yield None


def _make_app(current_user_box: list[auth_mod.UserContext]) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request, call_next):
        if current_user_box:
            request.state.user = current_user_box[0]
        return await call_next(request)

    app.include_router(clips_routes.router)
    app.include_router(projects_routes.router)
    app.include_router(upload_routes.router)
    app.include_router(admin_routes.router)
    return app


def _add_user(user_store: UserStore, user_id: str, tier: str) -> auth_mod.UserContext:
    rec = UserRecord(user_id=user_id, email=f"{user_id}@example.com", tier=tier)
    users = user_store._storage.get_setting("users", {})
    users[user_id] = rec.to_dict()
    user_store._storage.set_setting("users", users)
    return auth_mod.UserContext(user_id=user_id, email=rec.email, tier=tier)


def _add_org(org_store: OrgStore, org_name: str, owner_id: str, members: list[str] = ()) -> Org:
    org = org_store.create_org(name=org_name, owner_id=owner_id, personal=False)
    for m in members:
        org_store.add_member(org.org_id, m, role="member")
    return org


def _local_iso(dt: datetime) -> str:
    return dt.replace(tzinfo=None).isoformat()


@pytest.mark.parametrize("delete_mode,expected_deletes", [("outputs_only", "outputs"), ("full", "clip")])
def test_notice_and_cleanup_agree_around_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delete_mode: str,
    expected_deletes: str,
):
    base = tmp_path / "projects"
    org_dir = base / "org_a"
    created_dt = datetime.now().replace(microsecond=0) - timedelta(days=5)
    created_iso = _local_iso(created_dt)
    _, clip_dir, _ = _make_v2_clip(org_dir, "proj_1", "shot_a", created=created_iso, with_output=True)

    policy = RetentionPolicy(enabled=True, retention_days={"member": 5}, delete_mode=delete_mode)
    decision = get_clip_retention(str(clip_dir), "member", policy)
    assert decision is not None
    assert decision["deletes"] == expected_deletes
    delete_at = decision["delete_at"]

    monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: policy)
    monkeypatch.setattr(clip_retention, "_get_org_tier", lambda _oid: "member")
    monkeypatch.setattr("web.api.storage_quota.invalidate_usage_cache", lambda _oid: None)
    monkeypatch.setattr("web.api.ws.manager.send_clip_deleted", lambda *a, **k: None)

    # One second before delete_at -> clip and outputs survive
    monkeypatch.setattr(clip_retention.time, "time", lambda: delete_at - 1.0)
    assert cleanup_once(str(base)) == {}
    assert clip_dir.exists()
    assert (clip_dir / "Output").exists()

    # One second after delete_at -> deleted according to mode
    monkeypatch.setattr(clip_retention.time, "time", lambda: delete_at + 1.0)
    deleted = cleanup_once(str(base))
    assert deleted == {"org_a": ["shot_a"]}
    if delete_mode == "full":
        assert not clip_dir.exists()
    else:
        assert clip_dir.exists()
        assert not (clip_dir / "Output").exists()


def test_outputs_only_without_outputs_and_past_due_return_delete_at(tmp_path: Path):
    org_dir = tmp_path / "org_a"
    old_dt = datetime.now().replace(microsecond=0) - timedelta(days=40)
    _, clip_dir, _ = _make_v2_clip(org_dir, "proj_old", "shot_no_out", created=_local_iso(old_dt), with_output=False)

    policy = RetentionPolicy(enabled=True, retention_days={"member": 30}, delete_mode="outputs_only")
    decision = get_clip_retention(str(clip_dir), "member", policy)
    assert decision is not None
    assert decision["deletes"] == "outputs"
    assert decision["delete_at"] < time.time()
    assert decision["delete_at"] == pytest.approx(old_dt.timestamp() + 30 * 86400)


def test_tiers_disabled_negative_zero_and_unknown_tier(tmp_path: Path):
    org_dir = tmp_path / "org_a"
    now_dt = datetime.now().replace(microsecond=0)
    _, clip_dir, _ = _make_v2_clip(org_dir, "proj_1", "shot_1", created=_local_iso(now_dt), with_output=False)

    policy = RetentionPolicy(
        enabled=True,
        retention_days={"pending": 7, "member": 30, "contributor": 90, "org_admin": 90, "platform_admin": -1},
        delete_mode="outputs_only",
    )
    for tier, expected_days in [
        ("pending", 7),
        ("member", 30),
        ("contributor", 90),
        ("org_admin", 90),
        ("unknown_tier", 30),
    ]:
        assert retention_policy_for_tier(tier, policy) == {"deletes": "outputs", "days": expected_days}
        res = get_clip_retention(str(clip_dir), tier, policy)
        assert res is not None
        assert res["deletes"] == "outputs"
        assert res["delete_at"] == pytest.approx(now_dt.timestamp() + expected_days * 86400)

    # -1 means never
    assert retention_policy_for_tier("platform_admin", policy) is None
    assert get_clip_retention(str(clip_dir), "platform_admin", policy) is None

    # disabled means never
    disabled = RetentionPolicy(enabled=False, retention_days={"member": 1}, delete_mode="full")
    assert retention_policy_for_tier("member", disabled) is None
    assert get_clip_retention(str(clip_dir), "member", disabled) is None

    # 0 days means expires immediately at creation timestamp
    zero_policy = RetentionPolicy(enabled=True, retention_days={"member": 0}, delete_mode="full")
    assert retention_policy_for_tier("member", zero_policy) == {"deletes": "clip", "days": 0}
    zero_res = get_clip_retention(str(clip_dir), "member", zero_policy)
    assert zero_res == {"deletes": "clip", "delete_at": pytest.approx(now_dt.timestamp())}


def test_created_naive_local_time_and_mtime_fallback(tmp_path: Path):
    org_dir = tmp_path / "org_a"
    naive_dt = datetime(2026, 3, 15, 10, 30, 0)
    _, clip_naive, _ = _make_v2_clip(org_dir, "proj_naive", "shot_naive", created=naive_dt.isoformat())
    policy = RetentionPolicy(enabled=True, retention_days={"member": 10}, delete_mode="outputs_only")
    res_naive = get_clip_retention(str(clip_naive), "member", policy)
    assert res_naive is not None
    assert res_naive["delete_at"] == pytest.approx(naive_dt.timestamp() + 10 * 86400)

    # Missing project.json -> mtime fallback
    fallback_mtime = 1_700_000_000.0
    _, clip_no_json, _ = _make_v2_clip(org_dir, "proj_no_json", "shot_no_json", created=None, mtime=fallback_mtime)
    res_no_json = get_clip_retention(str(clip_no_json), "member", policy)
    assert res_no_json == {"deletes": "outputs", "delete_at": pytest.approx(fallback_mtime + 10 * 86400)}

    # Invalid created string -> mtime fallback
    _, clip_bad, _ = _make_v2_clip(org_dir, "proj_bad", "shot_bad", created="not-a-date", mtime=fallback_mtime)
    assert get_clip_retention(str(clip_bad), "member", policy) == {
        "deletes": "outputs",
        "delete_at": pytest.approx(fallback_mtime + 10 * 86400),
    }

    # Aware created string raises TypeError against naive datetime.now() -> mtime fallback
    _, clip_aware, _ = _make_v2_clip(
        org_dir, "proj_aware", "shot_aware", created="2026-03-15T10:30:00+00:00", mtime=fallback_mtime
    )
    assert get_clip_retention(str(clip_aware), "member", policy) == {
        "deletes": "outputs",
        "delete_at": pytest.approx(fallback_mtime + 10 * 86400),
    }


def test_api_policy_changes_team_owner_tier_and_single_load_per_request(isolated_env, monkeypatch: pytest.MonkeyPatch):
    base, user_store, org_store = isolated_env
    owner = _add_user(user_store, "owner_1", "contributor")
    member = _add_user(user_store, "member_1", "member")
    admin = _add_user(user_store, "admin_1", "platform_admin")
    team_org = _add_org(org_store, "team_org", owner.user_id, members=[member.user_id])
    _add_org(org_store, "member_personal", member.user_id)

    created_dt = datetime.now().replace(microsecond=0) - timedelta(days=2)
    org_dir = base / team_org.org_id
    _, _, entry1 = _make_v2_clip(org_dir, "proj_1", "shot_1", created=_local_iso(created_dt))
    _, _, entry2 = _make_v2_clip(org_dir, "proj_1", "shot_2", created=_local_iso(created_dt))

    policy_box = [
        RetentionPolicy(
            enabled=True,
            retention_days={"member": 30, "contributor": 90, "platform_admin": -1},
            delete_mode="outputs_only",
        )
    ]
    policy_calls = 0
    tier_calls = 0
    real_get_tier = clip_retention._get_org_tier

    def _counting_policy():
        nonlocal policy_calls
        policy_calls += 1
        return policy_box[0]

    def _counting_tier(org_id: str) -> str:
        nonlocal tier_calls
        tier_calls += 1
        return real_get_tier(org_id)

    monkeypatch.setattr(clip_retention, "get_retention_policy", _counting_policy)
    monkeypatch.setattr(clip_retention, "_get_org_tier", _counting_tier)
    monkeypatch.setattr(
        clip_retention,
        "set_retention_policy",
        lambda p: policy_box.__setitem__(0, p),
    )

    class _FakeService:
        def scan_clips(self, _clips_dir: str):
            return [entry1, entry2]

    current_user_box = [member]
    client = TestClient(_make_app(current_user_box))
    headers = {"X-Org-Id": team_org.org_id}

    with patch("web.api.routes.clips.get_service", return_value=_FakeService()):
        res = client.get("/api/clips", headers=headers)
        assert res.status_code == 200
        body = res.json()
        # Member inside contributor's team gets contributor's 90 days
        assert body["retention_policy"] == {"deletes": "outputs", "days": 90}
        assert len(body["clips"]) == 2
        for c in body["clips"]:
            assert c["retention"]["deletes"] == "outputs"
            assert c["retention"]["delete_at"] == pytest.approx(created_dt.timestamp() + 90 * 86400)
        assert policy_calls == 1
        assert tier_calls == 1

        detail = client.get("/api/clips/shot_1", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["retention"]["deletes"] == "outputs"
        assert detail.json()["retention"]["delete_at"] == pytest.approx(created_dt.timestamp() + 90 * 86400)

        projects_res = client.get("/api/projects", headers=headers)
        assert projects_res.status_code == 200
        proj_clips = projects_res.json()[0]["clips"]
        assert len(proj_clips) == 2
        assert proj_clips[0]["retention"]["delete_at"] == pytest.approx(created_dt.timestamp() + 90 * 86400)

        # Admin changes policy via PUT /api/admin/retention -> reflected immediately
        current_user_box[0] = admin
        put_res = client.put(
            "/api/admin/retention",
            json={"enabled": True, "retention_days": {"member": 5, "contributor": 12}, "delete_mode": "full"},
        )
        assert put_res.status_code == 200

        current_user_box[0] = member
        res2 = client.get("/api/clips", headers=headers)
        assert res2.status_code == 200
        assert res2.json()["retention_policy"] == {"deletes": "clip", "days": 12}
        assert res2.json()["clips"][0]["retention"]["deletes"] == "clip"
        assert res2.json()["clips"][0]["retention"]["delete_at"] == pytest.approx(created_dt.timestamp() + 12 * 86400)

        # Empty list still returns retention_policy
        with patch(
            "web.api.routes.clips.get_service",
            return_value=type("_Empty", (), {"scan_clips": lambda self, _d: []})(),
        ):
            empty_res = client.get("/api/clips", headers=headers)
            assert empty_res.status_code == 200
            assert empty_res.json()["clips"] == []
            assert empty_res.json()["retention_policy"] == {"deletes": "clip", "days": 12}


def test_projects_reuses_project_json_and_handles_foldered_clips(isolated_env, monkeypatch: pytest.MonkeyPatch):
    base, user_store, org_store = isolated_env
    member = _add_user(user_store, "member_1", "member")
    org = _add_org(org_store, "org_proj", member.user_id)
    org_dir = base / org.org_id

    created_dt = datetime(2026, 5, 1, 12, 0, 0)
    folder_mtime = 1_750_000_000.0
    _make_v2_clip(org_dir, "proj_1", "loose_shot", created=created_dt.isoformat())
    _make_v2_clip(
        org_dir,
        "proj_1",
        "foldered_shot",
        created=created_dt.isoformat(),
        folder_name="reels",
        mtime=folder_mtime,
    )

    policy = RetentionPolicy(enabled=True, retention_days={"member": 10}, delete_mode="outputs_only")
    monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: policy)

    read_calls = 0
    real_read = projects_routes.read_project_json

    def _counting_read(path: str):
        nonlocal read_calls
        read_calls += 1
        return real_read(path)

    monkeypatch.setattr(projects_routes, "read_project_json", _counting_read)
    monkeypatch.setattr(clip_retention, "read_project_json", _counting_read)

    client = TestClient(_make_app([member]))
    res = client.get("/api/projects", headers={"X-Org-Id": org.org_id})
    assert res.status_code == 200
    assert read_calls == 1

    proj = res.json()[0]
    assert proj["clips"][0]["retention"]["delete_at"] == pytest.approx(created_dt.timestamp() + 10 * 86400)
    # Foldered clip has parent != "clips", so cleanup uses mtime fallback; API must match.
    assert proj["folders"][0]["clips"][0]["retention"]["delete_at"] == pytest.approx(folder_mtime + 10 * 86400)


def test_policy_load_failure_logs_and_returns_null(isolated_env, monkeypatch: pytest.MonkeyPatch, caplog):
    base, user_store, org_store = isolated_env
    member = _add_user(user_store, "member_1", "member")
    org = _add_org(org_store, "org_fail", member.user_id)
    org_dir = base / org.org_id
    _, _, entry = _make_v2_clip(org_dir, "proj_1", "shot_1", created=_local_iso(datetime.now()))

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(clip_retention, "get_retention_policy", _boom)

    with caplog.at_level(logging.WARNING, logger="web.api.clip_retention"):
        ctx = load_retention_context(org.org_id)
        assert ctx.policy_for_org() is None
        assert ctx.for_clip(entry.root_path) is None

    assert any("Failed to load retention policy" in rec.message for rec in caplog.records)

    class _FakeService:
        def scan_clips(self, _clips_dir: str):
            return [entry]

    client = TestClient(_make_app([member]))
    with patch("web.api.routes.clips.get_service", return_value=_FakeService()):
        res = client.get("/api/clips", headers={"X-Org-Id": org.org_id})
        assert res.status_code == 200
        assert res.json()["retention_policy"] is None
        assert res.json()["clips"][0]["retention"] is None


def test_admin_retention_validation(isolated_env, monkeypatch: pytest.MonkeyPatch):
    _, user_store, _ = isolated_env
    admin = _add_user(user_store, "admin_1", "platform_admin")
    saved: list[RetentionPolicy] = []
    monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: RetentionPolicy())
    monkeypatch.setattr(clip_retention, "set_retention_policy", lambda p: saved.append(p))

    client = TestClient(_make_app([admin]))

    # Valid: -1, 0, positive ints
    ok = client.put(
        "/api/admin/retention",
        json={"retention_days": {"platform_admin": -1, "pending": 0, "member": 30}, "delete_mode": "outputs_only"},
    )
    assert ok.status_code == 200
    assert saved[-1].retention_days == {"platform_admin": -1, "pending": 0, "member": 30}

    # Invalid: < -1
    assert client.put("/api/admin/retention", json={"retention_days": {"member": -2}}).status_code == 400
    # Invalid: unknown delete_mode
    assert client.put("/api/admin/retention", json={"delete_mode": "shred"}).status_code == 400
    # Invalid: float, bool, string
    for bad_val in [1.5, 3.0, True, "10"]:
        resp = client.put("/api/admin/retention", content=json.dumps({"retention_days": {"member": bad_val}}))
        assert resp.status_code == 422, f"Expected 422 for {bad_val!r}, got {resp.status_code}"


def test_upload_images_includes_retention_notice(isolated_env, monkeypatch: pytest.MonkeyPatch):
    base, user_store, org_store = isolated_env
    member = _add_user(user_store, "member_1", "member")
    org = _add_org(org_store, "org_up", member.user_id)

    policy = RetentionPolicy(enabled=True, retention_days={"member": 7}, delete_mode="outputs_only")
    monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: policy)
    monkeypatch.setattr("web.api.routes.upload.check_storage_quota", lambda _r: None)
    monkeypatch.setattr("web.api.routes.upload.finish_upload", lambda _r: None)

    arr = np.full((8, 8, 3), 128, dtype=np.uint8)
    ok, buf = cv2.imencode(".png", arr)
    assert ok

    client = TestClient(_make_app([member]))
    res = client.post(
        "/api/upload/images",
        headers={"X-Org-Id": org.org_id},
        files=[("files", ("frame_0001.png", buf.tobytes(), "image/png"))],
    )
    assert res.status_code == 200
    clip = res.json()["clips"][0]
    assert clip["retention"]["deletes"] == "outputs"
    assert clip["retention"]["delete_at"] > time.time()
    assert (base / org.org_id).is_dir()


# --- The count restarts when a clip is added or keyed ---

DAY = 86400
_POLICY_30 = RetentionPolicy(enabled=True, retention_days={"member": 30}, delete_mode="outputs_only")


def _delete_at(clip_dir: Path, policy: RetentionPolicy = _POLICY_30) -> float:
    decision = get_clip_retention(str(clip_dir), "member", policy)
    assert decision is not None
    return decision["delete_at"]


def _old_project_clip(org_dir: Path, clip_name: str = "shot", days: int = 29, **kwargs):
    created = datetime.now().replace(microsecond=0) - timedelta(days=days)
    project_dir, clip_dir, entry = _make_v2_clip(org_dir, "proj_old", clip_name, created=_local_iso(created), **kwargs)
    return project_dir, clip_dir, entry, created.timestamp()


def _run_cleanup(monkeypatch, base: Path, policy: RetentionPolicy, now: float | None = None, **kwargs) -> dict:
    monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: policy)
    monkeypatch.setattr(clip_retention, "_get_org_tier", lambda _oid: "member")
    monkeypatch.setattr("web.api.storage_quota.invalidate_usage_cache", lambda _oid: None)
    monkeypatch.setattr("web.api.ws.manager.send_clip_deleted", lambda *a, **k: None)
    with monkeypatch.context() as patched:
        if now is not None:
            patched.setattr(clip_retention.time, "time", lambda: now)
        return cleanup_once(str(base), **kwargs)


def test_upload_into_old_project_gets_full_window(isolated_env, monkeypatch: pytest.MonkeyPatch):
    base, user_store, org_store = isolated_env
    member = _add_user(user_store, "member_1", "member")
    org = _add_org(org_store, "org_old", member.user_id)
    project_dir, _, _, _ = _old_project_clip(base / org.org_id, "old_shot")
    monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: _POLICY_30)
    monkeypatch.setattr("web.api.routes.upload.check_storage_quota", lambda _r: None)
    monkeypatch.setattr("web.api.routes.upload.finish_upload", lambda _r: None)
    ok, buf = cv2.imencode(".png", np.full((8, 8, 3), 128, dtype=np.uint8))
    assert ok

    before = time.time()
    res = TestClient(_make_app([member])).post(
        f"/api/upload/images?project={project_dir.name}&name=new_shot",
        headers={"X-Org-Id": org.org_id},
        files=[("files", ("frame_0001.png", buf.tobytes(), "image/png"))],
    )
    assert res.status_code == 200
    new_clip = next(c for c in res.json()["clips"] if c["name"] == "new_shot")
    delete_at = new_clip["retention"]["delete_at"]
    assert before + 30 * DAY - 1 <= delete_at <= time.time() + 30 * DAY

    clip_dir = project_dir / "clips" / "new_shot"
    _write_png(clip_dir / "Output" / "Comp" / "frame_000000.png")
    assert _delete_at(clip_dir) == delete_at
    # The old clip goes on the project date; the new one waits for its own.
    assert _run_cleanup(monkeypatch, base, _POLICY_30, delete_at - 1) == {org.org_id: ["old_shot"]}
    assert (clip_dir / "Output").exists()
    assert _run_cleanup(monkeypatch, base, _POLICY_30, delete_at + 1) == {org.org_id: ["new_shot"]}
    assert not (clip_dir / "Output").exists()


@pytest.mark.parametrize("source", ["video", "frames_zip"])
def test_other_upload_paths_start_the_count(tmp_path: Path, source: str, isolated_env, monkeypatch):
    base, user_store, org_store = isolated_env
    member = _add_user(user_store, "member_1", "member")
    org = _add_org(org_store, "org_src", member.user_id)
    project_dir, _, _, _ = _old_project_clip(base / org.org_id, "old_shot")

    before = time.time()
    if source == "video":
        video = tmp_path / "take.mp4"
        video.write_bytes(b"video")
        os.utime(video, (1_000_000, 1_000_000))  # a reused upload keeps an old file time
        [clip_dir] = add_clips_to_project(str(project_dir), [str(video)])
    else:
        monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: _POLICY_30)
        monkeypatch.setattr("web.api.routes.upload.check_storage_quota", lambda _r: None)
        monkeypatch.setattr("web.api.routes.upload.finish_upload", lambda _r: None)
        archive = tmp_path / "take.zip"
        _write_png(tmp_path / "frame_0001.png")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(tmp_path / "frame_0001.png", "frame_0001.png")
        res = TestClient(_make_app([member])).post(
            "/api/upload/frames",
            headers={"X-Org-Id": org.org_id},
            files={"file": ("take.zip", archive.read_bytes(), "application/zip")},
        )
        assert res.status_code == 200
        clip_dir = res.json()["clips"][0]["root_path"]

    assert before - 1 <= read_retention_stamp(str(clip_dir)) <= time.time()
    assert _delete_at(Path(clip_dir)) >= before + 30 * DAY - 1


def test_clips_without_a_date_keep_their_old_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "projects"
    _, legacy, _, created = _old_project_clip(base / "org_a")
    _, foldered, _ = _make_v2_clip(base / "org_a", "proj_loose", "no_date", folder_name="reels", mtime=1_700_000_000.0)
    assert _delete_at(legacy) == created + 30 * DAY
    assert _delete_at(foldered) == 1_700_000_000.0 + 30 * DAY
    assert _run_cleanup(monkeypatch, base, _POLICY_30, created + 30 * DAY - 1) == {"org_a": ["no_date"]}
    assert (legacy / "Output").exists()


@pytest.mark.parametrize("content", ["99999999999", "1e400", "nan", "not a date", "", "-5"])
def test_bad_date_file_never_shortens_or_keeps_forever(tmp_path: Path, content: str):
    _, clip_dir, _, created = _old_project_clip(tmp_path / "org_a")
    marker = clip_dir / RETENTION_STAMP_FILE
    marker.write_text(content)
    written = time.time() - 10 * DAY
    os.utime(marker, (written, written))

    start = _delete_at(clip_dir) - 30 * DAY
    # A value that cannot be right counts as the day the file was written, and stays there.
    assert start == pytest.approx(created if content == "-5" else written, abs=1)
    assert start == _delete_at(clip_dir) - 30 * DAY


def test_symlinked_date_file_is_ignored(tmp_path: Path):
    _, clip_dir, _, created = _old_project_clip(tmp_path / "org_a")
    target = tmp_path / "elsewhere"
    target.write_text(repr(time.time()))
    os.symlink(target, clip_dir / RETENTION_STAMP_FILE)
    assert _delete_at(clip_dir) == created + 30 * DAY


def test_saving_a_date_keeps_the_folder_time_and_never_lowers_it(tmp_path: Path):
    _, clip_dir, _ = _make_v2_clip(tmp_path / "org_a", "p", "shot", folder_name="reels", mtime=1_700_000_000.0)
    assert stamp_retention(str(clip_dir), 1_600_000_000.0)
    assert os.stat(clip_dir).st_mtime == 1_700_000_000.0
    assert _delete_at(clip_dir) == 1_700_000_000.0 + 30 * DAY
    assert stamp_retention(str(clip_dir))
    latest = read_retention_stamp(str(clip_dir))
    assert stamp_retention(str(clip_dir), 1_600_000_000.0)
    assert read_retention_stamp(str(clip_dir)) == latest


@pytest.mark.parametrize("delete_mode", ["outputs_only", "full"])
def test_keying_that_finishes_during_the_sweep_is_kept(tmp_path: Path, monkeypatch, delete_mode: str):
    base = tmp_path / "projects"
    _, clip_dir, _, _ = _old_project_clip(base / "org_a", days=40)
    policy = RetentionPolicy(enabled=True, retention_days={"member": 30}, delete_mode=delete_mode)

    calls = []

    def finish_keying() -> bool:
        calls.append(1)
        if len(calls) == 2:  # after the clip was found expired, before it is deleted
            stamp_retention(str(clip_dir))
        return False

    assert _run_cleanup(monkeypatch, base, policy, should_stop=finish_keying) == {}
    assert (clip_dir / "Output").exists()


@pytest.mark.parametrize(
    "job_type,outcome,restarts",
    [
        (JobType.INFERENCE, "ok", True),
        (JobType.INFERENCE, "failed", False),
        (JobType.INFERENCE, "cancelled", False),
        (JobType.PREVIEW_REPROCESS, "ok", False),
        (JobType.VIDEO_EXTRACT, "ok", False),
    ],
)
def test_only_a_successful_local_keying_restarts_the_count(tmp_path, monkeypatch, job_type, outcome, restarts):
    _, clip_dir, entry, created = _old_project_clip(tmp_path / "org_a")

    def run(*_args, **_kwargs):
        if outcome == "failed":
            raise RuntimeError("boom")
        if outcome == "cancelled":
            raise JobCancelledError(entry.name)

    _fake_engine(monkeypatch, entry, run)
    monkeypatch.setattr(worker, "_execute_extraction", run)
    queue = GPUJobQueue()
    queue.submit(GPUJob(job_type=job_type, clip_name=entry.name))
    job = queue.claim_job(worker.local_claimer_id())
    worker._run_job(None, job, queue, str(tmp_path))

    if restarts:
        assert _delete_at(clip_dir) == pytest.approx(time.time() + 30 * DAY, abs=30)
    else:
        assert _delete_at(clip_dir) == created + 30 * DAY


@pytest.mark.parametrize(
    "job_type,status,restarts",
    [
        (JobType.INFERENCE, "completed", True),
        (JobType.INFERENCE, "failed", False),
        (JobType.INFERENCE, "cancelled", False),
        (JobType.PREVIEW_REPROCESS, "completed", False),
        (JobType.VIDEO_EXTRACT, "completed", False),
    ],
)
def test_only_a_successful_node_keying_restarts_the_count(tmp_path, monkeypatch, job_type, status, restarts):
    _, clip_dir, entry, created = _old_project_clip(tmp_path / "org_a")
    entry.input_asset = None  # no frame count, so the result is not checked for uploaded frames
    queue = GPUJobQueue()
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: NodeRegistry())
    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _d: [entry]))
    monkeypatch.setattr(nodes_routes, "_node_clips_dir", lambda *_a, **_k: str(tmp_path))
    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "_get_node_owner_id", lambda *_a: None)
    queue.submit(GPUJob(job_type=job_type, clip_name=entry.name))
    job = queue.claim_job(worker.local_claimer_id())
    job.claimed_by = "node-1"
    if status == "cancelled":
        queue.cancel_job(job)

    result = nodes_routes.JobResultRequest(job_id=job.id, status=status)
    assert nodes_routes.report_job_result("node-1", result, None, BackgroundTasks()) == {"status": "ok"}

    if restarts:
        assert _delete_at(clip_dir) == pytest.approx(time.time() + 30 * DAY, abs=30)
    else:
        assert _delete_at(clip_dir) == created + 30 * DAY


def test_moving_and_renaming_do_not_bring_deletion_forward(isolated_env, monkeypatch: pytest.MonkeyPatch):
    base, user_store, org_store = isolated_env
    member = _add_user(user_store, "member_1", "member")
    org = _add_org(org_store, "org_move", member.user_id)
    org_dir = base / org.org_id
    headers = {"X-Org-Id": org.org_id}
    now = datetime.now().replace(microsecond=0)
    new_project, clip_dir, entry = _make_v2_clip(org_dir, "proj_new", "shot", created=_local_iso(now))
    old_project, _, _, _ = _old_project_clip(org_dir, "other")
    # A clip in a folder is aged by its folder time, here newer than its project.
    _, foldered, _ = _make_v2_clip(org_dir, "proj_old", "in_folder", folder_name="reels", mtime=now.timestamp() - DAY)
    before = {"shot": _delete_at(clip_dir), "in_folder": _delete_at(foldered)}

    client = TestClient(_make_app([member]))
    with patch("web.api.routes.clips.get_service", return_value=SimpleNamespace(scan_clips=lambda _d: [entry])):
        assert client.post(f"/api/clips/shot/move?target_project={old_project.name}", headers=headers).is_success
    assert client.patch("/api/projects/proj_old", headers=headers, json={"display_name": "New"}).is_success
    assert client.delete("/api/projects/proj_old/folders/reels", headers=headers).is_success

    assert _delete_at(old_project / "clips" / "shot") == before["shot"]
    assert _delete_at(old_project / "clips" / "in_folder") == pytest.approx(before["in_folder"])


# --- A clip with a job is left alone ---

_BOTH_MODES = pytest.mark.parametrize("delete_mode", ["outputs_only", "full"])


def _policy(delete_mode: str) -> RetentionPolicy:
    return RetentionPolicy(enabled=True, retention_days={"member": 30}, delete_mode=delete_mode)


def _fake_engine(monkeypatch, entry, run) -> None:
    monkeypatch.setattr(worker, "_find_clip", lambda *_a: entry)
    monkeypatch.setattr(worker.gpu_sandbox, "enabled", lambda: False)
    monkeypatch.setattr(worker, "run_engine_job", run)


def _use_queue(monkeypatch, queue) -> None:
    monkeypatch.setattr("web.api.deps.get_queue", lambda: queue)


@pytest.fixture(params=["memory", "redis"])
def shared_queue(request, monkeypatch):
    if request.param == "memory":
        return InMemoryJobState()
    fakeredis = pytest.importorskip("fakeredis")
    monkeypatch.setattr("web.api.redis_client._client", fakeredis.FakeRedis(decode_responses=True))
    monkeypatch.setattr("web.api.redis_client._REDIS_URL", "redis://fake:6379/0")
    return RedisJobState()


@_BOTH_MODES
@pytest.mark.parametrize("job_type", [JobType.INFERENCE, JobType.VIDEO_EXTRACT, JobType.PREVIEW_REPROCESS])
def test_sweep_leaves_a_clip_with_a_queued_or_running_job(tmp_path, monkeypatch, shared_queue, job_type, delete_mode):
    base = tmp_path / "projects"
    _, clip_dir, _, _ = _old_project_clip(base / "org_a", days=40)
    _use_queue(monkeypatch, shared_queue)
    shared_queue.submit(GPUJob(job_type=job_type, clip_name="shot", org_id="org_a"))

    stats: dict = {}
    assert _run_cleanup(monkeypatch, base, _policy(delete_mode), stats=stats) == {}
    assert stats["attempted"] == 0
    job = shared_queue.claim_job("local:another-replica")
    assert _run_cleanup(monkeypatch, base, _policy(delete_mode)) == {}
    assert (clip_dir / "Output").exists()

    assert shared_queue.fail_job(job, "boom")
    assert _run_cleanup(monkeypatch, base, _policy(delete_mode)) == {"org_a": ["shot"]}


@_BOTH_MODES
def test_sweep_leaves_a_clip_whose_job_arrives_just_before_deleting(tmp_path, monkeypatch, delete_mode):
    base = tmp_path / "projects"
    _, clip_dir, _, _ = _old_project_clip(base / "org_a", days=40)
    queue = InMemoryJobState()
    _use_queue(monkeypatch, queue)
    real_size = os.path.getsize

    def submit_while_counting(path):
        if not queue.queue_snapshot:  # after the first check of the jobs, before anything is deleted
            queue.submit(GPUJob(job_type=JobType.INFERENCE, clip_name="shot", org_id="org_a"))
        return real_size(path)

    monkeypatch.setattr(os.path, "getsize", submit_while_counting)
    assert _run_cleanup(monkeypatch, base, _policy(delete_mode)) == {}
    assert (clip_dir / "Output").exists()


@pytest.mark.parametrize("org_id,kept", [("org_b", False), (None, True)])
def test_sweep_matches_jobs_by_organization(tmp_path, monkeypatch, org_id, kept):
    base = tmp_path / "projects"
    _old_project_clip(base / "org_a", days=40)
    queue = InMemoryJobState()
    _use_queue(monkeypatch, queue)
    queue.submit(GPUJob(job_type=JobType.INFERENCE, clip_name="shot", org_id=org_id))
    assert _run_cleanup(monkeypatch, base, _POLICY_30) == ({} if kept else {"org_a": ["shot"]})


def test_a_job_that_never_starts_does_not_keep_files_forever(tmp_path, monkeypatch, shared_queue):
    base = tmp_path / "projects"
    _old_project_clip(base / "org_a", days=40)
    _use_queue(monkeypatch, shared_queue)
    job = GPUJob(job_type=JobType.INFERENCE, clip_name="shot", org_id="org_a", queued_at=time.time() - 6 * DAY)
    shared_queue.submit(job)
    assert _run_cleanup(monkeypatch, base, _POLICY_30) == {}
    later = time.time() + 2 * DAY
    assert _run_cleanup(monkeypatch, base, _POLICY_30, later) == {"org_a": ["shot"]}


def test_a_job_saved_without_a_time_counts_from_when_cleanup_first_sees_it(tmp_path, monkeypatch, shared_queue):
    from tests._memory_storage import MemoryStorage

    storage = MemoryStorage()
    monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
    base = tmp_path / "projects"
    _old_project_clip(base / "org_a", days=40)
    _use_queue(monkeypatch, shared_queue)
    old = GPUJob(job_type=JobType.INFERENCE, clip_name="shot", org_id="org_a").to_dict()
    del old["queued_at"]  # saved by the version before this one
    job = GPUJob.from_dict(old)
    shared_queue.submit(job)

    first = time.time() + 40 * DAY  # however long it waited before
    for now in (first, first + 6 * DAY):
        assert _run_cleanup(monkeypatch, base, _POLICY_30, now) == {}
    assert _run_cleanup(monkeypatch, base, _POLICY_30, first + 8 * DAY) == {"org_a": ["shot"]}


def test_sweep_reads_an_unreadable_queue_once_and_only_for_clips_with_results(tmp_path, monkeypatch):
    base = tmp_path / "projects"
    for org in ("org_a", "org_b"):
        _old_project_clip(base / org, days=40)
        _make_v2_clip(base / org, "proj_old", "cleared", with_output=False)
    reads, asked = [], []

    def unreadable():
        reads.append(len(asked))
        raise TimeoutError

    monkeypatch.setattr("web.api.deps.get_queue", unreadable)
    stats: dict = {}
    assert _run_cleanup(monkeypatch, base, _POLICY_30, stats=stats, should_stop=lambda: asked.append(1)) == {}
    assert len(reads) == 1 and reads[0] >= 2  # should_stop came first
    assert stats["errors"] == ["job queue unreadable"]

    assert _run_cleanup(monkeypatch, base, _POLICY_30, should_stop=lambda: len(asked) > 0) == {}
    assert len(reads) == 1


def test_nothing_to_delete_means_no_queue_read(tmp_path, monkeypatch):
    base = tmp_path / "projects"
    _old_project_clip(base / "org_a", days=40, with_output=False)
    monkeypatch.setattr("web.api.deps.get_queue", lambda: pytest.fail("queue read"))
    assert _run_cleanup(monkeypatch, base, _POLICY_30) == {}


@_BOTH_MODES
def test_sweep_deletes_nothing_when_the_queue_cannot_be_read(tmp_path, monkeypatch, delete_mode):
    base = tmp_path / "projects"
    _, clip_dir, _, _ = _old_project_clip(base / "org_a", days=40)

    def unreadable():
        raise ConnectionError("redis is down")

    monkeypatch.setattr("web.api.deps.get_queue", unreadable)
    assert _run_cleanup(monkeypatch, base, _policy(delete_mode)) == {}
    assert (clip_dir / "Output").exists()


@_BOTH_MODES
def test_sweep_during_and_right_after_a_keying_keeps_every_frame(tmp_path, monkeypatch, delete_mode):
    base = tmp_path / "projects"
    _, clip_dir, entry, _ = _old_project_clip(base / "org_a", days=40, with_output=False)
    queue = InMemoryJobState()
    _use_queue(monkeypatch, queue)
    swept = []

    def sweep():
        swept.append(_run_cleanup(monkeypatch, base, _policy(delete_mode)))

    def key(*_args, **_kwargs):
        for i in range(10):
            _write_png(clip_dir / "Output" / "Comp" / f"frame_{i:06d}.png")
            sweep()

    _fake_engine(monkeypatch, entry, key)
    complete = queue.complete_job

    def complete_then_sweep(job):
        done = complete(job)
        sweep()
        return done

    monkeypatch.setattr(queue, "complete_job", complete_then_sweep)
    queue.submit(GPUJob(job_type=JobType.INFERENCE, clip_name="shot"))
    job = queue.claim_job(worker.local_claimer_id())
    worker._run_job(None, job, queue, str(base / "org_a"))

    assert swept == [{}] * 11
    assert len(list((clip_dir / "Output" / "Comp").iterdir())) == 10


def test_full_cleanup_of_the_last_loose_clip_keeps_clips_in_folders(tmp_path, monkeypatch):
    base = tmp_path / "projects"
    project_dir, loose, _, _ = _old_project_clip(base / "org_a", days=40)
    _, foldered, _ = _make_v2_clip(base / "org_a", "proj_old", "busy", folder_name="reels")
    queue = InMemoryJobState()
    _use_queue(monkeypatch, queue)
    queue.submit(GPUJob(job_type=JobType.INFERENCE, clip_name="busy", org_id="org_a"))
    assert _run_cleanup(monkeypatch, base, _policy("full")) == {"org_a": ["shot"]}
    assert not loose.exists()
    assert (foldered / "Output").exists()
    assert project_dir.exists()


@pytest.mark.parametrize("source", ["video", "images", "frames_zip"])
def test_full_cleanup_during_an_upload_keeps_the_new_clip(isolated_env, monkeypatch, tmp_path, source):
    base, user_store, org_store = isolated_env
    member = _add_user(user_store, "member_1", "member")
    org = _add_org(org_store, "org_race", member.user_id)
    project_dir = base / org.org_id / "proj_old"
    (project_dir / "clips").mkdir(parents=True)
    old = _local_iso(datetime.now() - timedelta(days=40))
    write_project_json(str(project_dir), {"version": 2, "display_name": "p", "created": old, "clips": []})
    monkeypatch.setattr("web.api.routes.upload.check_storage_quota", lambda _r: None)
    monkeypatch.setattr("web.api.routes.upload.finish_upload", lambda _r: None)
    policy = _policy("full")
    monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: policy)
    swept = []
    real_copy, real_write = shutil.copy2, project_mod.write_clip_json

    def sweep() -> None:
        swept.append(_run_cleanup(monkeypatch, base, policy))

    def copy_then_sweep(src, dst, *args, **kwargs):
        done = real_copy(src, dst, *args, **kwargs)
        if os.path.basename(os.path.dirname(str(dst))) == "Frames" and not swept:
            sweep()  # the first frame is in the clip, the upload is not finished
        return done

    def sweep_then_write(*args, **kwargs):
        sweep()  # the video is in the clip, the upload is not finished
        return real_write(*args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", copy_then_sweep)
    if source == "video":
        monkeypatch.setattr(project_mod, "write_clip_json", sweep_then_write)
    _write_png(tmp_path / "frame_0001.png")
    image = (tmp_path / "frame_0001.png").read_bytes()
    client = TestClient(_make_app([member]))
    headers = {"X-Org-Id": org.org_id}
    if source == "video":
        video = tmp_path / "take.mp4"
        video.write_bytes(b"video")
        add_clips_to_project(str(project_dir), [str(video)])
    elif source == "images":
        res = client.post(
            f"/api/upload/images?project={project_dir.name}",
            headers=headers,
            files=[("files", ("frame_0001.png", image, "image/png"))],
        )
        assert res.status_code == 200
    else:
        archive = tmp_path / "take.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("frame_0001.png", image)
        res = client.post(
            "/api/upload/frames",
            headers=headers,
            files={"file": ("take.zip", archive.read_bytes(), "application/zip")},
        )
        assert res.status_code == 200
    assert swept == [{}]


@pytest.mark.parametrize("job_type,restarts", [(JobType.INFERENCE, True), (JobType.PREVIEW_REPROCESS, False)])
def test_multi_gpu_subprocess_completion_saves_the_date_first(tmp_path, monkeypatch, job_type, restarts):
    _, clip_dir, entry, created = _old_project_clip(tmp_path / "org_a")
    callbacks = {}

    class FakePool:
        gpu_count = 2

        def set_callbacks(self, **kwargs):
            callbacks.update(kwargs)

        def __getattr__(self, _name):
            return lambda *a, **k: None

    monkeypatch.setattr(worker.gpu_sandbox, "enabled", lambda: False)
    monkeypatch.setattr(worker, "local_gpu_allowed", lambda: True)
    monkeypatch.setattr(worker, "local_gpu_capable", lambda force=False: (True, ""))
    monkeypatch.setattr("web.api.gpu_pool.GPUWorkerPool", FakePool)
    monkeypatch.setattr(worker, "_find_clip", lambda *_a: entry)
    stop = threading.Event()
    stop.set()
    queue = InMemoryJobState()
    worker.worker_loop(None, queue, str(tmp_path), stop, max_gpu_workers=2)

    queue.submit(GPUJob(job_type=job_type, clip_name="shot"))
    job = queue.claim_job(worker.local_claimer_id())
    seen = []
    complete = queue.complete_job
    monkeypatch.setattr(queue, "complete_job", lambda j: seen.append(_delete_at(clip_dir)) or complete(j))
    callbacks["on_completed"](job.id, "shot", "COMPLETE")

    assert (seen[0] > created + 30 * DAY) is restarts
