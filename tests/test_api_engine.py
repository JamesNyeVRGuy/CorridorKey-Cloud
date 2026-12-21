"""Optional per-job ``engine`` on the REST API and engine-aware weights endpoints."""

from __future__ import annotations

import importlib
import os

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from web.api import schemas
from web.api.routes import jobs as jobs_routes
from web.api.routes import system as system_routes


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("CK_AUTH_ENABLED", "false")
    monkeypatch.setenv("CK_CLIPS_DIR", str(tmp_path / "clips"))
    os.makedirs(tmp_path / "clips", exist_ok=True)
    import web.api.auth as auth_mod

    importlib.reload(auth_mod)
    from web.api.app import create_app

    return TestClient(create_app(), raise_server_exceptions=False)


class TestSchemas:
    @pytest.mark.parametrize("cls", [schemas.InferenceJobRequest, schemas.PipelineJobRequest])
    def test_engine_optional_and_validated(self, cls):
        assert cls(clip_names=["a"]).engine is None
        assert cls(clip_names=["a"], engine="v2").engine == "v2"
        with pytest.raises(ValidationError):
            cls(clip_names=["a"], engine="v3")
        with pytest.raises(ValidationError):
            cls(clip_names=["a"], engine="V2")

    def test_params_dict_omits_engine_when_unset(self):
        p = schemas.InferenceParamsSchema()
        assert "engine" not in jobs_routes._inference_params_dict(p, None)
        assert jobs_routes._inference_params_dict(p, "v1")["engine"] == "v1"


class TestJobRoutes:
    def test_invalid_engine_is_422(self, client):
        r = client.post("/api/jobs/inference", json={"clip_names": ["a"], "engine": "v3"})
        assert r.status_code == 422
        r = client.post("/api/jobs/pipeline", json={"clip_names": ["a"], "engine": "nope"})
        assert r.status_code == 422

    def test_engine_reaches_job_params(self, client, monkeypatch):
        submitted = []

        class Q:
            history_snapshot = []

            def submit(self, job):
                submitted.append(job)
                return True

        class Svc:
            def scan_clips(self, _d):
                return []

        monkeypatch.setattr(jobs_routes, "get_queue", lambda: Q())
        monkeypatch.setattr(jobs_routes, "get_service", lambda: Svc())
        monkeypatch.setattr(jobs_routes, "estimate_gpu_seconds", lambda *_: 0)
        r = client.post("/api/jobs/inference", json={"clip_names": ["a"], "engine": "v2"})
        assert r.status_code == 200, r.text
        assert submitted[-1].params["inference_params"]["engine"] == "v2"

        r = client.post("/api/jobs/inference", json={"clip_names": ["b"]})
        assert r.status_code == 200, r.text
        assert "engine" not in submitted[-1].params["inference_params"]

    def test_v2_rejects_explicit_frame_range(self, client):
        r = client.post(
            "/api/jobs/inference",
            json={"clip_names": ["a"], "engine": "v2", "frame_range": [0, 10]},
        )
        assert r.status_code == 422
        assert "does not support frame_range" in r.json()["detail"]

    def test_dispatch_params_carry_engine(self):
        from backend.service import InferenceParams

        params = InferenceParams.from_dict(jobs_routes._inference_params_dict(schemas.InferenceParamsSchema(), "v2"))
        assert params.engine == "v2"


class TestWeights:
    def test_v1_shape_and_engine_field(self, monkeypatch):
        monkeypatch.delenv("CK_ENGINE_VERSION", raising=False)
        info = system_routes._weights_info()
        assert set(info) == {"corridorkey", "gvm", "videomama"}
        assert all(v["engine"] == "v1" and "installed" in v and "path" in v for v in info.values())

    def test_v2_set_selected_by_env(self, monkeypatch):
        monkeypatch.setenv("CK_ENGINE_VERSION", "v2")
        info = system_routes._weights_info()
        assert set(info) == {"corridorkey2", "cradio", "moge", "rvm"}
        assert all(v["engine"] == "v2" for v in info.values())

    def test_weights_endpoint_engine_query(self, client):
        r = client.get("/api/system/weights", params={"engine": "v2"})
        assert r.status_code == 200
        assert set(r.json()) == {"corridorkey2", "cradio", "moge", "rvm"}
        assert client.get("/api/system/weights", params={"engine": "v9"}).status_code == 422

    def test_manifest_serves_v2_sets(self, client):
        assert client.get("/api/system/weights/moge/manifest").status_code == 200
        assert client.get("/api/system/weights/bogus/manifest").status_code == 400

    @pytest.mark.parametrize("overrides", [True, False])
    def test_v2_paths_follow_weight_and_vms_overrides(self, monkeypatch, tmp_path, overrides):
        if overrides:
            weights = tmp_path / "custom-weights"
            vms = tmp_path / "custom-vms"
            monkeypatch.setenv("CK_WEIGHTS_DIR", str(weights))
            monkeypatch.setenv("CK_VMS_DIR", str(vms))
        else:
            monkeypatch.delenv("CK_WEIGHTS_DIR", raising=False)
            monkeypatch.delenv("CK_VMS_DIR", raising=False)
            weights, vms = system_routes._BASE_DIR, os.path.join(system_routes._BASE_DIR, "vfms")
        paths = system_routes._v2_weight_dirs()
        assert paths["corridorkey2"] == os.path.join(str(weights), "weights")
        assert paths["moge"] == os.path.join(str(vms), "moge")
        monkeypatch.setenv("CK_ENGINE_VERSION", "v2")
        assert system_routes._weights_info()["moge"]["path"] == paths["moge"]
        assert system_routes._WEIGHT_DIRS["moge"] != paths["moge"] or not overrides

    def test_v2_vfms_windows_relative_path_uses_vms_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CK_WEIGHTS_DIR", str(tmp_path / "weights"))
        monkeypatch.setenv("CK_VMS_DIR", str(tmp_path / "vms"))
        monkeypatch.setattr(
            system_routes,
            "_V2_WEIGHT_FILES",
            {
                "moge": ("vfms\\\\moge", ["model.pt"], "~400 MB"),
            },
        )
        assert system_routes._v2_weight_dirs()["moge"] == str((tmp_path / "vms" / "moge").resolve())

    def test_download_rejects_other_engine_names(self, client, monkeypatch):
        monkeypatch.setenv("CK_ENGINE_VERSION", "v2")
        assert client.post("/api/system/weights/download/gvm").status_code == 400
        monkeypatch.setenv("CK_ENGINE_VERSION", "v1")
        assert client.post("/api/system/weights/download/rvm").status_code == 400

    def test_download_v2_starts_with_pinned_script(self, client, monkeypatch):
        calls = []
        weights = "/tmp/api-custom-weights"
        vms = "/tmp/api-custom-vms"
        monkeypatch.setenv("CK_WEIGHTS_DIR", weights)
        monkeypatch.setenv("CK_VMS_DIR", vms)
        monkeypatch.setattr(system_routes, "_run_download", lambda name, cmd, target: calls.append((name, cmd, target)))
        r = client.post("/api/system/weights/download/rvm", params={"engine": "v2"})
        assert r.status_code == 200, r.text
        assert r.json()["engine"] == "v2" and r.json()["status"] == "started"
        import time

        time.sleep(0.2)
        assert calls and "download_rvm" in calls[0][1][-1]
        assert calls[0][2] == os.path.join(vms, "rvm")
        assert vms in calls[0][1][-1] and weights in calls[0][1][-1]
