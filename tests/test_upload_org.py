"""The extraction job started by an upload belongs to the org the file was saved in."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.service import CorridorKeyService
from web.api import org_isolation, orgs
from web.api.auth import UserContext
from web.api.routes import jobs as jobs_routes
from web.api.routes import upload as upload_routes
from web.api.state import InMemoryJobState


@pytest.fixture
def site(migrated_postgres, monkeypatch, tmp_path):
    store = orgs.OrgStore()
    queue = InMemoryJobState()
    user = UserContext(user_id="u1", tier="member", email="a@example.test")
    monkeypatch.setattr(org_isolation, "AUTH_ENABLED", True)
    monkeypatch.setattr(org_isolation, "_base_clips_dir", str(tmp_path))
    for module in (org_isolation, orgs):
        monkeypatch.setattr(module, "get_org_store", lambda: store)
    for module in (org_isolation, upload_routes, jobs_routes):
        monkeypatch.setattr(module, "get_current_user", lambda request: user, raising=False)
    monkeypatch.setattr("web.api.auth.get_current_user", lambda request: user)
    monkeypatch.setattr("web.api.tier_limits.check_tier_limits", lambda *a, **k: None)
    monkeypatch.setattr("web.api.tier_limits.check_video_limits", lambda *a, **k: None)
    monkeypatch.setattr("web.api.routes.clips.set_job_min_vram", lambda job, clip: None)
    monkeypatch.setattr(upload_routes, "check_storage_quota", lambda request: None)
    monkeypatch.setattr(upload_routes, "finish_upload", lambda request: None)
    monkeypatch.setattr(upload_routes.media_sandbox, "probe_video", lambda path: {})
    service = CorridorKeyService()
    for module in (upload_routes, jobs_routes):
        monkeypatch.setattr(module, "get_queue", lambda: queue)
        monkeypatch.setattr(module, "get_service", lambda: service, raising=False)
    app = FastAPI()
    app.include_router(upload_routes.router)
    app.include_router(jobs_routes.router)
    client = TestClient(app)

    def upload(url="/api/upload/video", **headers):
        r = client.post(url, files={"file": ("shot.mp4", b"not really a video")}, headers=headers)
        assert r.status_code == 200, r.text
        (job,) = queue.queue_snapshot
        (saved,) = [d.name for d in tmp_path.iterdir() if any(d.rglob("*.mp4"))]
        return job.org_id, saved

    return SimpleNamespace(store=store, queue=queue, client=client, upload=upload, root=tmp_path)


def test_an_org_the_user_is_not_in_is_ignored(site):
    mine = site.store.ensure_personal_org("u1", "a@example.test").org_id
    theirs = site.store.ensure_personal_org("u2", "b@example.test").org_id
    assert site.upload(**{"X-Org-Id": theirs}) == (mine, mine)


def test_the_chosen_org_is_used(site):
    site.store.ensure_personal_org("u1", "a@example.test")
    team = site.store.create_org("Team", "u1").org_id
    assert site.upload(**{"X-Org-Id": team}) == (team, team)


def test_the_org_in_the_address_is_used(site):
    site.store.ensure_personal_org("u1", "a@example.test")
    team = site.store.create_org("Team", "u1").org_id
    assert site.upload(f"/api/upload/video?org={team}") == (team, team)


def test_a_new_user_gets_a_personal_org(site):
    org, saved = site.upload()
    assert org == saved == site.store.get_personal_org("u1").org_id


def test_first_extraction_of_a_new_user_has_their_org(site):
    r = site.client.post("/api/jobs/extract", json={"clip_names": ["shot"]})
    assert r.status_code == 200, r.text
    (job,) = site.queue.queue_snapshot
    assert job.org_id == site.store.get_personal_org("u1").org_id
