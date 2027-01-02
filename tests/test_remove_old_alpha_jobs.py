"""Tests for removing gvm_alpha and videomama_alpha job types while keeping legacy data and nodes working."""

from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

import fakeredis
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import vram
from backend.clip_state import ClipAsset, ClipEntry, ClipState
from backend.job_queue import GPUJob, GPUJobQueue, JobStatus, JobType
from backend.service import CorridorKeyService
from web.api import credit_guard, legacy_state_import, openapi_config, schemas
from web.api.nodes import NodeInfo
from web.api.redis_state import RedisJobState
from web.api.routes import jobs as jobs_routes
from web.api.routes import nodes as nodes_routes
from web.api.state import create_in_memory_backend

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture()
def fake_redis(monkeypatch):
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr("web.api.redis_client._client", client)
    monkeypatch.setattr("web.api.redis_client._REDIS_URL", "redis://fake:6379/0")
    import web.api.redis_client as rc

    rc._script_shas.clear()
    return client


def _legacy_job_dict(job_id: str, job_type: str, status: str, clip_name: str = "shot1") -> dict:
    return {
        "id": job_id,
        "job_type": job_type,
        "clip_name": clip_name,
        "params": {},
        "status": status,
        "error_message": None,
        "claimed_by": None,
        "preferred_node": None,
        "submitted_by": "u1",
        "org_id": "org-1",
        "started_at": 0,
        "completed_at": 0,
        "priority": 0,
        "shard_group": None,
        "shard_index": 0,
        "shard_total": 1,
        "min_vram_gb": 0.0,
        "billable_frames": 10,
        "current_frame": 10 if status == "completed" else 0,
        "total_frames": 10 if status == "completed" else 0,
        "phase": "",
        "phase_current": 0,
        "phase_total": 0,
        "last_progress_at": 0,
    }


def test_removed_symbols_and_endpoints():
    assert not hasattr(JobType, "GVM_ALPHA")
    assert not hasattr(JobType, "VIDEOMAMA_ALPHA")
    assert not hasattr(schemas, "GVMJobRequest")
    assert not hasattr(schemas, "VideoMaMaJobRequest")
    assert "alpha_method" not in schemas.PipelineJobRequest.model_fields
    assert not hasattr(CorridorKeyService, "run_gvm")
    assert not hasattr(CorridorKeyService, "run_videomama")
    assert not hasattr(vram, "MIN_VRAM_MATTE_GB")

    app = FastAPI()
    app.include_router(jobs_routes.router)
    app.dependency_overrides.clear()
    paths = {r.path for r in app.routes}
    assert "/api/jobs/gvm" not in paths
    assert "/api/jobs/videomama" not in paths


def test_removed_vram_and_credit_entries():
    assert vram.job_min_vram_gb("gvm_alpha") == 0.0
    assert vram.job_min_vram_gb("videomama_alpha") == 0.0

    for mapping in (credit_guard._DEFAULT_RATES, credit_guard._RATE_ENV_VARS, credit_guard._DEFAULT_SPF):
        assert "gvm_alpha" not in mapping
        assert "videomama_alpha" not in mapping

    with pytest.raises(HTTPException) as exc:
        jobs_routes.estimate_job_cost(job_type="gvm_alpha", frame_count=10)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        jobs_routes.estimate_job_cost(job_type="videomama_alpha", frame_count=10)
    assert exc.value.status_code == 400


@pytest.mark.parametrize("legacy_type", ["gvm_alpha", "videomama_alpha"])
def test_old_finished_jobs_load_as_inference(legacy_type):
    assert JobType(legacy_type) is JobType.INFERENCE

    raw = _legacy_job_dict("old-1", legacy_type, "completed")
    job = GPUJob.from_dict(raw)
    assert job.job_type is JobType.INFERENCE
    assert job.status is JobStatus.COMPLETED
    assert job.id == "old-1"
    assert job.billable_frames == 10

    assert legacy_state_import._is_job_record(raw) is True

    with pytest.raises(ValueError):
        JobType("totally_unknown_job_type")


