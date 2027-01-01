"""One list of frame formats for upload, counting, price and keying (CKC-111)."""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi import HTTPException, UploadFile

from backend import ffmpeg_tools, v2_engine
from backend.clip_state import ClipAsset, ClipState, scan_clips_dir
from backend.frame_numbers import FRAME_EXTS, unsupported_images
from backend.project import is_image_file
from corridorkey.video_io import frame_paths
from web.api import gpu_sandbox_worker
from web.api.node_file_names import node_file_aliases
from web.api.routes import clips as clips_routes
from web.api.routes import upload as upload_routes

REFUSED = [".tif", ".tiff", ".bmp", ".dpx"]


def _zip(names: list[str], data: bytes = b"x") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name in names:
            archive.writestr(name, data)
    return buf.getvalue()


def _png() -> bytes:
    return cv2.imencode(".png", np.zeros((4, 5), np.uint8))[1].tobytes()


def _file(name: str, data: bytes = b"x") -> UploadFile:
    return UploadFile(filename=name, file=io.BytesIO(data))


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_routes, "check_storage_quota", lambda request: None)
    monkeypatch.setattr(upload_routes, "finish_upload", lambda request: None)
    # These tests have no request to read the org from.
    monkeypatch.setattr(upload_routes, "resolve_org_id", lambda request: None, raising=False)
    root = tmp_path / "uploads"
    root.mkdir()
    monkeypatch.setattr(upload_routes, "resolve_clips_dir", lambda request: str(root))
    monkeypatch.setattr(upload_routes, "get_service", lambda: SimpleNamespace(scan_clips=scan_clips_dir))
    monkeypatch.setattr(upload_routes._clips_mod, "_clip_to_schema", lambda clip, **_: clip.name)
    return root


def _refusal(coroutine) -> str:
    with pytest.raises(HTTPException) as caught:
        asyncio.run(coroutine)
    assert caught.value.status_code == 400
    for ext in FRAME_EXTS:
        assert ext in caught.value.detail
    return caught.value.detail


@pytest.mark.parametrize("ext", REFUSED)
def test_refused_formats_are_not_frames(ext):
    assert not is_image_file("frame" + ext.upper())


@pytest.mark.parametrize("ext", REFUSED)
def test_image_upload_refuses_and_names_the_file(uploads, ext):
    detail = _refusal(upload_routes.upload_images(None, [_file("a.png"), _file("shot" + ext)]))
    assert "shot" + ext in detail
    assert not list(uploads.iterdir())


@pytest.mark.parametrize("names", [["a.png", "b.tif", "c.dpx"], ["b.tif", "c.dpx"], ["seq/a.png", "seq/b.tif"]])
def test_frame_zip_with_unsupported_files_is_refused_by_name(uploads, names):
    detail = _refusal(upload_routes.upload_frames(_file("f.zip", _zip(names)), None))
    assert "b.tif" in detail
    assert not list(uploads.iterdir())


def test_mask_zip_with_unsupported_files_is_refused(uploads, monkeypatch):
    clip = SimpleNamespace(name="shot", root_path=str(uploads / "shot"))
    monkeypatch.setattr(upload_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda d: [clip]))
    detail = _refusal(upload_routes.upload_videomama_mask("shot", _file("m.zip", _zip(["a.png", "b.bmp"])), None))
    assert "b.bmp" in detail
    assert not (uploads / "shot").exists()


def test_uploads_ignore_hidden_files_and_sidecars(uploads):
    litter = [".DS_Store", "Thumbs.db", "._0001.png", "__MACOSX/._0001.tif"]
    result = asyncio.run(upload_routes.upload_frames(_file("f.zip", _zip(["0001.png", *litter])), None))
    assert result["frame_count"] == 1
    result = asyncio.run(upload_routes.upload_images(None, [_file("0001.png"), _file(".DS_Store"), _file("Thumbs.db")]))
    assert result["frame_count"] == 1


def test_zip_made_by_macos_from_a_folder(uploads):
    names = ["seq/0001.png", "seq/0002.png", "__MACOSX/seq/._0001.png", "__MACOSX/._seq.png"]
    result = asyncio.run(upload_routes.upload_frames(_file("f.zip", _zip(names)), None))
    assert result["frame_count"] == 2


@pytest.mark.parametrize(
    "names",
    [
        ["a/b/0001.png", "a/b/0002.png"],
        ["seq/0001.png", "seq/0002.png", "docs/readme.txt"],
        ["0001.png", "0002.png", "docs/readme.txt", ".hidden/0003.png", "x/__MACOSX/0004.png"],
    ],
)
def test_frame_zip_uses_the_only_folder_with_frames(uploads, names):
    result = asyncio.run(upload_routes.upload_frames(_file("f.zip", _zip(names)), None))
    assert result["frame_count"] == 2
    (frames,) = uploads.glob("*/clips/*/Frames")
    assert sorted(p.name for p in frames.iterdir()) == ["0001.png", "0002.png"]


@pytest.mark.parametrize("names", [["readme.txt"], ["docs/readme.txt", ".hidden/0001.png"]])
def test_frame_zip_without_frames_is_refused(uploads, names):
    assert "No image files found" in _refusal(upload_routes.upload_frames(_file("f.zip", _zip(names)), None))
    assert not list(uploads.iterdir())


