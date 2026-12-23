"""Tests for ClipEntry.available_output_passes and ClipSchema.available_outputs."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.clip_state import ClipEntry, ClipState
from web.api.org_isolation import set_base_clips_dir
from web.api.routes import clips as clips_routes


def _write_png(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((8, 8, 3), 120, dtype=np.uint8)
    ok, buf = cv2.imencode(".png", arr)
    assert ok
    path.write_bytes(buf.tobytes())


def _make_clip_entry(root: Path, name: str = "shot") -> ClipEntry:
    _write_png(root / "Frames" / "frame_000000.png")
    entry = ClipEntry(name=name, root_path=str(root), state=ClipState.COMPLETE)
    entry.find_assets()
    return entry


class TestAvailableOutputPasses:
    def test_no_output_dir(self, tmp_path: Path):
        entry = _make_clip_entry(tmp_path / "shot")
        assert entry.available_output_passes() == []

    def test_ignores_empty_dirs_dotfiles_non_images_and_subdirs(self, tmp_path: Path):
        clip_root = tmp_path / "shot"
        out = clip_root / "Output"
        (out / "FG").mkdir(parents=True)
        (out / "Matte").mkdir(parents=True)
        (out / "Matte" / ".corridorkey_manifest.json").write_text("{}", encoding="utf-8")
        (out / "Matte" / "._frame_000000.png").write_bytes(b"appledouble")
        (out / "Comp").mkdir(parents=True)
        (out / "Comp" / "notes.txt").write_text("not an image", encoding="utf-8")
        (out / "Processed" / "subdir.png").mkdir(parents=True)

        entry = _make_clip_entry(clip_root)
        assert entry.available_output_passes() == []

    def test_subset_ignores_empty_and_dotfile_siblings(self, tmp_path: Path):
        clip_root = tmp_path / "shot"
        out = clip_root / "Output"
        (out / "FG").mkdir(parents=True)
        (out / "Matte").mkdir(parents=True)
        (out / "Matte" / ".corridorkey_manifest.json").write_text("{}", encoding="utf-8")
        _write_png(out / "Comp" / "frame_000000.png")
        (out / "Processed").mkdir(parents=True)
        (out / "Processed" / "frame_000000.exr").write_bytes(b"exr")

        entry = _make_clip_entry(clip_root)
        assert entry.available_output_passes() == ["comp", "processed"]

    def test_canonical_order_for_all_four_passes(self, tmp_path: Path):
        clip_root = tmp_path / "shot"
        out = clip_root / "Output"
        for subdir, ext in [("Processed", ".exr"), ("Comp", ".png"), ("Matte", ".exr"), ("FG", ".exr")]:
            (out / subdir).mkdir(parents=True)
            (out / subdir / f"frame_000000{ext}").write_bytes(b"data")

        entry = _make_clip_entry(clip_root)
        assert entry.available_output_passes() == ["fg", "matte", "comp", "processed"]


class TestClipSchemaAndRoutes:
    def test_clip_to_schema_populates_available_outputs_and_syncs_has_outputs(self, tmp_path: Path):
        clip_root = tmp_path / "dino"
        _write_png(clip_root / "Output" / "Comp" / "frame_000000.png")
        (clip_root / "Output" / "Processed").mkdir(parents=True)
        (clip_root / "Output" / "Processed" / "frame_000000.exr").write_bytes(b"exr")
        (clip_root / "Output" / "FG").mkdir(parents=True)
        (clip_root / "Output" / "FG" / ".corridorkey_manifest.json").write_text("{}", encoding="utf-8")

        entry = _make_clip_entry(clip_root, name="dino")
        schema = clips_routes._clip_to_schema(entry)
        assert schema.available_outputs == ["comp", "processed"]
        assert schema.has_outputs is True

    def test_clip_to_schema_has_outputs_false_when_only_dotfiles(self, tmp_path: Path):
        clip_root = tmp_path / "dotonly"
        (clip_root / "Output" / "FG").mkdir(parents=True)
        (clip_root / "Output" / "FG" / ".corridorkey_manifest.json").write_text("{}", encoding="utf-8")

        entry = _make_clip_entry(clip_root, name="dotonly")
        schema = clips_routes._clip_to_schema(entry)
        assert schema.available_outputs == []
        assert schema.has_outputs is False

    def test_clip_to_schema_backward_compatible_with_stub(self, tmp_path: Path):
        clip_root = tmp_path / "stub"
        _write_png(clip_root / "Frames" / "frame_000000.png")

        class _State:
            value = "COMPLETE"

        class _Asset:
            path = str(clip_root / "Frames")
            asset_type = "sequence"
            frame_count = 1

        class _StubClip:
            name = "stub"
            root_path = str(clip_root)
            state = _State()
            input_asset = _Asset()
            alpha_asset = None
            mask_asset = None
            has_outputs = True
            warnings: list[str] = []
            error_message = None
            folder_name = None
            project_name = None

            def completed_frame_count(self):
                return 1

        schema = clips_routes._clip_to_schema(_StubClip())
        assert schema.available_outputs == []
        assert schema.has_outputs is True

    def test_list_and_get_clip_endpoints_include_available_outputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import web.api.auth as auth_mod
        import web.api.org_isolation as iso_mod
        import web.api.tier_guard as tg_mod

        set_base_clips_dir(str(tmp_path))
        clips_routes.set_clips_dir(str(tmp_path))
        monkeypatch.setattr(iso_mod, "AUTH_ENABLED", False)
        monkeypatch.setattr(tg_mod, "AUTH_ENABLED", False)
        monkeypatch.setattr(auth_mod, "AUTH_ENABLED", False)

        clip_root = tmp_path / "dino"
        _write_png(clip_root / "Output" / "Comp" / "frame_000000.png")
        (clip_root / "Output" / "Processed").mkdir(parents=True)
        (clip_root / "Output" / "Processed" / "frame_000000.exr").write_bytes(b"exr")
        (clip_root / "Output" / "Matte").mkdir(parents=True)
        (clip_root / "Output" / "Matte" / ".corridorkey_manifest.json").write_text("{}", encoding="utf-8")
        entry = _make_clip_entry(clip_root, name="dino")

        class _FakeService:
            def scan_clips(self, _clips_dir: str):
                return [entry]

        app = FastAPI()
        app.include_router(clips_routes.router)
        client = TestClient(app)

        with patch("web.api.routes.clips.get_service", return_value=_FakeService()):
            list_res = client.get("/api/clips")
            get_res = client.get("/api/clips/dino")

        assert list_res.status_code == 200
        assert get_res.status_code == 200
        assert list_res.json()["clips"][0]["available_outputs"] == ["comp", "processed"]
        assert get_res.json()["available_outputs"] == ["comp", "processed"]
