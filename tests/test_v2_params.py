from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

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
