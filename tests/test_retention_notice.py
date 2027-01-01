"""Tests for retention notice computation, API responses, and cleanup agreement."""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.clip_state import ClipEntry, ClipState
from backend.project import write_project_json
from web.api import auth as auth_mod
from web.api import clip_retention
from web.api import org_isolation as iso_mod
from web.api import tier_guard as tg_mod
from web.api.clip_retention import (
    RetentionPolicy,
    cleanup_once,
    get_clip_retention,
    load_retention_context,
    retention_policy_for_tier,
)
from web.api.orgs import Org, OrgStore
from web.api.routes import admin as admin_routes
from web.api.routes import clips as clips_routes
from web.api.routes import projects as projects_routes
from web.api.routes import upload as upload_routes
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
