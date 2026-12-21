"""CorridorKeyService picks the right engine (both engines mocked — no torch/GPU)."""

import json
import threading

import pytest

import backend.service as service_mod
from backend.clip_state import ClipAsset, ClipEntry, ClipState
from backend.engine import ENGINE_ENV_VAR, ClipRun, FrameResult
from backend.errors import CorridorKeyError
from backend.service import CorridorKeyService, InferenceParams, OutputConfig


class FakeEngine:
    """Records calls; stands in for either real engine."""

    def __init__(self, version, complete=True, published=None):
        self.version = version
        self.calls = []
        self.complete = complete
        self.published = published if published is not None else {}
        self.loaded = False

    def check_clip(self, clip):
        self.calls.append("check_clip")
        if clip.input_asset is None:
            raise CorridorKeyError("missing input")

    def load_model(self, device):
        self.calls.append(f"load_model:{device}")
        self.loaded = True
        return f"model-{self.version}"

    def is_loaded(self):
        return self.loaded

    def unload(self):
        self.calls.append("unload")
        self.loaded = False

    def run_clip(self, model, clip, params, output_config, **kwargs):
        self.calls.append(f"run_clip:{model}")
        self.params = params
        self.output_config = output_config
        self.kwargs = kwargs
        return ClipRun(results=[FrameResult(0, "00000", True)], complete=self.complete)

    def publish_outputs(self, run, clip, output_config):
        self.calls.append("publish_outputs")
        return self.published


@pytest.fixture
def engines(monkeypatch):
    """Patch create_engine in the service; returns the dict of created fakes."""
    created = {}

    def fake_create(version):
        created[version] = FakeEngine(version)
        return created[version]

    monkeypatch.setattr(service_mod, "create_engine", fake_create)
    monkeypatch.delenv(ENGINE_ENV_VAR, raising=False)
    return created


@pytest.fixture
def clip(tmp_path):
    frames = tmp_path / "Frames"
    frames.mkdir()
    (frames / "00000.png").write_bytes(b"x")
    return ClipEntry(name="c", root_path=str(tmp_path), input_asset=ClipAsset(str(frames), "sequence"))


def test_default_engine_is_v1(engines, clip):
    svc = CorridorKeyService()
    results = svc.run_inference(clip, InferenceParams())
    assert list(engines) == ["v1"]
    assert engines["v1"].calls == ["check_clip", "load_model:cpu", "run_clip:model-v1", "publish_outputs"]
    assert [r.success for r in results] == [True]
    assert clip.state == ClipState.COMPLETE


def test_env_selects_v2(engines, clip, monkeypatch):
    monkeypatch.setenv(ENGINE_ENV_VAR, "V2")
    svc = CorridorKeyService()
    svc.run_inference(clip, InferenceParams())
    assert list(engines) == ["v2"]
    assert "run_clip:model-v2" in engines["v2"].calls


def test_invalid_env_falls_back_to_v1(engines, clip, monkeypatch):
    monkeypatch.setenv(ENGINE_ENV_VAR, "bogus")
    CorridorKeyService().run_inference(clip, InferenceParams())
    assert list(engines) == ["v1"]


def test_engine_created_lazily_not_at_construction(engines):
    CorridorKeyService()
    assert engines == {}


def test_per_job_override_beats_env_and_switch_unloads_previous(engines, clip, monkeypatch):
    monkeypatch.setenv(ENGINE_ENV_VAR, "v1")
    svc = CorridorKeyService()
    svc.run_inference(clip, InferenceParams())
    svc.run_inference(clip, InferenceParams(engine="V2"))
    assert list(engines) == ["v1", "v2"]
    assert "unload" in engines["v1"].calls
    assert svc._impl is engines["v2"]


def test_invalid_per_job_override_uses_env_default(engines, clip, monkeypatch):
    monkeypatch.setenv(ENGINE_ENV_VAR, "v2")
    CorridorKeyService().run_inference(clip, InferenceParams(engine="nope"))
    assert list(engines) == ["v2"]


def test_same_engine_reused_across_jobs(engines, clip):
    svc = CorridorKeyService()
    svc.run_inference(clip, InferenceParams())
    svc.run_inference(clip, InferenceParams())
    assert list(engines) == ["v1"]
    assert "unload" not in engines["v1"].calls


def test_missing_input_asset_raises_before_model_load(engines, tmp_path):
    clip = ClipEntry(name="c", root_path=str(tmp_path))
    with pytest.raises(CorridorKeyError):
        CorridorKeyService().run_inference(clip, InferenceParams())
    assert not any(c.startswith("load_model") for c in engines["v1"].calls)


def test_manifest_written_and_engine_key_omitted_when_unset(engines, clip):
    CorridorKeyService().run_inference(clip, InferenceParams(), output_config=OutputConfig())
    with open(clip.output_dir + "/.corridorkey_manifest.json") as f:
        manifest = json.load(f)
    assert "engine" not in manifest["params"]


def test_incomplete_run_does_not_transition_to_complete(engines, clip, monkeypatch):
    monkeypatch.setattr(service_mod, "create_engine", lambda v: FakeEngine(v, complete=False))
    CorridorKeyService().run_inference(clip, InferenceParams())
    assert clip.state != ClipState.COMPLETE


def test_zero_published_frames_warn(clip, monkeypatch):
    monkeypatch.delenv(ENGINE_ENV_VAR, raising=False)
    monkeypatch.setattr(service_mod, "create_engine", lambda v: FakeEngine(v, published={"fg": 0, "comp": 3}))
    warnings = []
    CorridorKeyService().run_inference(clip, InferenceParams(), on_warning=warnings.append)
    assert warnings == ["Clip 'c': no frames published for 'fg'"]


def test_gpu_lock_passed_to_engine(engines, clip):
    svc = CorridorKeyService()
    svc.run_inference(clip, InferenceParams())
    assert engines["v1"].kwargs["gpu_lock"] is svc._gpu_lock
    assert isinstance(svc._gpu_lock, type(threading.Lock()))


def test_v2_prepass_aliases_run_inference(engines, clip, monkeypatch):
    monkeypatch.setenv(ENGINE_ENV_VAR, "v2")
    svc = CorridorKeyService()
    svc.run_gvm(clip)
    svc.run_videomama(clip)
    assert engines["v2"].calls.count("run_clip:model-v2") == 2


def test_prepass_aliases_preserve_per_job_params_and_outputs(engines, clip, monkeypatch):
    svc = CorridorKeyService()
    params = InferenceParams(engine="v2", despill_strength=0.4)
    output_config = OutputConfig(fg_enabled=True, comp_enabled=False)

    svc.run_gvm(clip, params=params, output_config=output_config)

    assert list(engines) == ["v2"]
    assert engines["v2"].params is params
    assert engines["v2"].output_config is output_config


def test_v2_reprocess_single_frame_unavailable(engines, clip, monkeypatch):
    monkeypatch.setenv(ENGINE_ENV_VAR, "v2")
    assert CorridorKeyService().reprocess_single_frame(clip, InferenceParams(), 0) is None


def test_engine_logged_once_per_process(engines, caplog, monkeypatch):
    import logging

    monkeypatch.setattr(service_mod, "_engine_logged", False)
    with caplog.at_level(logging.INFO, logger="backend.service"):
        CorridorKeyService()
        CorridorKeyService()
    assert sum("Inference engine:" in r.getMessage() for r in caplog.records) == 1
