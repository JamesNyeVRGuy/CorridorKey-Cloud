"""Tests for preview fast path, caching headers, RGBA preservation, gzip exclusion, and ZIP isolation."""

from __future__ import annotations

import io
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from web.api import preview_cache
from web.api.app import _MediaAwareGZipMiddleware
from web.api.auth import UserContext
from web.api.cache_headers import APICacheControlMiddleware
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
    app.add_middleware(APICacheControlMiddleware)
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

    orgs_mod._org_store = None
    set_base_clips_dir(str(tmp_path))
    preview.set_clips_dir(str(tmp_path))

    monkeypatch.setattr(iso_mod, "AUTH_ENABLED", True)
    monkeypatch.setattr(tg_mod, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth_mod, "AUTH_ENABLED", False)

    yield tmp_path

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


class TestMultiResPreviewAndCache:
    def test_allowlist_and_param_validation(self, preview_env: Path):
        arr = np.full((128, 128, 3), 120, dtype=np.uint8)
        _make_clip(preview_env / "org_a", "shot_val", arr)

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
            assert client.get("/api/preview/shot_val/input/0?max=600", headers={"X-Org-Id": "org_a"}).status_code == 400
            assert client.get("/api/preview/shot_val/input/0?max=0", headers={"X-Org-Id": "org_a"}).status_code == 400
            assert client.get("/api/preview/shot_val/input/0?fmt=gif", headers={"X-Org-Id": "org_a"}).status_code == 400
            assert (
                client.get("/api/preview/shot_val/input/0?rev=../bad", headers={"X-Org-Id": "org_a"}).status_code == 400
            )

    def test_max_edge_webp_default_jpg_fallback_and_width_alias(self, preview_env: Path):
        rng = np.random.default_rng(7)
        # Portrait 1080x1920 image to verify longest-edge scaling.
        arr = rng.integers(0, 255, size=(1920, 1080, 3), dtype=np.uint8)
        clip_root = _make_clip(preview_env / "org_a", "portrait", arr)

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
            # max=512 defaults to webp and scales 1080x1920 -> 288x512.
            r = client.get("/api/preview/portrait/input/0?max=512", headers={"X-Org-Id": "org_a"})
            assert r.status_code == 200
            assert r.headers["content-type"] == "image/webp"
            assert "private" in r.headers["cache-control"]
            assert "immutable" not in r.headers["cache-control"]
            dec = cv2.imdecode(np.frombuffer(r.content, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
            assert dec.shape[:2] == (512, 288)

            # fmt=jpg works and returns image/jpeg.
            rj = client.get("/api/preview/portrait/input/0?max=720&fmt=jpg", headers={"X-Org-Id": "org_a"})
            assert rj.status_code == 200
            assert rj.headers["content-type"] == "image/jpeg"
            decj = cv2.imdecode(np.frombuffer(rj.content, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
            assert decj.shape[:2] == (720, 405)

            # Legacy width alias maps 500 -> nearest allowlisted tier 512 (thumbnail location).
            rw = client.get("/api/preview/portrait/input/0?width=500", headers={"X-Org-Id": "org_a"})
            assert rw.status_code == 200
            assert rw.headers["content-type"] == "image/webp"
            assert list((clip_root / ".preview_cache" / "_thumbs" / "input").glob("*.webp"))

    def test_cache_hit_skips_decode_and_rev_invalidation_prunes_stale(self, preview_env: Path):
        from backend.project import compute_clip_preview_rev

        arr = np.full((800, 600, 3), 64, dtype=np.uint8)
        clip_root = _make_clip(preview_env / "org_a", "cached_clip", arr)
        rev1 = compute_clip_preview_rev(str(clip_root))
        assert rev1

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
            # First request populates thumbnail cache; matching rev returns private immutable.
            r1 = client.get(f"/api/preview/cached_clip/input/0?max=512&rev={rev1}", headers={"X-Org-Id": "org_a"})
            assert r1.status_code == 200
            assert r1.headers["cache-control"] == "private, max-age=31536000, immutable"
            thumbs_dir = clip_root / ".preview_cache" / "_thumbs" / "input"
            assert (thumbs_dir / f"{rev1}.webp").is_file()

            # Second request MUST be a disk cache hit without calling _render_frame_bytes.
            with patch("web.api.routes.preview._render_frame_bytes", side_effect=AssertionError("must hit cache")):
                r2 = client.get(f"/api/preview/cached_clip/input/0?max=512&rev={rev1}", headers={"X-Org-Id": "org_a"})
            assert r2.status_code == 200
            assert r2.content == r1.content

            # Update source frame (new color + bump mtime_ns) -> new rev & stale thumbnail pruned.
            arr2 = np.full((800, 600, 3), 200, dtype=np.uint8)
            frame_path = clip_root / "Frames" / "frame_000000.png"
            _write_png(frame_path, arr2)
            rev2 = compute_clip_preview_rev(str(clip_root))
            assert rev2 != rev1

            # Requesting with stale rev still returns fresh content (non-immutable).
            r3 = client.get(f"/api/preview/cached_clip/input/0?max=512&rev={rev1}", headers={"X-Org-Id": "org_a"})
            assert r3.status_code == 200
            assert r3.content != r1.content
            assert "immutable" not in r3.headers["cache-control"]
            assert not (thumbs_dir / f"{rev1}.webp").exists()
            assert (thumbs_dir / f"{rev2}.webp").is_file()

    def test_multires_cache_org_isolation_and_extract_thumbnail(self, preview_env: Path):
        from backend.project import compute_clip_preview_rev

        red = np.full((600, 600, 3), (0, 0, 255), dtype=np.uint8)
        green = np.full((600, 600, 3), (0, 255, 0), dtype=np.uint8)
        root_a = _make_clip(preview_env / "org_a", "same_clip", red)
        root_b = _make_clip(preview_env / "org_b", "same_clip", green)

        thumb_a = preview.generate_clip_thumbnail(str(root_a))
        assert thumb_a is not None
        assert Path(thumb_a).is_file()
        assert thumb_a.endswith(f".preview_cache/_thumbs/input/{compute_clip_preview_rev(str(root_a))}.webp")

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
            ra = client.get("/api/preview/same_clip/input/0?max=512", headers={"X-Org-Id": "org_a"})
            rb = client.get("/api/preview/same_clip/input/0?max=512", headers={"X-Org-Id": "org_b"})

        assert ra.status_code == 200 and rb.status_code == 200
        assert ra.content != rb.content
        assert (root_b / ".preview_cache" / "_thumbs" / "input").is_dir()

    def test_clip_schema_exposes_preview_rev(self, preview_env: Path):
        from backend.project import compute_clip_preview_rev
        from web.api.routes.clips import _clip_to_schema

        arr = np.full((64, 64, 3), 100, dtype=np.uint8)
        clip_root = _make_clip(preview_env / "org_a", "rev_clip", arr)

        class _State:
            value = "RAW"

        class _Asset:
            path = str(clip_root / "Frames")
            asset_type = "sequence"
            frame_count = 1

        class _Clip:
            name = "rev_clip"
            root_path = str(clip_root)
            state = _State()
            input_asset = _Asset()
            alpha_asset = None
            mask_asset = None
            has_outputs = False
            warnings: list[str] = []
            error_message = None
            folder_name = None
            project_name = "proj"

            def completed_frame_count(self):
                return 0

        schema = _clip_to_schema(_Clip())
        assert schema.preview_rev == compute_clip_preview_rev(str(clip_root))
        assert len(schema.preview_rev) == 12

    @pytest.mark.parametrize(
        ("names", "expected"),
        [
            (["a.exr", "b.EXR"], True),
            (["a.exr", "b.png"], False),
            (["a.png"], False),
            (["a.exr", "b.dpx"], False),
            (["a.exr", "b.bmp"], False),
            ([], False),
        ],
    )
    def test_clip_schema_linear_capable_only_for_exr_sequences(self, tmp_path: Path, names, expected):
        from web.api.routes.clips import _clip_to_schema

        frames = tmp_path / "Frames"
        frames.mkdir()
        for name in names:
            (frames / name).write_bytes(b"not a real image")

        class _State:
            value = "RAW"

        class _Asset:
            path = str(frames)
            asset_type = "sequence"
            frame_count = len(names)

        class _Clip:
            name = "linear_clip"
            root_path = str(tmp_path)
            state = _State()
            input_asset = _Asset()
            alpha_asset = None
            mask_asset = None
            has_outputs = False
            warnings: list[str] = []
            error_message = None
            folder_name = None
            project_name = None

            def completed_frame_count(self):
                return 0

        assert _clip_to_schema(_Clip()).linear_capable is expected


class TestReviewFixes:
    def test_preview_rev_memoized_and_invalidates_on_change(self, preview_env: Path):
        from backend.project import _PASS_REV_CACHE, compute_clip_preview_rev, invalidate_preview_rev

        arr = np.full((64, 64, 3), 80, dtype=np.uint8)
        clip_root = _make_clip(preview_env / "org_a", "memo_clip", arr)
        frames_dir = clip_root / "Frames"
        _PASS_REV_CACHE.clear()

        rev1 = compute_clip_preview_rev(str(clip_root))
        assert rev1
        # Warm hit avoids calling os.scandir.
        with patch("backend.project.os.scandir", side_effect=AssertionError("should use memoized rev")):
            assert compute_clip_preview_rev(str(clip_root)) == rev1

        # In-place overwrite of frame_000000.png invalidates via sample stat check.
        arr2 = np.full((64, 64, 3), 180, dtype=np.uint8)
        _write_png(frames_dir / "frame_000000.png", arr2)
        rev2 = compute_clip_preview_rev(str(clip_root))
        assert rev2 != rev1

        # Adding a new frame changes dir mtime_ns and updates rev.
        _write_png(frames_dir / "frame_000001.png", arr2)
        rev3 = compute_clip_preview_rev(str(clip_root))
        assert rev3 != rev2

        # Explicit invalidation evicts cached entries beneath clip_root.
        invalidate_preview_rev(str(clip_root))
        assert str(frames_dir.resolve()) not in _PASS_REV_CACHE

    def test_full_res_transcode_skips_disk_cache(self, preview_env: Path):
        arr = np.full((64, 64, 3), 90, dtype=np.uint8)
        clip_root = _make_clip(preview_env / "org_a", "full_nocache", arr)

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
            r = client.get("/api/preview/full_nocache/input/0?fmt=webp", headers={"X-Org-Id": "org_a"})
            assert r.status_code == 200
            assert r.headers["content-type"] == "image/webp"
            assert not (clip_root / ".preview_cache").exists()

    def test_source_change_changes_etag(self, preview_env: Path):
        arr1 = np.full((64, 64, 3), 50, dtype=np.uint8)
        clip_root = _make_clip(preview_env / "org_a", "etag_clip", arr1)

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
            r1 = client.get("/api/preview/etag_clip/input/0?max=512", headers={"X-Org-Id": "org_a"})
            assert r1.status_code == 200
            etag1 = r1.headers["etag"]

            arr2 = np.full((64, 64, 3), 220, dtype=np.uint8)
            _write_png(clip_root / "Frames" / "frame_000000.png", arr2)

            r2 = client.get(
                "/api/preview/etag_clip/input/0?max=512",
                headers={"X-Org-Id": "org_a", "If-None-Match": etag1},
            )
            assert r2.status_code == 200
            assert r2.headers["etag"] != etag1

    def test_download_slot_429_out_of_order_release_and_zip_skips_dirs(self, preview_env: Path):
        arr = np.full((16, 16, 3), 100, dtype=np.uint8)
        clip_root = _make_clip(preview_env / "org_a", "dl_clip", arr, fname="frame_0.png")
        (clip_root / "Frames" / "nested_empty_dir").mkdir()

        # Verify out-of-order release removes only the targeted slot.
        slots = preview._download_semaphore.local_slots
        slots.clear()
        s1 = preview._acquire_download_slot("anon_test")
        s2 = preview._acquire_download_slot("anon_test")
        assert len(slots["anon_test"]) == 2
        preview._release_download_slot("anon_test", s2)
        assert list(slots["anon_test"]) == [s1]
        preview._release_download_slot("anon_test", s1)
        assert "anon_test" not in slots

        class _Svc:
            def scan_clips(self, d):
                return _fake_scan(d)

        app = _make_app()
        client = TestClient(app)
        user = UserContext(user_id="u_lim", email="u@example.test", tier="member", org_ids=["org_a"])

        # Pre-fill 2 slots for "anonymous" (AUTH_ENABLED=False in fixture) -> 3rd gets 429 and cleans temp ZIP.
        h1 = preview._acquire_download_slot("anonymous")
        h2 = preview._acquire_download_slot("anonymous")
        try:
            with (
                patch("web.api.routes.preview.get_service", return_value=_Svc()),
                patch("web.api.org_isolation.get_current_user", return_value=user),
                patch("web.api.org_isolation.get_org_store") as mock_store,
            ):
                mock_store.return_value.is_member.return_value = True
                r429 = client.get("/api/preview/dl_clip/input/download", headers={"X-Org-Id": "org_a"})
            assert r429.status_code == 429
            dl_root = Path(preview._cache_dir) / "downloads"
            assert list(dl_root.rglob("*.zip")) == []
        finally:
            preview._release_download_slot("anonymous", h1)
            preview._release_download_slot("anonymous", h2)

        # Verify directory entries are excluded from the downloaded ZIP.
        with (
            patch("web.api.routes.preview.get_service", return_value=_Svc()),
            patch("web.api.org_isolation.get_current_user", return_value=user),
            patch("web.api.org_isolation.get_org_store") as mock_store,
        ):
            mock_store.return_value.is_member.return_value = True
            rz = client.get("/api/preview/dl_clip/input/download", headers={"X-Org-Id": "org_a"})
        assert rz.status_code == 200
        assert zipfile.ZipFile(io.BytesIO(rz.content)).namelist() == ["input/frame_0.png"]

    def test_encode_progress_bounded_on_errors(self):
        preview._encode_progress.clear()
        preview._encode_progress_ts.clear()
        for i in range(preview._MAX_ENCODE_PROGRESS_ENTRIES + 20):
            preview._set_encode_progress(f"err_{i}", {"status": "error", "detail": "boom"})
        assert len(preview._encode_progress) <= preview._MAX_ENCODE_PROGRESS_ENTRIES
        assert len(preview._encode_progress_ts) == len(preview._encode_progress)
        preview._encode_progress.clear()
        preview._encode_progress_ts.clear()

    def test_compute_etag_race_returns_404(self, preview_env: Path):
        arr = np.full((16, 16, 3), 100, dtype=np.uint8)
        _make_clip(preview_env / "org_a", "race_clip", arr)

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
            patch("web.api.routes.preview._compute_etag", side_effect=FileNotFoundError("vanished")),
        ):
            mock_store.return_value.is_member.return_value = True
            r = client.get("/api/preview/race_clip/input/0", headers={"X-Org-Id": "org_a"})
        assert r.status_code == 404


class TestSixteenBitFrames:
    """16-bit PNG frames (e.g. extracted from 10-bit ProRes) must not preview as white."""

    @pytest.mark.parametrize("fmt", ["webp", "jpg", "png"])
    @pytest.mark.parametrize("max_edge", [None, 128])
    def test_16bit_color_frame_keeps_its_brightness(self, tmp_path: Path, fmt, max_edge):
        from web.api.routes.preview import _render_frame_bytes

        arr = np.zeros((96, 192, 3), dtype=np.uint16)
        arr[:, :64] = 10000  # dark
        arr[:, 64:128] = 32768  # mid
        arr[:, 128:] = 65535  # white
        path = tmp_path / "f.png"
        assert cv2.imwrite(str(path), arr)
        out = cv2.imdecode(
            np.frombuffer(_render_frame_bytes(str(path), "input", max_edge, fmt), np.uint8), cv2.IMREAD_UNCHANGED
        )
        assert out.dtype == np.uint8
        w = out.shape[1]
        dark, mid, white = (float(out[:, int(w * x)].mean()) for x in (1 / 6, 0.5, 5 / 6))
        assert abs(dark - 10000 / 257) < 6 and abs(mid - 32768 / 257) < 6 and white > 249

    def test_16bit_matte_is_not_binarised(self, tmp_path: Path):
        from web.api.routes.preview import _render_frame_bytes

        matte = np.tile(np.linspace(0, 65535, 256, dtype=np.uint16), (32, 1))
        path = tmp_path / "m.png"
        assert cv2.imwrite(str(path), matte)
        out = cv2.imdecode(
            np.frombuffer(_render_frame_bytes(str(path), "matte", None, "png"), np.uint8), cv2.IMREAD_UNCHANGED
        )
        assert out.dtype == np.uint8 and out[0, 0] == 0 and out[0, -1] == 255
        assert abs(int(out[0, 128]) - 128) <= 2

    def test_display_conversion(self):
        from web.api.routes.preview import _to_display_uint8

        a = np.array([0, 257, 32896, 65535], dtype=np.uint16)
        assert _to_display_uint8(a).tolist() == [0, 1, 128, 255]
        f = np.array([0.5], dtype=np.float32)
        assert _to_display_uint8(f) is f


@pytest.fixture
def video_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A clip with one frame, a fake ffmpeg, and a hook run right after each video response is built."""
    monkeypatch.setattr("web.api.tier_guard.AUTH_ENABLED", False)
    monkeypatch.setattr("web.api.org_isolation.AUTH_ENABLED", False)
    _make_clip(tmp_path, "shot", np.zeros((16, 16, 3), np.uint8))
    clip_root = tmp_path / "proj" / "clips" / "shot"
    monkeypatch.setattr(preview, "_clips_dir", "")
    monkeypatch.setattr(preview, "_cache_dir", "")
    preview.set_clips_dir(str(tmp_path))
    monkeypatch.setattr(preview, "resolve_clips_dir", lambda _request: str(tmp_path))
    monkeypatch.setattr(preview, "_find_clip_root", lambda *_a: str(clip_root))
    monkeypatch.setattr(preview, "_ffmpeg_available", lambda: True)
    monkeypatch.setattr(preview.media_sandbox, "image_size", lambda _path: (16, 16))

    def _ffmpeg(cmd, read, write, timeout=300):
        Path(cmd[-1]).write_bytes(b"0123456789")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(preview.media_sandbox, "run_ffmpeg", _ffmpeg)
    served = []
    real = preview._serve_video_file

    def _serve_then_clear(*args):
        response = real(*args)
        # Another thread, as in production: the local encode lock is re-entrant.
        with ThreadPoolExecutor(1) as pool:
            served.append(pool.submit(preview_cache.clear_preview_cache, str(tmp_path)).result())
        # The lock is released by now in a real clear that lands later: unlink regardless.
        Path(args[1]).unlink(missing_ok=True)
        return response

    monkeypatch.setattr(preview, "_serve_video_file", _serve_then_clear)
    return TestClient(_make_app()), served


@pytest.mark.parametrize(
    ("headers", "status", "body"), [({}, 200, b"0123456789"), ({"Range": "bytes=2-4"}, 206, b"234")]
)
def test_video_survives_clear_during_encode(video_env, headers, status, body):
    client, served = video_env

    response = client.get("/api/preview/shot/input/video", headers=headers)

    assert (response.status_code, response.content) == (status, body)
    # The clear ran while the encode lock was still held.
    assert served[0].cleared_removed == 0
