from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import torch
from fastapi import HTTPException
from pydantic import ValidationError

from backend import v2_engine
from backend.v2_engine import _publish_sequence, build_inference_config
from corridorkey.video_io import apply_linear_adjust
from web.api.routes.jobs import _validated_frame_range
from web.api.schemas import InferenceParamsSchema


def _outputs():
    return SimpleNamespace(enabled_outputs={"fg"}, fg_format="exr")


@pytest.mark.parametrize(
    ("mode", "chunk", "stride", "automatic"),
    [("auto", 80, 40, True), ("short", 8, 4, False), ("medium", 24, 12, False), ("long", 48, 24, False)],
)
def test_time_awareness_config_mapping(mode, chunk, stride, automatic, tmp_path):
    params = InferenceParamsSchema(time_awareness=mode)
    cfg = build_inference_config(params, _outputs(), tmp_path)
    assert (cfg.hann_chunk, cfg.hann_stride, cfg.auto_vram) == (chunk, stride, automatic)


def test_time_awareness_fallback_warns_and_uses_auto(tmp_path, monkeypatch):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    assert v2_engine.cv2.imwrite(str(frame_dir / "000000.png"), np.zeros((8, 8, 3), dtype=np.uint8))
    cfg = build_inference_config(InferenceParamsSchema(time_awareness="long"), _outputs(), tmp_path)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "mem_get_info", lambda: (2 * 2**30, 2 * 2**30))
    monkeypatch.setattr(torch.cuda, "memory_reserved", lambda: 0)
    monkeypatch.setattr(v2_engine, "estimate_peak_vram_gb", lambda *_args: 10.0)
    profile_calls = []
    monkeypatch.setattr(v2_engine, "select_vram_profile", lambda *args: profile_calls.append(args) or (8, 4, True, 1.0))
    warnings = []
    v2_engine._configure_vram(cfg, frame_dir, 1, "long", warnings.append)
    assert cfg.auto_vram is True
    assert "Time awareness 'long' does not fit in 2.0 GB; using auto" in warnings[0]
    assert profile_calls


def test_auto_time_awareness_avoids_cuda_queries_without_cuda(tmp_path, monkeypatch):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    cfg = build_inference_config(InferenceParamsSchema(), _outputs(), tmp_path)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(
        torch.cuda,
        "mem_get_info",
        lambda: pytest.fail("CUDA memory query should not run without CUDA"),
    )
    v2_engine._configure_vram(cfg, frame_dir, 1, "auto", None)
    assert cfg.auto_vram is False
    assert (cfg.hann_chunk, cfg.hann_stride) == (8, 4)


def test_schema_bounds_and_old_payload_defaults():
    old = InferenceParamsSchema(input_is_linear=True)
    assert old.time_awareness == "auto" and old.exr_depth == "half"
    with pytest.raises(ValidationError):
        InferenceParamsSchema(linear_brightness=10.1)
    with pytest.raises(ValidationError):
        InferenceParamsSchema(frame_start=-1)


def test_frame_range_validation():
    assert _validated_frame_range(InferenceParamsSchema(frame_start=4, frame_end=9), 12) == (4, 9)
    assert _validated_frame_range(InferenceParamsSchema(), 12) is None
    with pytest.raises(HTTPException) as error:
        _validated_frame_range(InferenceParamsSchema(frame_start=12), 12)
    assert error.value.status_code == 422


def test_linear_adjustment_formula():
    image = np.full((1, 1, 3), 0.5, dtype=np.float32)
    params = {"linear_brightness": 2.0, "linear_contrast": 1.0, "linear_contrast_pivot": 0.18}
    result = apply_linear_adjust(image, params)
    assert np.allclose(result, 1.0)


def test_linear_adjustment_changes_staged_frame_pixels(tmp_path):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    source = np.full((2, 2, 3), 0.5, dtype=np.float32)
    source_path = frame_dir / "000000.exr"
    assert v2_engine.cv2.imwrite(str(source_path), source)
    params = SimpleNamespace(linear_brightness=2.0, linear_contrast=1.0, linear_contrast_pivot=0.18)
    v2_engine._adjust_linear_frames(frame_dir, params)
    adjusted = v2_engine.cv2.imread(str(frame_dir / "000000.exr"), v2_engine.cv2.IMREAD_UNCHANGED)
    assert np.allclose(adjusted, 1.0)


def test_exr_depth_mapping(tmp_path: Path):
    cfg = build_inference_config(InferenceParamsSchema(exr_depth="float"), _outputs(), tmp_path)
    assert cfg.exr_dtype == "float"


def test_selected_frames_keep_source_numbering(tmp_path: Path):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / "fg_000000.exr").write_bytes(b"frame 57")
    (source / "fg_000001.exr").write_bytes(b"frame 58")
    assert _publish_sequence(source, str(destination), "exr", "clip", False, 57) == 2
    assert sorted(p.name for p in destination.iterdir()) == ["00057.exr", "00058.exr"]


def test_selected_remote_frames_use_source_file_numbers(tmp_path: Path):
    source = tmp_path / "remote"
    destination = tmp_path / "selected"
    source.mkdir()
    (source / "000057.png").write_bytes(b"frame 57")
    (source / "000058.png").write_bytes(b"frame 58")
    assert v2_engine._source_frames(source, 57, 58, destination) == 2
    assert sorted(path.name for path in destination.iterdir()) == ["000000.png", "000001.png"]
