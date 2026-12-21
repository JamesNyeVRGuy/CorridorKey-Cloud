"""Tests for preview fast path, caching headers, RGBA preservation, gzip exclusion, and ZIP isolation."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from web.api.app import _MediaAwareGZipMiddleware
from web.api.auth import UserContext
from web.api.org_isolation import set_base_clips_dir
from web.api.routes import preview


def _write_png(path: Path, arr: np.ndarray, compression: int = 9) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".png", arr, [cv2.IMWRITE_PNG_COMPRESSION, compression])
    assert ok
    data = buf.tobytes()
    path.write_bytes(data)
    return data


def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(_MediaAwareGZipMiddleware, minimum_size=100)
    app.include_router(preview.router)

    @app.get("/api/test-json")
    def test_json():
        return JSONResponse({"payload": "x" * 2000})

    @app.get("/api/test-json-custom-cc")
    def test_json_custom_cc():
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    return app


def _make_clip(
    root: Path,
    name: str,
    arr: np.ndarray,
    *,
    pass_dir: str = "Frames",
    fname: str = "frame_000000.png",
) -> Path:
    clip_root = root / "proj" / "clips" / name
    _write_png(clip_root / pass_dir / fname, arr)
    return clip_root


@pytest.fixture
def preview_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import web.api.org_isolation as iso_mod
    import web.api.orgs as orgs_mod
    import web.api.tier_guard as tg_mod
    from web.api import auth as auth_mod
    from web.api import database as db_mod
    from web.api import persist

    persist.init(str(tmp_path))
    db_mod._backend = None
    orgs_mod._org_store = None
    set_base_clips_dir(str(tmp_path))
    preview.set_clips_dir(str(tmp_path))

    monkeypatch.setattr(iso_mod, "AUTH_ENABLED", True)
    monkeypatch.setattr(tg_mod, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth_mod, "AUTH_ENABLED", False)

    yield tmp_path

    db_mod._backend = None
    orgs_mod._org_store = None


def _fake_scan(clips_dir: str):
    class _Clip:
        def __init__(self, name: str, root_path: str):
            self.name = name
            self.root_path = root_path

    out = []
    base = Path(clips_dir)
    if not base.is_dir():
        return out
    for p in base.glob("*/clips/*"):
        if p.is_dir():
            out.append(_Clip(p.name, str(p)))
    return out


class TestPreviewFastPathAndHeaders:
    def test_streams_stored_8bit_png_verbatim_with_etag_and_304(self, preview_env: Path):
        # Create a 256x256 noisy 8-bit PNG saved at max compression (9) so
        # cv2.imencode default (level 3) would produce different, larger bytes.
        rng = np.random.default_rng(42)
        arr = rng.integers(0, 255, size=(256, 256, 3), dtype=np.uint8)
        clip_root = _make_clip(preview_env / "org_a", "shot1", arr)
        raw_bytes = (clip_root / "Frames" / "frame_000000.png").read_bytes()

        class _Svc:
            def scan_clips(self, d):
                return _fake_scan(d)

        app = _make_app()
        client = TestClient(app)
        user = UserContext(user_id="u1", email="u1@example.test", tier="member", org_ids=["org_a"])

        with (
            patch("web.api.routes.preview.get_service", return_value=_Svc()),
            patch("web.api.org_isolation.get_current_user", return_value=user),
            patch("web.api.org_isolation.get_org_store") as mock_store,
        ):
            mock_store.return_value.is_member.return_value = True
            r = client.get(
                "/api/preview/shot1/input/0",
                headers={"X-Org-Id": "org_a", "Accept-Encoding": "gzip"},
            )
            assert r.status_code == 200
            assert r.content == raw_bytes
            assert r.headers["content-type"] == "image/png"
            assert "private" in r.headers["cache-control"]
            assert "max-age=3600" in r.headers["cache-control"]
            assert "etag" in r.headers
            assert not r.headers["etag"].startswith("W/")
            assert "content-encoding" not in r.headers

            # Conditional GET returns 304 Not Modified with empty body.
            r304 = client.get(
                "/api/preview/shot1/input/0",
                headers={"X-Org-Id": "org_a", "If-None-Match": r.headers["etag"]},
            )
            assert r304.status_code == 304
            assert r304.content == b""
            assert r304.headers["etag"] == r.headers["etag"]
            assert "private" in r304.headers["cache-control"]

    def test_api_json_defaults_to_private_no_store_and_uses_gzip(self):
        app = _make_app()
        client = TestClient(app)
        r = client.get("/api/test-json", headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200
        assert r.headers["cache-control"] == "private, no-store"
        assert r.headers.get("content-encoding") == "gzip"

        r_custom = client.get("/api/test-json-custom-cc")
        assert r_custom.status_code == 200
        assert r_custom.headers["cache-control"] == "no-cache, no-store, must-revalidate"

    def test_frame_to_png_preserves_rgba_alpha(self):
        rgba = np.zeros((16, 16, 4), dtype=np.uint8)
        rgba[:, :, 0] = 200  # R
        rgba[:, :, 1] = 100  # G
        rgba[:, :, 2] = 50  # B
        rgba[:, :, 3] = 128  # A
        png_bytes = preview._frame_to_png_bytes(rgba)
        decoded = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
        assert decoded.shape == (16, 16, 4)
        assert int(decoded[0, 0, 3]) == 128
        assert int(decoded[0, 0, 2]) == 200  # R moved to BGRA channel 2

    def test_download_zip_isolated_across_orgs_and_cleaned_up(self, preview_env: Path):
        red = np.full((16, 16, 3), (0, 0, 255), dtype=np.uint8)
        blue = np.full((16, 16, 3), (255, 0, 0), dtype=np.uint8)
        _make_clip(preview_env / "org_a", "shared_name", red, fname="org_a_only.png")
        _make_clip(preview_env / "org_b", "shared_name", blue, fname="org_b_only.png")

        class _Svc:
            def scan_clips(self, d):
                return _fake_scan(d)

        app = _make_app()
        client = TestClient(app)
        user_a = UserContext(user_id="ua", email="a@example.test", tier="member", org_ids=["org_a"])
        user_b = UserContext(user_id="ub", email="b@example.test", tier="member", org_ids=["org_b"])

        def _fake_user(request):
            return user_a if request.headers.get("X-Org-Id") == "org_a" else user_b

        with (
            patch("web.api.routes.preview.get_service", return_value=_Svc()),
            patch("web.api.org_isolation.get_current_user", side_effect=_fake_user),
            patch("web.api.org_isolation.get_org_store") as mock_store,
        ):
            mock_store.return_value.is_member.return_value = True
            ra = client.get("/api/preview/shared_name/input/download", headers={"X-Org-Id": "org_a"})
            rb = client.get("/api/preview/shared_name/input/download", headers={"X-Org-Id": "org_b"})

        assert ra.status_code == 200
        assert rb.status_code == 200
        assert ra.headers["cache-control"] == "private, no-store"
        assert rb.headers["cache-control"] == "private, no-store"

        names_a = zipfile.ZipFile(io.BytesIO(ra.content)).namelist()
        names_b = zipfile.ZipFile(io.BytesIO(rb.content)).namelist()
        assert names_a == ["input/org_a_only.png"]
        assert names_b == ["input/org_b_only.png"]

        # Verify temp ZIP files were deleted after streaming completed.
        dl_root = Path(preview._cache_dir) / "downloads"
        assert list(dl_root.rglob("*.zip")) == []
