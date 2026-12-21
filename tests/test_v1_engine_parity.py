"""v1 path parity: the restored v1 engine behaves like the pre-2.0 service.

A fake model replaces CorridorKeyModule.CorridorKeyEngine, so no torch/GPU is
needed; frame I/O, output writing, resume, ranges, cancel and the clip state
machine run for real.
"""

import json
import os

import cv2
import numpy as np
import pytest

from backend.clip_state import ClipAsset, ClipEntry, ClipState
from backend.engine import ENGINE_ENV_VAR
from backend.errors import CorridorKeyError, JobCancelledError
from backend.service import CorridorKeyService, InferenceParams, OutputConfig
from backend.v1_engine import V1InferenceEngine

H, W, N = 8, 12, 4


class FakeModel:
    compiled = False

    def __init__(self):
        self.calls = []

    def process_frame(self, img, mask, **kwargs):
        self.calls.append((img.shape, mask.shape, kwargs))
        return {
            "fg": np.full((H, W, 3), 0.25, np.float32),
            "alpha": np.full((H, W, 1), 0.5, np.float32),
            "comp": np.full((H, W, 3), 0.75, np.float32),
            "processed": np.full((H, W, 4), 0.5, np.float32),
        }


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setenv(ENGINE_ENV_VAR, "v1")
    m = FakeModel()
    monkeypatch.setattr(V1InferenceEngine, "load_model", lambda self, device: m)
    return m


def _make_clip(tmp_path, with_alpha=True):
    frames = tmp_path / "Frames"
    alpha = tmp_path / "AlphaHint"
    frames.mkdir()
    alpha.mkdir()
    for i in range(N):
        cv2.imwrite(str(frames / f"{i:05d}.png"), np.full((H, W, 3), 128, np.uint8))
        cv2.imwrite(str(alpha / f"{i:05d}.png"), np.full((H, W), 255, np.uint8))
    clip = ClipEntry(
        name="clip",
        root_path=str(tmp_path),
        state=ClipState.READY,
        input_asset=ClipAsset(str(frames), "sequence"),
        alpha_asset=ClipAsset(str(alpha), "sequence") if with_alpha else None,
    )
    return clip


def test_full_clip_writes_outputs_and_completes(tmp_path, model):
    clip = _make_clip(tmp_path)
    progress = []
    results = CorridorKeyService().run_inference(
        clip, InferenceParams(despill_strength=0.5), on_progress=lambda *a: progress.append(a)
    )
    assert [r.success for r in results] == [True] * N
    assert [r.input_stem for r in results] == [f"{i:05d}" for i in range(N)]
    out = tmp_path / "Output"
    assert sorted(os.listdir(out / "Processed")) == [f"{i:05d}.exr" for i in range(N)]
    assert sorted(os.listdir(out / "Comp")) == [f"{i:05d}.png" for i in range(N)]
    assert os.listdir(out / "FG") == [] and os.listdir(out / "Matte") == []
    assert clip.state == ClipState.COMPLETE
    assert progress[0] == ("clip", 0, N) and progress[-1] == ("clip", N, N)
    assert model.calls[0][2]["despill_strength"] == 0.5
    assert model.calls[0][2]["fg_is_straight"] is True


def test_manifest_matches_v1_format(tmp_path, model):
    clip = _make_clip(tmp_path)
    CorridorKeyService().run_inference(clip, InferenceParams())
    with open(tmp_path / "Output" / ".corridorkey_manifest.json") as f:
        manifest = json.load(f)
    assert manifest["version"] == 1
    assert manifest["enabled_outputs"] == ["comp", "processed"]
    assert manifest["params"] == InferenceParams().to_dict()
    assert "engine" not in manifest["params"]


def test_fg_and_matte_outputs(tmp_path, model):
    clip = _make_clip(tmp_path)
    cfg = OutputConfig(fg_enabled=True, matte_enabled=True, fg_format="png", matte_format="png")
    CorridorKeyService().run_inference(clip, InferenceParams(), output_config=cfg)
    assert len(os.listdir(tmp_path / "Output" / "FG")) == N
    matte = cv2.imread(str(tmp_path / "Output" / "Matte" / "00000.png"), cv2.IMREAD_UNCHANGED)
    assert matte.shape == (H, W)
    assert int(matte[0, 0]) == 127


