"""Hints must be uploaded below /api/upload/: a separate file host forwards nothing else."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api.auth import UserContext
from web.api.routes import clips as clips_routes
from web.api.routes import upload as upload_routes

API_TS = Path(__file__).parents[1] / "web/frontend/lib/api.ts"


def test_hint_upload_route_saves_the_hint(monkeypatch, tmp_path):
    root = tmp_path / "shot"
    root.mkdir()
    clip = SimpleNamespace(name="shot", root_path=str(root))
    monkeypatch.setattr(clips_routes, "resolve_clips_dir", lambda _request: str(tmp_path))
    monkeypatch.setattr(clips_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _path: [clip]))
    app = FastAPI()

    @app.middleware("http")
    async def sign_in(request, call_next):
        request.state.user = UserContext(user_id="u1", email="u1@example.test", tier="member")
        return await call_next(request)

    app.include_router(upload_routes.router)
    ok, png = cv2.imencode(".png", np.full((4, 5), 128, np.uint8))
    assert ok

    r = TestClient(app).post("/api/upload/alpha-hint/shot", files={"file": ("hint.png", png.tobytes())})

    assert r.status_code == 200, r.text
    assert (r.json()["present"], r.json()["kind"], r.json()["frames"]) == (True, "image", 1)
    assert (root / "AlphaHint" / "000000.png").is_file()


def test_every_upload_of_the_web_app_uses_a_path_the_file_host_forwards():
    paths = re.findall(r"uploadRequest\(\s*`([^`]+)`", API_TS.read_text(encoding="utf-8"))
    assert len(paths) >= 6
    assert [p for p in paths if not p.startswith("/api/upload/")] == []
