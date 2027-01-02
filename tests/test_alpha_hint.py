import io
import os
import stat
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

from web.api.routes import clips as clips_routes
from web.api.routes import preview as preview_routes
from web.api.schemas import InferenceParamsSchema


def _png_bytes(ext=".png"):
    dtype = np.float32 if ext == ".exr" else np.uint8
    ok, encoded = cv2.imencode(ext, np.full((4, 5), 0.5 if dtype == np.float32 else 128, dtype=dtype))
    assert ok
    return encoded.tobytes()


def _request():
    return SimpleNamespace(headers={})


def _wire_clip(monkeypatch, root):
    clip = SimpleNamespace(name="shot", root_path=str(root))
    monkeypatch.setattr(clips_routes, "resolve_clips_dir", lambda _request: str(root.parent))
    monkeypatch.setattr(clips_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _path: [clip]))
    return clip


def _upload(monkeypatch, root, filename, data):
    _wire_clip(monkeypatch, root)
    return clips_routes.upload_alpha_hint("shot", _request(), UploadFile(filename=filename, file=io.BytesIO(data)))


@pytest.mark.parametrize("ext", [".png", ".jpg", ".jpeg", ".exr"])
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

    bad_link = io.BytesIO()
    link_info = zipfile.ZipInfo("linked.png")
    link_info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(bad_link, "w") as archive:
        archive.writestr(link_info, "../../outside.png")
    with pytest.raises(HTTPException, match="Symlinks"):
        _upload(monkeypatch, root, "link.zip", bad_link.getvalue())

    nonimage = io.BytesIO()
    with zipfile.ZipFile(nonimage, "w") as archive:
        archive.writestr("readme.txt", b"not an image")
    with pytest.raises(HTTPException, match="image files only"):
        _upload(monkeypatch, root, "not-images.zip", nonimage.getvalue())


def test_zip_stream_limit_uses_actual_bytes_not_spoofed_header(tmp_path, monkeypatch):
    class Info:
        filename = "frame.png"
        external_attr = 0
        file_size = 1

        @staticmethod
        def is_dir():
            return False

    class FakeArchive:
        @staticmethod
        def infolist():
            return [Info()]

        @staticmethod
        def open(_info, _mode):
            return io.BytesIO(b"decompressed data is larger than one byte")

    monkeypatch.setattr(clips_routes, "_MAX_ZIP_UNCOMPRESSED", 12)
    with pytest.raises(HTTPException) as error:
        clips_routes._extract_alpha_zip(FakeArchive(), str(tmp_path / "frames"))
    assert error.value.status_code == 413


def test_corrupt_zip_deflate_is_a_400(tmp_path):
    import zlib

    class Info:
        filename = "frame.png"
        external_attr = 0

        @staticmethod
        def is_dir():
            return False

    class BrokenStream:
        def read(self, _size):
            raise zlib.error("invalid deflate stream")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeArchive:
        @staticmethod
        def infolist():
            return [Info()]

        @staticmethod
        def open(_info, _mode):
            return BrokenStream()

    with pytest.raises(HTTPException) as error:
        clips_routes._extract_alpha_zip(FakeArchive(), str(tmp_path / "frames"))
    assert error.value.status_code == 400