@pytest.mark.parametrize("legacy_type", ["gvm_alpha", "videomama_alpha"])
def test_redis_legacy_queued_job_is_claimed_as_inference_and_deduped(fake_redis, legacy_type):
    state = RedisJobState()
    raw = _legacy_job_dict("legacy-q", legacy_type, "queued", clip_name="shot-old")
    raw["min_vram_gb"] = 10.0
    fake_redis.set("ck:job:legacy-q", json.dumps(raw))
    fake_redis.zadd("ck:queue", {"legacy-q": -100})

    # New inference job on same clip is deduplicated against queued legacy job
    dup = GPUJob(JobType.INFERENCE, "shot-old", org_id="org-1")
    assert state.submit(dup) is False

    # next_job loads legacy queued job as INFERENCE
    nxt = state.next_job()
    assert nxt is not None
    assert nxt.id == "legacy-q"
    assert nxt.job_type is JobType.INFERENCE

    # A node accepting only inference claims it via Lua and upgrades stored type
    claimed = state.claim_job("node-new", accepted_types=["inference"], vram_gb=8.0)
    assert claimed is not None
    assert claimed.id == "legacy-q"
    assert claimed.min_vram_gb == 6.0
    assert claimed.job_type is JobType.INFERENCE
    stored = json.loads(fake_redis.get("ck:job:legacy-q"))
    assert stored["job_type"] == "inference"

    # Running upgraded job still dedups against new inference submission
    assert state.submit(GPUJob(JobType.INFERENCE, "shot-old", org_id="org-1")) is False


@pytest.mark.parametrize("legacy_type", ["gvm_alpha", "videomama_alpha"])
def test_old_queued_job_in_memory_and_old_node_claims_inference(legacy_type):
    queue = GPUJobQueue()
    raw = _legacy_job_dict("mem-old", legacy_type, "queued", clip_name="shot-a")
    raw["min_vram_gb"] = 10.0
    old_queued = GPUJob.from_dict(raw)
    assert queue.submit(old_queued) is True

    # Deduplicated with inference
    assert queue.submit(GPUJob(JobType.INFERENCE, "shot-a", org_id="org-1")) is False

    claimed = queue.claim_job("node-new", accepted_types=["inference"], vram_gb=8.0)
    assert claimed is not None and claimed.id == "mem-old"
    assert claimed.job_type is JobType.INFERENCE

    # Old node listing only legacy type still claims inference
    inf = GPUJob(JobType.INFERENCE, "shot-b")
    assert queue.submit(inf) is True
    assert queue.claim_job("node-cpu", accepted_types=["video_extract"]) is None
    claimed_old = queue.claim_job("node-old", accepted_types=[legacy_type])
    assert claimed_old is not None and claimed_old.id == inf.id

    node = NodeInfo(node_id="n-old", name="old", host="127.0.0.1", accepted_types=[legacy_type])
    assert node.accepts_job_type("inference") is True
    assert node.accepts_job_type("video_extract") is False
    # Stored and shown as inference, so unticking it on the nodes page really removes it
    assert node.accepted_types == ["inference"]
    both = NodeInfo(node_id="n-both", name="old", host="", accepted_types=["inference", legacy_type])
    assert NodeInfo.from_dict(both.to_dict()).accepted_types == ["inference"]


@pytest.mark.parametrize(
    "accepted",
    [["inference", "gvm_alpha", "videomama_alpha"], ["gvm_alpha"], ["videomama_alpha"]],
)
def test_redis_old_node_claims_inference_job(fake_redis, accepted):
    state = RedisJobState()
    job = GPUJob(JobType.INFERENCE, "shot-r")
    assert state.submit(job) is True
    assert state.claim_job("node-cpu", accepted_types=["video_extract"]) is None
    claimed = state.claim_job("node-old", accepted_types=accepted)
    assert claimed is not None and claimed.id == job.id


