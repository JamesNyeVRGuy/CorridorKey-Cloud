"""Upload routes return and queue only the clips created by that request."""

from __future__ import annotations

import io
import json
import zipfile
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.service import CorridorKeyService
from web.api.auth import UserContext
from web.api.routes import upload
from web.api.state import InMemoryJobState

PNG = cv2.imencode(".png", np.zeros((4, 4), np.uint8))[1].tobytes()


def _make_zip(frame_name: str = "frame_0001.png") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(frame_name, PNG)
    return buf.getvalue()


@pytest.fixture
def site(monkeypatch, tmp_path):
    root = tmp_path / "org"
    root.mkdir()
    queue = InMemoryJobState()
    service = CorridorKeyService()
    user = UserContext(user_id="u1", email="u1@example.test", tier="member")

    monkeypatch.setattr(upload, "resolve_clips_dir", lambda *_a, **_k: str(root))
    monkeypatch.setattr(upload, "resolve_org_id", lambda *_a, **_k: "org")
    monkeypatch.setattr(upload, "check_storage_quota", lambda *_: None)
    monkeypatch.setattr(upload, "finish_upload", lambda *_: None)
    monkeypatch.setattr(upload, "get_service", lambda: service)
    monkeypatch.setattr(upload, "get_queue", lambda: queue)
    monkeypatch.setattr(upload.media_sandbox, "probe_video", lambda _path: {})
    monkeypatch.setattr("web.api.tier_limits.check_video_limits", lambda *_: None)
    monkeypatch.setattr("web.api.routes.clips.set_job_min_vram", lambda job, clip: None)
    monkeypatch.setattr("web.api.auth.get_current_user", lambda _req: user)

    def seed_video_project(project_name: str, clip_name: str) -> None:
        proj = root / project_name
        src = proj / "clips" / clip_name / "Source"
        src.mkdir(parents=True)
        (src / f"{clip_name}.mp4").write_bytes(b"video")
        (proj / "project.json").write_text(json.dumps({"version": 2, "clips": [clip_name]}))

    app = FastAPI()

    @app.middleware("http")
    async def sign_in(request, call_next):
        request.state.user = user
        return await call_next(request)

    app.include_router(upload.router)
    return SimpleNamespace(
        client=TestClient(app),
        root=root,
        queue=queue,
        service=service,
        seed_video_project=seed_video_project,
    )


