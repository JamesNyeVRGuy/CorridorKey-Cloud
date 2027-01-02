"""Project and folder names from a request must never lead outside the caller's organization."""

from __future__ import annotations

import json
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api.auth import UserContext
from web.api.routes import projects, upload

PNG = cv2.imencode(".png", np.zeros((4, 4), np.uint8))[1].tobytes()


@pytest.fixture
def site(monkeypatch, tmp_path):
    base = tmp_path / "base"
    for org in ("mine", "other"):
        project = base / org / "proj"
        (project / "clips" / "shot" / "Frames").mkdir(parents=True)
        (project / "folders" / "day1").mkdir(parents=True)
        (project / "project.json").write_text(json.dumps({"version": 2, "clips": ["shot"]}))
    (base / "mine" / "link").symlink_to(base / "other" / "proj")
    for module in (projects, upload):
        monkeypatch.setattr(module, "resolve_clips_dir", lambda *_a, **_k: str(base / "mine"))
        monkeypatch.setattr(module, "resolve_org_id", lambda *_a, **_k: "mine")
    monkeypatch.setattr(upload, "check_storage_quota", lambda *_: None)
    monkeypatch.setattr(upload, "finish_upload", lambda *_: None)
    monkeypatch.setattr(upload, "get_service", lambda: SimpleNamespace(scan_clips=lambda *_: []))
    monkeypatch.setattr(upload.media_sandbox, "probe_video", lambda _path: {})
    monkeypatch.setattr("web.api.tier_limits.check_video_limits", lambda *_: None)
    app = FastAPI()

    @app.middleware("http")
    async def sign_in(request, call_next):
        request.state.user = UserContext(user_id="u1", email="u1@example.test", tier="member")
        return await call_next(request)

    app.include_router(projects.router)
    app.include_router(upload.router)

    def snapshot():
        return {str(p.relative_to(base)): p.read_bytes() if p.is_file() else None for p in base.rglob("*")}

    return SimpleNamespace(client=TestClient(app, raise_server_exceptions=False), base=base, snapshot=snapshot)


def _images(client, **query):
    return client.post("/api/upload/images", params=query, files=[("files", ("a.png", PNG))])


def _video(client, **query):
    return client.post("/api/upload/video", params=query, files={"file": ("a.mp4", b"video")})


@pytest.mark.parametrize("send", [_images, _video])
@pytest.mark.parametrize(
    "query",
    [
        {"project": "../other/proj"},
        {"project": ".."},
        {"project": "."},
        {"project": "proj/clips/shot"},
        {"project": "link"},
        {"project": "proj", "folder": "../../../other/proj/clips"},
        {"project": "proj", "folder": ".."},
        {"project": "proj", "folder": "day1/../../clips"},
    ],
)
def test_upload_refuses_names_that_leave_the_project(site, send, query):
    before = site.snapshot()
    assert send(site.client, **query).status_code == 404
    assert site.snapshot() == before


def test_upload_refuses_an_absolute_path(site, tmp_path):
    before = site.snapshot()
    for send in (_images, _video):
        assert send(site.client, project=str(site.base / "other" / "proj")).status_code == 404
        assert send(site.client, project="proj", folder=str(tmp_path / "elsewhere")).status_code == 404
    assert site.snapshot() == before and not (tmp_path / "elsewhere").exists()


@pytest.mark.parametrize("name", ["%2e%2e", "%2e", "link"])
def test_project_routes_refuse_names_that_leave_the_organization(site, name):
    before = site.snapshot()
    c = site.client
    assert c.patch(f"/api/projects/{name}", json={"display_name": "x"}).status_code == 404
    assert c.post(f"/api/projects/{name}/folders", json={"name": "x"}).status_code == 404
    assert c.delete(f"/api/projects/{name}").status_code == 404
    assert c.delete(f"/api/projects/{name}/folders/day1").status_code == 404
    assert c.delete(f"/api/projects/proj/folders/{name}").status_code == 404
    assert site.snapshot() == before


def test_normal_names_still_work(site):
    mine = site.base / "mine" / "proj"
    assert _images(site.client, project="proj").status_code == 200
    assert _images(site.client, project="proj", folder="day1").status_code == 200
    assert _images(site.client, project="proj", folder="new folder").status_code == 200
    assert (mine / "clips" / "a" / "Frames" / "a.png").is_file()
    assert (mine / "folders" / "day1" / "a" / "Frames" / "a.png").is_file()
    assert (mine / "folders" / "new folder" / "a" / "Frames" / "a.png").is_file()
    assert _video(site.client, project="proj", folder="day1").status_code == 200
    assert site.client.patch("/api/projects/proj", json={"display_name": "New"}).status_code == 200
    assert site.client.post("/api/projects/proj/folders", json={"name": "b"}).status_code == 200
    assert site.client.delete("/api/projects/proj").status_code == 200
    assert not mine.exists() and (site.base / "other" / "proj").exists()
