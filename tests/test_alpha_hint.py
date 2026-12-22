import asyncio
import io
import os
import zipfile
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

from web.api.routes import clips as clips_routes
from web.api.schemas import InferenceParamsSchema


def _png_bytes(ext=".png"):
    dtype = np.float32 if ext == ".exr" else np.uint8
    ok, encoded = cv2.imencode(ext, np.full((4, 5), 0.5 if dtype == np.float32 else 128, dtype=dtype))
    assert ok
    return encoded.tobytes()


def _request():
    return SimpleNamespace()


def _wire_clip(monkeypatch, root):
    clip = SimpleNamespace(name="shot", root_path=str(root))
    monkeypatch.setattr(clips_routes, "resolve_clips_dir", lambda _request: str(root.parent))
    monkeypatch.setattr(clips_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _path: [clip]))
    return clip


def _upload(monkeypatch, root, filename, data):
    _wire_clip(monkeypatch, root)
    return asyncio.run(
        clips_routes.upload_alpha_hint("shot", _request(), UploadFile(filename=filename, file=io.BytesIO(data)))
    )


@pytest.mark.parametrize("ext", [".png", ".jpg", ".tiff", ".exr"])
def test_alpha_hint_image_upload_types(tmp_path, monkeypatch, ext):
    root = tmp_path / "shot"
    root.mkdir()
    result = _upload(monkeypatch, root, "hint" + ext, _png_bytes(ext))
    assert result.present and result.kind == "image" and result.frames == 1
    assert cv2.imread(str(root / "AlphaHint" / "000000.png"), cv2.IMREAD_GRAYSCALE).shape == (4, 5)


