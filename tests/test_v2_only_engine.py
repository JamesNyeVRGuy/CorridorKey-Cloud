"""The cloud backend has one inference engine: CorridorKey 2.0."""

from __future__ import annotations

from types import SimpleNamespace

from backend import engine as engine_module
from backend.service import CorridorKeyService, InferenceParams


def test_engine_selection_ignores_legacy_environment_and_job_values(monkeypatch):
    monkeypatch.setenv("CK_ENGINE_VERSION", "v1")
    assert engine_module.engine_version() == "v2"
    assert engine_module.normalize_engine("v1") == "v2"
    assert engine_module.normalize_engine("v2") == "v2"


def test_service_always_creates_v2_for_legacy_job_engine(monkeypatch, tmp_path):
    created = []

    class Engine:
        version = "v2"

        def check_clip(self, _clip):
            pass

        def load_model(self, _device):
            return object()

        def run_clip(self, *_args, **_kwargs):
            return engine_module.ClipRun(complete=False)

        def publish_outputs(self, *_args):
            return {}

        def is_loaded(self):
            return True

        def unload(self):
            pass

    def create(version):
        created.append(version)
        return Engine()

    monkeypatch.setattr("backend.service.create_engine", create)
    service = CorridorKeyService()
    service.detect_device = lambda: "cpu"
    clip = SimpleNamespace(name="clip", root_path=str(tmp_path), transition_to=lambda _state: None)

    service.run_inference(clip, InferenceParams(engine="v1"))
    assert created == ["v2"]


def test_v1_engine_implementation_is_removed_and_not_imported():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    assert not (root / "backend" / "v1_engine.py").exists()
    for directory in (root / "backend", root / "web"):
        for path in directory.rglob("*.py"):
            assert "backend.v1_engine" not in path.read_text(errors="ignore")