@pytest.mark.parametrize(
    "names, listed",
    [
        (["0001.png", "seq/0002.png"], "the top folder, seq."),
        (["a/seq/0001.png", "b/seq/0001.png"], "a/seq, b/seq."),
        ([f"{i}/0001.png" for i in range(7)], "0, 1, 2, 3, 4 and 2 more."),
    ],
)
def test_frame_zip_with_frames_in_several_folders_is_refused(uploads, names, listed):
    with pytest.raises(HTTPException) as caught:
        asyncio.run(upload_routes.upload_frames(_file("f.zip", _zip(names)), None))
    assert caught.value.status_code == 400
    assert listed in caught.value.detail and "one folder" in caught.value.detail
    assert not list(uploads.iterdir())


def test_mask_zip_with_frames_in_several_folders_is_refused(uploads, monkeypatch):
    clip = SimpleNamespace(name="shot", root_path=str(uploads / "shot"))
    monkeypatch.setattr(upload_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda d: [clip]))
    archive = _file("m.zip", _zip(["0001.png", "seq/0002.png"]))
    with pytest.raises(HTTPException, match="the top folder, seq") as caught:
        asyncio.run(upload_routes.upload_videomama_mask("shot", archive, None))
    assert caught.value.status_code == 400
    assert not (uploads / "shot").exists()


def test_mixed_folder_counts_the_same_everywhere(tmp_path):
    frames = tmp_path / "Frames"
    frames.mkdir()
    good = ["a_1.png", "a_2.jpg"]
    for name in good + ["a_3.tif", "a_4.bmp", "a_5.dpx"]:
        cv2.imwrite(str(frames / name), np.zeros((4, 4, 3), np.uint8)) if name in good else (frames / name).touch()
    asset = ClipAsset(str(frames), "sequence")
    assert asset.frame_count == 2
    assert asset.get_frame_files() == good
    assert v2_engine._source_frames(frames, None, tmp_path / "staged") == [1, 2]
    assert sorted(Path(p).name for p in frame_paths(frames)) == good
    aliases = node_file_aliases(sorted(p.name for p in frames.iterdir()))
    assert [real for alias, real in aliases.items() if is_image_file(alias)] == good


def test_sandbox_validation_and_stitch_count_use_the_same_list(tmp_path, monkeypatch):
    frames = tmp_path / "Frames"
    frames.mkdir()
    for name in ["0.png", "1.png", "2.tif"]:
        (frames / name).write_bytes(_png())
    seen = []
    monkeypatch.setattr("web.api.media_validate.image_size", lambda path, limits: seen.append(Path(path).name))
    clip = SimpleNamespace(
        root_path=str(tmp_path), input_asset=SimpleNamespace(asset_type="sequence", path=str(frames))
    )
    gpu_sandbox_worker.validate_inputs(clip, {})
    assert sorted(seen) == ["0.png", "1.png"]

    proc = SimpleNamespace(stderr=["frame=    1"], wait=lambda timeout: None, returncode=0)
    monkeypatch.setattr(ffmpeg_tools, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(ffmpeg_tools.subprocess, "Popen", lambda cmd, **kwargs: proc)
    (frames / "3.bmp").touch()
    totals = []
    ffmpeg_tools.stitch_video(str(frames), str(tmp_path / "out.mp4"), on_progress=lambda n, total: totals.append(total))
    assert totals == [2]


def test_unsupported_list_never_overlaps_frames():
    assert unsupported_images(["a" + ext for ext in FRAME_EXTS]) == []


def test_old_clip_with_only_unsupported_frames_opens_and_says_why(tmp_path):
    frames = tmp_path / "shot" / "Frames"
    frames.mkdir(parents=True)
    (frames / "0001.dpx").touch()
    (clip,) = scan_clips_dir(str(tmp_path))
    assert clip.state == ClipState.ERROR
    assert ".dpx frames can't be keyed" in clip.error_message
    schema = clips_routes._clip_to_schema(clip)
    assert schema.frame_count == 0 and schema.error_message == clip.error_message


@pytest.mark.parametrize("ext", REFUSED)
def test_alpha_hint_refuses_unsupported_types(tmp_path, monkeypatch, ext):
    monkeypatch.setattr(clips_routes, "_find_clip", lambda request, name: SimpleNamespace(root_path=str(tmp_path)))
    with pytest.raises(HTTPException) as caught:
        clips_routes.upload_alpha_hint("shot", None, _file("hint" + ext))
    assert caught.value.status_code == 400 and ".exr" in caught.value.detail


def test_alpha_zip_ignores_litter_and_names_bad_files(tmp_path):
    with zipfile.ZipFile(io.BytesIO(_zip(["0.png", ".DS_Store", "Thumbs.db"]))) as archive:
        assert len(clips_routes._extract_alpha_zip(archive, str(tmp_path / "ok"))) == 1
    with zipfile.ZipFile(io.BytesIO(_zip(["0.png", "1.tif"]))) as archive:
        with pytest.raises(HTTPException, match="1.tif"):
            clips_routes._extract_alpha_zip(archive, str(tmp_path / "bad"))