def test_old_node_registers_heartbeats_and_claims_via_http(monkeypatch):
    backend = create_in_memory_backend()
    monkeypatch.setattr("web.api.routes.nodes.get_node_state", lambda: backend.nodes)
    monkeypatch.setattr("web.api.routes.nodes.get_queue", lambda: backend.jobs)
    monkeypatch.setattr("web.api.routes.nodes.manager.send_node_update", lambda *a, **k: None)
    monkeypatch.setattr("web.api.routes.nodes.manager.send_job_status", lambda *a, **k: None)
    monkeypatch.setattr("web.api.routes.nodes.get_service", lambda: SimpleNamespace(scan_clips=lambda *_: []))
    monkeypatch.setattr("web.api.routes.nodes._node_clips_dir", lambda *a, **k: "/tmp")
    monkeypatch.setattr("web.api.routes.nodes._check_node_identity", lambda *a, **k: None)
    monkeypatch.setattr("web.api.routes.nodes._get_node_owner_id", lambda *a, **k: None)
    monkeypatch.setattr("web.api.routes.nodes._save_node_config", lambda *a, **k: None)
    monkeypatch.setattr("web.api.node_config_store.load_node_config", lambda *_: None)
    monkeypatch.setattr("web.api.routes.admin.is_maintenance_active", lambda: False)
    monkeypatch.setattr("web.api.auth.AUTH_ENABLED", False)
    monkeypatch.setattr("web.api.version.node_version_ok", lambda *_: True)

    app = FastAPI()
    app.include_router(nodes_routes.router)
    app.dependency_overrides[nodes_routes._check_node_auth] = lambda: None
    client = TestClient(app)

    reg = client.post(
        "/api/nodes/register",
        json={
            "node_id": "old-node-1",
            "name": "legacy-gpu",
            "host": "127.0.0.1",
            "gpu_name": "RTX 4090",
            "vram_total_gb": 24.0,
            "vram_free_gb": 20.0,
            "accepted_types": ["inference", "gvm_alpha", "videomama_alpha"],
        },
    )
    assert reg.status_code == 200

    hb = client.post("/api/nodes/old-node-1/heartbeat", json={"vram_free_gb": 19.0, "status": "online"})
    assert hb.status_code == 200

    job = GPUJob(JobType.INFERENCE, "shot-http", min_vram_gb=4.0)
    assert backend.jobs.submit(job) is True

    nxt = client.get("/api/nodes/old-node-1/next-job")
    assert nxt.status_code == 200
    assert nxt.json()["job"]["id"] == job.id
    assert nxt.json()["job"]["job_type"] == "inference"


def test_pipeline_accepts_and_ignores_legacy_alpha_method(tmp_path, monkeypatch):
    frames = tmp_path / "Frames"
    frames.mkdir()
    (frames / "00000.png").write_bytes(b"frame")
    clip = ClipEntry(
        name="shot_01",
        root_path=str(tmp_path),
        state=ClipState.RAW,
        input_asset=ClipAsset(str(frames), "sequence", frame_count=12),
    )

    queue = GPUJobQueue()
    monkeypatch.setattr(jobs_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(jobs_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda *_: [clip]))
    monkeypatch.setattr(jobs_routes, "_check_maintenance", lambda: None)
    monkeypatch.setattr(jobs_routes, "_stamp_job", lambda *a, **k: None)
    monkeypatch.setattr("web.api.org_isolation.resolve_clips_dir", lambda *_: str(tmp_path))
    monkeypatch.setattr(jobs_routes, "_validate_linear_source", lambda *a, **k: None)

    app = FastAPI()
    app.include_router(jobs_routes.router)
    app.dependency_overrides[jobs_routes.require_member] = lambda: None
    client = TestClient(app)

    resp = client.post(
        "/api/jobs/pipeline",
        json={"clip_names": ["shot_01"], "alpha_method": "gvm"},
    )
    assert resp.status_code == 200
    (queued,) = queue.queue_snapshot
    assert queued.job_type.value == "inference"
    assert "alpha_method" not in queued.params


def test_openapi_api_ts_and_job_row_labels():
    assert "alpha_method" not in openapi_config.API_DESCRIPTION
    jobs_tag = next(t for t in openapi_config.TAG_METADATA if t["name"] == "jobs")
    assert "GVM" not in jobs_tag["description"]
    assert "VideoMaMa" not in jobs_tag["description"]

    api_ts = (ROOT / "web/frontend/lib/api.ts").read_text(encoding="utf-8")
    assert "alpha_method" not in api_ts

    job_row = (ROOT / "web/frontend/components/JobRow.tsx").read_text(encoding="utf-8")
    assert "gvm_alpha: 'GVM Alpha'" in job_row
    assert "videomama_alpha: 'VideoMaMa'" in job_row