def test_video_upload_returns_and_queues_only_new_clip(site):
    site.seed_video_project("proj", "old")
    site.seed_video_project("proj_2", "v")

    r = site.client.post(
        "/api/upload/video",
        params={"project": "proj"},
        files={"file": ("fresh.mp4", b"video")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["name"] for c in body["clips"]] == ["fresh"]
    assert [j.clip_name for j in site.queue.queue_snapshot] == ["fresh"]


def test_video_upload_into_folder_returns_and_queues_only_new_clip(site):
    site.seed_video_project("proj", "old")
    site.seed_video_project("proj_2", "v")
    (site.root / "proj" / "folders" / "day1").mkdir(parents=True)

    r = site.client.post(
        "/api/upload/video",
        params={"project": "proj", "folder": "day1"},
        files={"file": ("fresh.mp4", b"video")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["name"] for c in body["clips"]] == ["fresh"]
    assert [j.clip_name for j in site.queue.queue_snapshot] == ["fresh"]


def test_video_upload_into_sibling_prefix_project_finds_its_clip(site):
    site.seed_video_project("proj", "shot")
    site.seed_video_project("proj_2", "old")

    r = site.client.post(
        "/api/upload/video",
        params={"project": "proj_2"},
        files={"file": ("shot.mp4", b"video")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["name"] for c in body["clips"]] == ["shot"]
    assert [j.clip_name for j in site.queue.queue_snapshot] == ["shot"]


def test_images_upload_returns_only_new_clip(site):
    site.seed_video_project("proj", "old")
    site.seed_video_project("proj_2", "v")

    r = site.client.post(
        "/api/upload/images",
        params={"project": "proj", "name": "fresh"},
        files=[("files", ("a.png", PNG))],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["name"] for c in body["clips"]] == ["fresh"]


def test_frames_upload_returns_only_new_clip_with_prefix_sibling(site, monkeypatch):
    class _FixedDatetime:
        @classmethod
        def now(cls):
            return SimpleNamespace(
                strftime=lambda _fmt: "270102_000000",
                isoformat=lambda: "2027-01-02T00:00:00",
            )

    monkeypatch.setattr("datetime.datetime", _FixedDatetime)
    site.seed_video_project("270102_000000_shot_2", "v")

    r = site.client.post(
        "/api/upload/frames",
        files={"file": ("shot.zip", _make_zip())},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["name"] for c in body["clips"]] == ["shot"]


def test_two_same_name_video_uploads_each_report_own_clip(site):
    site.seed_video_project("proj", "old")

    r1 = site.client.post("/api/upload/video", params={"project": "proj"}, files={"file": ("shot.mp4", b"v1")})
    r2 = site.client.post("/api/upload/video", params={"project": "proj"}, files={"file": ("shot.mp4", b"v2")})
    assert r1.status_code == 200 and r2.status_code == 200
    assert [c["name"] for c in r1.json()["clips"]] == ["shot"]
    assert [c["name"] for c in r2.json()["clips"]] == ["shot_2"]
    assert [j.clip_name for j in site.queue.queue_snapshot] == ["shot", "shot_2"]


def test_two_same_name_image_uploads_each_report_own_clip(site):
    site.seed_video_project("proj", "old")

    r1 = site.client.post("/api/upload/images", params={"project": "proj"}, files=[("files", ("shot.png", PNG))])
    r2 = site.client.post("/api/upload/images", params={"project": "proj"}, files=[("files", ("shot.png", PNG))])
    assert r1.status_code == 200 and r2.status_code == 200
    assert [c["name"] for c in r1.json()["clips"]] == ["shot"]
    assert [c["name"] for c in r2.json()["clips"]] == ["shot_2"]


def test_two_same_name_frame_zip_uploads_each_report_own_clip(site):
    r1 = site.client.post("/api/upload/frames", files={"file": ("shot.zip", _make_zip())})
    r2 = site.client.post("/api/upload/frames", files={"file": ("shot.zip", _make_zip())})
    assert r1.status_code == 200 and r2.status_code == 200
    clips1 = r1.json()["clips"]
    clips2 = r2.json()["clips"]
    assert [c["name"] for c in clips1] == ["shot"]
    assert [c["name"] for c in clips2] == ["shot"]
    assert clips1[0]["project_name"] != clips2[0]["project_name"]


def test_two_same_name_new_project_video_uploads_each_report_own_clip(site, monkeypatch):
    import itertools

    seq = itertools.count(1)
    monkeypatch.setattr("backend.project.uuid.uuid4", lambda: SimpleNamespace(hex=f"{next(seq):06x}" + "0" * 26))

    r1 = site.client.post("/api/upload/video", files={"file": ("shot.mp4", b"v1")})
    r2 = site.client.post("/api/upload/video", files={"file": ("shot.mp4", b"v2")})
    assert r1.status_code == 200 and r2.status_code == 200
    clips1 = r1.json()["clips"]
    clips2 = r2.json()["clips"]
    assert [c["name"] for c in clips1] == ["shot"]
    assert [c["name"] for c in clips2] == ["shot"]
    assert clips1[0]["project_name"] != clips2[0]["project_name"]


def test_two_same_name_new_project_image_uploads_each_report_own_clip(site):
    r1 = site.client.post("/api/upload/images", files=[("files", ("shot.png", PNG))])
    r2 = site.client.post("/api/upload/images", files=[("files", ("shot.png", PNG))])
    assert r1.status_code == 200 and r2.status_code == 200
    clips1 = r1.json()["clips"]
    clips2 = r2.json()["clips"]
    assert [c["name"] for c in clips1] == ["shot"]
    assert [c["name"] for c in clips2] == ["shot"]
    assert clips1[0]["project_name"] != clips2[0]["project_name"]