def test_skip_stems_resume(tmp_path, model):
    clip = _make_clip(tmp_path)
    results = CorridorKeyService().run_inference(clip, InferenceParams(), skip_stems={"00001", "00002"})
    assert len(model.calls) == N - 2
    assert [r.warning for r in results] == [None, "resumed (skipped)", "resumed (skipped)", None]


def test_frame_range_is_partial_and_not_complete(tmp_path, model):
    clip = _make_clip(tmp_path)
    clip.state = ClipState.READY
    results = CorridorKeyService().run_inference(clip, InferenceParams(), frame_range=(1, 3))
    assert [r.frame_index for r in results] == [1, 2]
    assert sorted(os.listdir(tmp_path / "Output" / "Processed")) == ["00001.exr", "00002.exr"]
    assert clip.state == ClipState.READY


def test_missing_alpha_asset_raises_before_loading_model(tmp_path, model):
    clip = _make_clip(tmp_path, with_alpha=False)
    with pytest.raises(CorridorKeyError, match="missing input or alpha asset"):
        CorridorKeyService().run_inference(clip, InferenceParams())
    assert model.calls == []


def test_cancel_between_frames(tmp_path, model):
    clip = _make_clip(tmp_path)

    class Cancelled:
        is_cancelled = False

    cancel = Cancelled()

    def on_progress(name, done, total):
        if done == 2:
            cancel.is_cancelled = True

    with pytest.raises(JobCancelledError):
        CorridorKeyService().run_inference(clip, InferenceParams(), job=cancel, on_progress=on_progress)
    # cancel is checked at the top of each frame, before its progress callback,
    # so the frame whose progress flipped the flag still runs (v1 behaviour)
    assert len(model.calls) == 3
    assert clip.state != ClipState.COMPLETE


def test_unreadable_alpha_frame_is_skipped_with_warning(tmp_path, model):
    clip = _make_clip(tmp_path)
    (tmp_path / "AlphaHint" / "00002.png").write_bytes(b"not an image")
    warnings = []
    results = CorridorKeyService().run_inference(clip, InferenceParams(), on_warning=warnings.append)
    assert [r.success for r in results] == [True, True, False, True]
    assert warnings
    assert clip.state != ClipState.COMPLETE


def test_mismatched_alpha_size_is_resized(tmp_path, model):
    clip = _make_clip(tmp_path)
    cv2.imwrite(str(tmp_path / "AlphaHint" / "00000.png"), np.full((H * 2, W * 2), 255, np.uint8))
    CorridorKeyService().run_inference(clip, InferenceParams())
    assert model.calls[0][0][:2] == model.calls[0][1][:2] == (H, W)


def test_reprocess_single_frame_returns_in_memory_result(tmp_path, model):
    clip = _make_clip(tmp_path)
    svc = CorridorKeyService()
    res = svc.reprocess_single_frame(clip, InferenceParams(), 1)
    assert set(res) == {"fg", "alpha", "comp", "processed"}
    assert not (tmp_path / "Output").exists()
    assert svc.reprocess_single_frame(clip, InferenceParams(), 99) is None


def test_prepasses_dispatch_to_v1_engine(tmp_path, model, monkeypatch):
    clip = _make_clip(tmp_path)
    seen = []
    monkeypatch.setattr(V1InferenceEngine, "run_gvm", lambda self, clip, device, **kw: seen.append(("gvm", device, kw)))
    monkeypatch.setattr(
        V1InferenceEngine, "run_videomama", lambda self, clip, device, **kw: seen.append(("vm", device, kw))
    )
    svc = CorridorKeyService()
    svc.run_gvm(clip, frame_range=(0, 2))
    svc.run_videomama(clip, chunk_size=10)
    assert [s[0] for s in seen] == ["gvm", "vm"]
    assert seen[0][2]["frame_range"] == (0, 2)
    assert seen[1][2]["chunk_size"] == 10
    assert seen[0][2]["gpu_lock"] is svc._gpu_lock
    assert not (tmp_path / "Output" / "Processed").exists()  # no v2-style full inference ran


def test_v1_engine_load_model_missing_package_message(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "CorridorKeyModule.backend", None)
    with pytest.raises(RuntimeError, match="CorridorKeyModule is not installed"):
        V1InferenceEngine().load_model("cpu")