def test_alpha_hint_zip_upload_and_zip_slip_rejection(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("frames/0001.png", _png_bytes())
        archive.writestr("frames/0002.png", _png_bytes())
    result = _upload(monkeypatch, root, "hints.zip", buf.getvalue())
    assert result.kind == "sequence" and result.frames == 2

    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("../outside.png", _png_bytes())
    with pytest.raises(HTTPException, match="Unsafe path"):
        _upload(monkeypatch, root, "bad.zip", bad.getvalue())
    assert not (tmp_path / "outside.png").exists()


def test_alpha_hint_rejects_bad_content_and_oversize(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    with pytest.raises(HTTPException, match="does not match"):
        _upload(monkeypatch, root, "bad.png", b"not an image")
    monkeypatch.setattr("web.api.routes.upload._MAX_UPLOAD_BYTES", 4)
    with pytest.raises(HTTPException) as error:
        _upload(monkeypatch, root, "big.png", _png_bytes())
    assert error.value.status_code == 413


def test_alpha_hint_video_probe_and_extract(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    monkeypatch.setattr("backend.ffmpeg_tools.probe_video", lambda _path: {"width": 5, "height": 4, "fps": 24})

    def extract(_source, destination):
        os.makedirs(destination)
        with open(os.path.join(destination, "frame.png"), "wb") as stream:
            stream.write(_png_bytes())

    monkeypatch.setattr("backend.ffmpeg_tools.extract_frames", extract)
    result = _upload(monkeypatch, root, "hint.mp4", b"test video bytes")
    assert result.kind == "sequence" and result.frames == 1

    monkeypatch.setattr("backend.ffmpeg_tools.probe_video", lambda _path: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(HTTPException, match="Invalid alpha hint video"):
        _upload(monkeypatch, root, "bad.mov", b"not video")


def test_alpha_hint_delete_preview_and_org_scoping(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    _upload(monkeypatch, root, "hint.png", _png_bytes())
    _wire_clip(monkeypatch, root)
    preview = clips_routes.preview_alpha_hint("shot", _request(), frame=0)
    assert preview.media_type == "image/png" and preview.body.startswith(b"\x89PNG")
    response = clips_routes.delete_alpha_hint("shot", _request())
    assert response.status_code == 204 and not (root / "AlphaHint").exists()
    monkeypatch.setattr(clips_routes, "resolve_clips_dir", lambda _request: str(tmp_path / "other-org"))
    monkeypatch.setattr(clips_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _path: []))
    with pytest.raises(HTTPException) as denied:
        clips_routes.get_alpha_hint("shot", _request())
    assert denied.value.status_code == 404


def test_alpha_hint_param_validation_defaults_and_missing_hint_422():
    assert InferenceParamsSchema().alpha_hint is None
    from web.api.routes.jobs import _validate_alpha_hint_for_clip

    with pytest.raises(HTTPException) as error:
        _validate_alpha_hint_for_clip(
            "shot", "/missing/clip", InferenceParamsSchema(alpha_hint={"enabled": True}), 10, None
        )
    assert error.value.status_code == 422


def test_remote_inference_download_includes_hint_and_counts_size(monkeypatch, tmp_path):
    from web.node.agent import NodeAgent
    from web.node.file_transfer import TransferStats

    agent = object.__new__(NodeAgent)
    agent._is_cancelled = lambda _job_id: False
    calls = []

    class FakeTransfer:
        def download_pass(self, clip_name, pass_name, clip_dir, frame_range=None, is_cancelled=None):
            calls.append((clip_name, pass_name, frame_range, clip_dir))
            return 1, TransferStats(bytes_transferred=8 if pass_name == "alpha" else 10, elapsed_seconds=0.01)

    agent.file_transfer = FakeTransfer()
    monkeypatch.setattr("web.node.config.TEMP_DIR", str(tmp_path))
    base, stats = agent._download_job_files(
        {"clip_name": "shot", "job_type": "inference", "id": "job", "params": {"frame_range": [2, 4]}}
    )
    assert {call[1] for call in calls} == {"input", "alpha"}
    assert next(call for call in calls if call[1] == "alpha")[2] is None
    assert stats.bytes_transferred == 18
    assert os.path.isdir(base)

    monkeypatch.setenv("CK_MAX_NODE_INPUT_BYTES", "12")
    with pytest.raises(RuntimeError, match="including alpha hints"):
        agent._download_job_files({"clip_name": "shot", "job_type": "inference", "id": "job2", "params": {}})
    import shutil

    shutil.rmtree(base, ignore_errors=True)


def test_runtime_alpha_hint_parameter_mapping(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from backend.v2_engine import _alpha_hint_runtime

    hint_dir = tmp_path / "AlphaHint"
    hint_dir.mkdir()
    single = hint_dir / "000000.png"
    single.write_bytes(_png_bytes())
    params = SimpleNamespace(alpha_hint={"enabled": True, "strength": 0.7, "internal_strength": 0.4, "carry": False})
    initial, video, quality, carry_quality, carry = _alpha_hint_runtime(params, hint_dir, tmp_path)
    assert initial == str(single) and video is None
    assert (quality, carry_quality, carry) == (0.7, 0.4, False)
    (hint_dir / "000001.png").write_bytes(_png_bytes())

    def fake_stitch(_frame_dir, video_path, **_kwargs):
        with open(video_path, "wb") as stream:
            stream.write(b"video")

    monkeypatch.setattr("backend.ffmpeg_tools.stitch_video", fake_stitch)
    initial, video, *_ = _alpha_hint_runtime(params, hint_dir, tmp_path)
    assert initial is None and video and os.path.isfile(video)


def test_sequence_hint_uses_inclusive_source_range_locally(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from backend.v2_engine import _alpha_hint_runtime

    hint_dir = tmp_path / "AlphaHint"
    hint_dir.mkdir()
    for i in range(4):
        ok, encoded = cv2.imencode(".png", np.full((4, 5), i * 40, dtype=np.uint8))
        assert ok
        (hint_dir / f"{i:06d}.png").write_bytes(encoded.tobytes())
    (hint_dir / ".alpha_hint.json").write_text('{"kind":"sequence"}', encoding="utf-8")
    observed = {}

    def fake_stitch(frame_dir, video_path, **_kwargs):
        frame_paths = sorted(__import__("pathlib").Path(frame_dir).glob("*.png"))
        observed["values"] = [int(cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)[0, 0]) for path in frame_paths]
        with open(video_path, "wb") as stream:
            stream.write(b"video")

    monkeypatch.setattr("backend.ffmpeg_tools.stitch_video", fake_stitch)
    params = SimpleNamespace(alpha_hint={"enabled": True, "strength": 0.8})
    initial, video, quality, *_ = _alpha_hint_runtime(params, hint_dir, tmp_path, (1, 2), 2)
    assert initial is None and video and quality == 0.8
    assert observed["values"] == [40, 80]


def test_local_sequence_hint_range_preserves_nonzero_input_numbering(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from backend import v2_engine

    source = tmp_path / "source"
    hint_dir = tmp_path / "AlphaHint"
    scratch = tmp_path / "scratch"
    source.mkdir()
    hint_dir.mkdir()
    scratch.mkdir()
    for i in range(4):
        image = np.full((4, 5, 3), i, dtype=np.uint8)
        assert cv2.imwrite(str(source / f"plate_{1001 + i}.png"), image)
        assert cv2.imwrite(str(hint_dir / f"{i:06d}.png"), np.full((4, 5), i * 40, dtype=np.uint8))
    (hint_dir / ".alpha_hint.json").write_text('{"kind":"sequence"}', encoding="utf-8")
    params = SimpleNamespace(
        input_is_linear=False,
        despill_strength=1.0,
        time_awareness="auto",
        linear_brightness=1.0,
        linear_contrast=1.0,
        linear_contrast_pivot=0.18,
        exr_depth="half",
        alpha_hint={"enabled": True, "strength": 0.95, "internal_strength": 0.9, "carry": True},
        alpha_hint_path=str(hint_dir),
        alpha_hint_frame_range=(1, 2),
    )
    seen = {}

    def fake_stitch(frame_dir, video_path, **_kwargs):
        seen["hints"] = [
            int(cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)[0, 0])
            for path in sorted(__import__("pathlib").Path(frame_dir).glob("*.png"))
        ]
        with open(video_path, "wb") as stream:
            stream.write(b"video")

    monkeypatch.setattr("backend.ffmpeg_tools.stitch_video", fake_stitch)
    monkeypatch.setattr(v2_engine, "_configure_vram", lambda *_args: None)
    monkeypatch.setattr(v2_engine, "_v2_run_inference", lambda *_args, **_kwargs: None)
    result = v2_engine.run_clip_inference(
        object(),
        source,
        scratch,
        params=params,
        output_config=SimpleNamespace(enabled_outputs={"fg"}, fg_format="exr"),
        clip_name="plate",
        frame_range=(1, 2),
    )
    assert result == [1002, 1003]
    assert seen["hints"] == [40, 80]