def test_alpha_hint_rejects_bad_content_and_oversize(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    with pytest.raises(HTTPException, match="does not match"):
        _upload(monkeypatch, root, "bad.png", b"not an image")
    monkeypatch.setattr("web.api.routes.upload._MAX_UPLOAD_BYTES", 4)
    with pytest.raises(HTTPException) as error:
        _upload(monkeypatch, root, "big.png", _png_bytes())
    assert error.value.status_code == 413


@pytest.mark.parametrize("window", [(0, 0, -1, 1), (-1, 0, 2, 2)])
def test_exr_rejects_negative_or_inverted_windows(tmp_path, monkeypatch, window):
    encoded = bytearray(_png_bytes(".exr"))
    marker = b"dataWindow\x00box2i\x00"
    offset = encoded.find(marker)
    assert offset >= 0
    size_offset = offset + len(marker)
    value_offset = size_offset + 4
    encoded[value_offset : value_offset + 16] = __import__("struct").pack("<iiii", *window)
    path = tmp_path / "invalid.exr"
    path.write_bytes(encoded)
    with pytest.raises(HTTPException, match="negative or inverted"):
        clips_routes._decode_alpha_frame(str(path), ".exr")


def test_alpha_hint_video_probe_and_extract(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    monkeypatch.setattr(
        "backend.ffmpeg_tools.probe_video",
        lambda _path, **_kwargs: {"width": 5, "height": 4, "fps": 24, "frame_count": 1},
    )

    def extract(_source, destination, **_kwargs):
        os.makedirs(destination)
        with open(os.path.join(destination, "frame.png"), "wb") as stream:
            stream.write(_png_bytes())
        return 1

    monkeypatch.setattr("backend.ffmpeg_tools.extract_frames", extract)
    _wire_clip(monkeypatch, root)
    result = clips_routes.upload_alpha_hint(
        "shot", _request(), UploadFile(filename="hint.mp4", file=io.BytesIO(b"\x00\x00\x00\x18ftypisomtest data"))
    )
    assert result.kind == "sequence" and result.frames == 1

    monkeypatch.setattr(
        "backend.ffmpeg_tools.probe_video", lambda _path, **_kwargs: (_ for _ in ()).throw(RuntimeError())
    )
    with pytest.raises(HTTPException, match="video content must be"):
        _upload(monkeypatch, root, "bad.mov", b"not video")


def test_alpha_hint_unknown_video_frame_count_counts_output_and_keeps_cap(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    clip = _wire_clip(monkeypatch, root)
    clip.input_asset = SimpleNamespace(frame_count=3)
    monkeypatch.setattr("backend.ffmpeg_tools.probe_video", lambda *_args, **_kwargs: {"frame_count": 0})
    observed = {}

    def extract(_source, destination, **kwargs):
        observed.update(kwargs)
        os.makedirs(destination)
        for i in range(2):
            with open(os.path.join(destination, f"frame_{i:06d}.png"), "wb") as stream:
                stream.write(_png_bytes())
        return 2

    monkeypatch.setattr("backend.ffmpeg_tools.extract_frames", extract)
    result = clips_routes.upload_alpha_hint(
        "shot", _request(), UploadFile(filename="hint.mp4", file=io.BytesIO(b"\x00\x00\x00\x18ftypisomtest data"))
    )
    assert result.frames == 2
    assert observed["total_frames"] == 0 and observed["max_frames"] == 3


def test_alpha_hint_dimension_mismatch_returns_422(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    frames = tmp_path / "source"
    frames.mkdir()
    assert cv2.imwrite(str(frames / "input.png"), np.zeros((4, 6, 3), dtype=np.uint8))
    clip = _wire_clip(monkeypatch, root)
    clip.input_asset = SimpleNamespace(asset_type="sequence", path=str(frames), get_frame_files=lambda: ["input.png"])
    with pytest.raises(HTTPException) as error:
        clips_routes.upload_alpha_hint(
            "shot", _request(), UploadFile(filename="hint.png", file=io.BytesIO(_png_bytes()))
        )
    assert error.value.status_code == 422
    assert "do not match clip dimensions" in error.value.detail


def test_alpha_hint_accepts_displayed_size_for_rotated_video_clip(tmp_path, monkeypatch):
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")

    base = tmp_path / "base.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=s=320x180:r=10:d=0.2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(base),
        ],
        check=True,
    )
    rotated = tmp_path / "rot90.mp4"
    write = subprocess.run(
        [ffmpeg, "-loglevel", "error", "-display_rotation:v:0", "90", "-i", str(base), "-c", "copy", str(rotated)],
        capture_output=True,
        text=True,
    )
    if write.returncode != 0:
        pytest.skip(f"installed ffmpeg cannot write 90 degree rotation flag: {write.stderr.strip()}")

    from backend.ffmpeg_tools import extract_frames

    extracted_dir = tmp_path / "extracted"
    assert extract_frames(str(rotated), str(extracted_dir)) > 0
    extracted_h, extracted_w = cv2.imread(str(sorted(extracted_dir.glob("*.png"))[0])).shape[:2]
    assert (extracted_w, extracted_h) == (180, 320)

    root = tmp_path / "shot"
    root.mkdir()
    clip = _wire_clip(monkeypatch, root)
    clip.input_asset = SimpleNamespace(asset_type="video", path=str(rotated), frame_count=2)

    ok_right, right_bytes = cv2.imencode(".png", np.full((extracted_h, extracted_w), 128, dtype=np.uint8))
    assert ok_right
    result = clips_routes.upload_alpha_hint(
        "shot", _request(), UploadFile(filename="hint.png", file=io.BytesIO(right_bytes.tobytes()))
    )
    assert result.present and result.width == extracted_w and result.height == extracted_h

    ok_swapped, swapped_bytes = cv2.imencode(".png", np.full((extracted_w, extracted_h), 128, dtype=np.uint8))
    assert ok_swapped
    with pytest.raises(HTTPException) as error:
        clips_routes.upload_alpha_hint(
            "shot", _request(), UploadFile(filename="hint.png", file=io.BytesIO(swapped_bytes.tobytes()))
        )
    assert error.value.status_code == 422
    assert "do not match clip dimensions" in error.value.detail


def test_concurrent_alpha_hint_replacements_leave_one_complete_directory(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    _wire_clip(monkeypatch, root)

    def upload(value):
        image = np.full((4, 5), value, dtype=np.uint8)
        ok, encoded = cv2.imencode(".png", image)
        assert ok
        return clips_routes.upload_alpha_hint(
            "shot", _request(), UploadFile(filename="hint.png", file=io.BytesIO(encoded.tobytes()))
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(upload, (50, 200)))
    assert all(result.present and result.frames == 1 for result in results)
    alpha_dir = root / "AlphaHint"
    assert sorted(path.name for path in alpha_dir.iterdir()) == [".alpha_hint.json", "000000.png"]
    pixel = int(cv2.imread(str(alpha_dir / "000000.png"), cv2.IMREAD_GRAYSCALE)[0, 0])
    assert pixel in {50, 200}
    assert not list(root.glob(".AlphaHint-backup-*"))


def test_alpha_hint_delete_preview_and_org_scoping(tmp_path, monkeypatch):
    root = tmp_path / "shot"
    root.mkdir()
    _upload(monkeypatch, root, "hint.png", _png_bytes())
    _wire_clip(monkeypatch, root)
    _wire_clip(monkeypatch, root)
    preview = preview_routes.preview_alpha_hint("shot", _request(), frame=0)
    assert preview.media_type == "image/png" and preview.body.startswith(b"\x89PNG")
    assert preview.headers["Cloudflare-CDN-Cache-Control"] == "no-store"
    assert preview.headers["Vary"] == "Cookie"
    assert preview.headers["X-Content-Type-Options"] == "nosniff"
    assert preview.headers["ETag"]
    not_modified = preview_routes.preview_alpha_hint(
        "shot", SimpleNamespace(headers={"If-None-Match": preview.headers["ETag"]}), frame=0
    )
    assert not_modified.status_code == 304
    weak_list = preview_routes.preview_alpha_hint(
        "shot",
        SimpleNamespace(headers={"If-None-Match": f'"other", W/{preview.headers["ETag"]}'}),
        frame=0,
    )
    assert weak_list.status_code == 304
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
        def download_pass(
            self, clip_name, pass_name, clip_dir, frame_range=None, is_cancelled=None, max_bytes=None, on_progress=None
        ):
            calls.append((clip_name, pass_name, frame_range, clip_dir, max_bytes))
            return 1, TransferStats(bytes_transferred=8 if pass_name == "alpha" else 10, elapsed_seconds=0.01)

    agent.file_transfer = FakeTransfer()
    monkeypatch.delenv("CK_MAX_NODE_INPUT_BYTES", raising=False)
    monkeypatch.setattr("web.node.config.TEMP_DIR", str(tmp_path))
    base, stats = agent._download_job_files(
        {"clip_name": "shot", "job_type": "inference", "id": "job", "params": {"frame_range": [2, 4]}}
    )
    assert {call[1] for call in calls} == {"input", "alpha"}
    assert next(call for call in calls if call[1] == "alpha")[2] is None
    assert [call[4] for call in calls] == [10 * 1024**3, 10 * 1024**3 - 10]
    assert stats.bytes_transferred == 18
    assert os.path.isdir(base)

    monkeypatch.setenv("CK_MAX_NODE_INPUT_BYTES", "12")
    with pytest.raises(RuntimeError, match="including alpha hints"):
        agent._download_job_files({"clip_name": "shot", "job_type": "inference", "id": "job2", "params": {}})
    import shutil

    shutil.rmtree(base, ignore_errors=True)


def test_remote_node_cleans_downloaded_alpha_hints_after_job_failure(tmp_path):
    from types import SimpleNamespace

    from web.node.agent import NodeAgent
    from web.node.file_transfer import TransferStats

    agent = object.__new__(NodeAgent)
    agent.file_transfer = SimpleNamespace(set_job_id=lambda _job_id: None)
    agent._gpu_indices = [0]
    base = tmp_path / "ck-node-shot-failure"
    alpha_dir = base / "shot" / "AlphaHint"
    alpha_dir.mkdir(parents=True)
    (alpha_dir / "000000.png").write_bytes(_png_bytes())
    agent._download_job_files = lambda _job: (str(base), TransferStats())

    def fail_job(_job, _clips_dir):
        raise RuntimeError("inference failed")

    agent._run_single_gpu = fail_job
    with pytest.raises(RuntimeError, match="inference failed"):
        agent._process_job({"id": "job", "clip_name": "shot", "job_type": "inference"})
    assert not base.exists()


def test_remote_download_pass_error_is_propagated_and_temp_is_removed(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from web.node.agent import NodeAgent

    agent = object.__new__(NodeAgent)
    agent.file_transfer = SimpleNamespace(
        download_pass=lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("network"))
    )
    agent._is_cancelled = lambda _job_id: False
    monkeypatch.setattr("web.node.config.TEMP_DIR", str(tmp_path))
    with pytest.raises(OSError, match="network"):
        agent._download_job_files({"clip_name": "shot", "job_type": "inference", "id": "job", "params": {}})
    clips_dir = tmp_path / "Clips"
    assert not clips_dir.exists() or list(clips_dir.iterdir()) == []


def test_empty_alpha_hint_path_never_reads_working_directory(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from backend.v2_engine import _alpha_hint_runtime

    monkeypatch.chdir(tmp_path)
    cv2.imwrite("unrelated.png", np.zeros((4, 5), dtype=np.uint8))
    params = SimpleNamespace(alpha_hint={"enabled": True})
    with pytest.raises(ValueError, match="no normalized hint"):
        _alpha_hint_runtime(params, None, tmp_path, selected_count=1)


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
