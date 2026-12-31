"""Tests for small-GPU node registration, VRAM requirements, and job claim filtering."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.vram import (
    DEFAULT_MIN_NODE_VRAM_GB,
    VRAM_TOLERANCE_GB,
    get_min_node_vram_gb,
    job_min_vram_gb,
    node_vram_for_gpu,
    vram_meets_requirement,
)
from web.api.nodes import GPUSlot, NodeInfo
from web.api.routes import nodes as nodes_routes
from web.api.state import create_in_memory_backend


def _make_app(monkeypatch):
    backend = create_in_memory_backend()
    monkeypatch.setattr("web.api.routes.nodes.get_node_state", lambda: backend.nodes)
    monkeypatch.setattr("web.api.routes.nodes.get_queue", lambda: backend.jobs)
    monkeypatch.setattr("web.api.routes.nodes.manager.send_node_update", lambda *a, **k: None)
    monkeypatch.setattr("web.api.routes.nodes.manager.send_node_offline", lambda *a, **k: None)
    monkeypatch.setattr("web.api.routes.nodes._restore_node_config", lambda *a, **k: None)
    monkeypatch.setattr("web.api.node_reputation.record_security_warning", lambda *a, **k: None)
    monkeypatch.setattr("web.api.routes.nodes._is_user_banned", lambda *a, **k: False)
    app = FastAPI()
    app.include_router(nodes_routes.router)
    return TestClient(app), backend


class TestVRAMHelpers:
    def test_defaults_and_env_override(self, monkeypatch):
        monkeypatch.delenv("CK_MIN_NODE_VRAM_GB", raising=False)
        assert get_min_node_vram_gb() == DEFAULT_MIN_NODE_VRAM_GB == 4.0

        monkeypatch.setenv("CK_MIN_NODE_VRAM_GB", "10")
        assert get_min_node_vram_gb() == 10.0

        monkeypatch.setenv("CK_MIN_NODE_VRAM_GB", "0")
        assert get_min_node_vram_gb() == 0.0

    def test_tolerance(self):
        assert VRAM_TOLERANCE_GB == 0.3
        assert vram_meets_requirement(3.8, 4.0) is True
        assert vram_meets_requirement(3.7, 4.0) is True
        assert vram_meets_requirement(3.69, 4.0) is False
        assert vram_meets_requirement(3.5, 4.0) is False
        assert vram_meets_requirement(5.7, 6.0) is True
        assert vram_meets_requirement(5.6, 6.0) is False
        assert vram_meets_requirement(9.7, 10.0) is True
        assert vram_meets_requirement(9.6, 10.0) is False
        assert vram_meets_requirement(0.0, 0.0) is True

    def test_node_vram_for_gpu(self):
        multi = NodeInfo(
            node_id="m1",
            name="multi",
            host="127.0.0.1",
            gpus=[
                GPUSlot(index=0, name="GTX 1650", vram_total_gb=4.0),
                GPUSlot(index=1, name="RTX 4090", vram_total_gb=24.0),
            ],
            vram_total_gb=4.0,
        )
        assert node_vram_for_gpu(multi, 0) == 4.0
        assert node_vram_for_gpu(multi, 1) == 24.0
        # Absent or unknown gpu_index falls back to the smallest registered GPU, never a larger one.
        assert node_vram_for_gpu(multi, None) == 4.0
        assert node_vram_for_gpu(multi, 99) == 4.0
        assert node_vram_for_gpu(multi, -1) == 4.0

        # Zero-VRAM slot must not disable filtering by shadowing a valid card.
        with_zero = NodeInfo(
            node_id="z1",
            name="with-zero",
            host="127.0.0.1",
            gpus=[
                GPUSlot(index=0, name="unknown", vram_total_gb=0.0),
                GPUSlot(index=1, name="RTX 3060", vram_total_gb=12.0),
            ],
        )
        assert node_vram_for_gpu(with_zero, 0) == 12.0
        assert node_vram_for_gpu(with_zero, None) == 12.0

        legacy = NodeInfo(node_id="l1", name="legacy", host="127.0.0.1", vram_total_gb=8.0)
        assert node_vram_for_gpu(legacy, None) == 8.0
        assert node_vram_for_gpu(legacy, 2) == 8.0

        no_vram = NodeInfo(node_id="n1", name="no-vram", host="127.0.0.1", vram_total_gb=0.0)
        assert node_vram_for_gpu(no_vram, None) is None

    def test_job_min_vram_gb_rules(self):
        assert job_min_vram_gb("gvm_alpha") == 10.0
        assert job_min_vram_gb("videomama_alpha") == 10.0
        assert job_min_vram_gb("inference", 1920, 1080) == 4.0
        assert job_min_vram_gb("inference", 2560, 1440) == 4.0
        # Orientation-independent: portrait 1440x2560 fits the 1440p pixel budget.
        assert job_min_vram_gb("inference", 1440, 2560) == 4.0
        assert job_min_vram_gb("inference", 2561, 1440) == 6.0
        assert job_min_vram_gb("inference", 3840, 2160) == 6.0
        # Unknown resolution defaults to 6 GB (safe).
        assert job_min_vram_gb("inference", None, None) == 6.0
        assert job_min_vram_gb("inference", 0, 1080) == 6.0
        assert job_min_vram_gb("preview_reprocess") == 0.0
        assert job_min_vram_gb("video_extract") == 0.0
        assert job_min_vram_gb("video_stitch") == 0.0


class TestNodeRegistrationVRAM:
    def test_accepts_3_8_gb_rejects_3_5_gb_by_default(self, monkeypatch):
        monkeypatch.delenv("CK_MIN_NODE_VRAM_GB", raising=False)
        client, _ = _make_app(monkeypatch)

        ok = client.post(
            "/api/nodes/register",
            json={"node_id": "n-38", "name": "card-38", "host": "127.0.0.1", "vram_total_gb": 3.8},
        )
        assert ok.status_code == 200, ok.text

        bad = client.post(
            "/api/nodes/register",
            json={"node_id": "n-35", "name": "card-35", "host": "127.0.0.1", "vram_total_gb": 3.5},
        )
        assert bad.status_code == 403
        detail = bad.json()["detail"]
        assert "GVM" not in detail
        assert "4GB" in detail

    def test_env_override_and_zero_disables(self, monkeypatch):
        client, _ = _make_app(monkeypatch)

        monkeypatch.setenv("CK_MIN_NODE_VRAM_GB", "10")
        rejected = client.post(
            "/api/nodes/register",
            json={"node_id": "n-8", "name": "card-8", "host": "127.0.0.1", "vram_total_gb": 8.0},
        )
        assert rejected.status_code == 403
        assert "10GB" in rejected.json()["detail"]
        assert "GVM" not in rejected.json()["detail"]

        monkeypatch.setenv("CK_MIN_NODE_VRAM_GB", "0")
        allowed = client.post(
            "/api/nodes/register",
            json={"node_id": "n-2", "name": "card-2", "host": "127.0.0.1", "vram_total_gb": 2.0},
        )
        assert allowed.status_code == 200, allowed.text

    def test_multi_gpu_registers_when_one_card_qualifies(self, monkeypatch):
        monkeypatch.delenv("CK_MIN_NODE_VRAM_GB", raising=False)
        client, _ = _make_app(monkeypatch)

        resp = client.post(
            "/api/nodes/register",
            json={
                "node_id": "n-mixed",
                "name": "mixed",
                "host": "127.0.0.1",
                "gpus": [
                    {"index": 0, "name": "small", "vram_total_gb": 2.0, "vram_free_gb": 2.0},
                    {"index": 1, "name": "ok", "vram_total_gb": 4.0, "vram_free_gb": 4.0},
                ],
                "vram_total_gb": 2.0,
            },
        )
        assert resp.status_code == 200, resp.text


class TestGPUJobMinVRAM:
    def test_serialization_and_legacy_json(self):
        from backend.job_queue import GPUJob, JobType

        job = GPUJob(job_type=JobType.INFERENCE, clip_name="shot1", min_vram_gb=6.0)
        data = job.to_dict()
        assert data["min_vram_gb"] == 6.0
        restored = GPUJob.from_dict(data)
        assert restored.min_vram_gb == 6.0

        # Legacy JSON stored before min_vram_gb existed loads with 0.
        legacy_data = {k: v for k, v in data.items() if k != "min_vram_gb"}
        legacy = GPUJob.from_dict(legacy_data)
        assert legacy.min_vram_gb == 0

    def test_set_job_min_vram_uses_dimensions_only_for_inference(self, monkeypatch):
        from backend.job_queue import GPUJob, JobType
        from web.api.routes.clips import set_job_min_vram

        probed = []

        def fake_dims(clip):
            probed.append(clip)
            return clip

        monkeypatch.setattr("web.api.routes.clips._clip_dimensions", fake_dims)

        gvm = GPUJob(JobType.GVM_ALPHA, "c1")
        assert set_job_min_vram(gvm, (3840, 2160)) == 10.0
        assert gvm.min_vram_gb == 10.0
        assert probed == []  # no probe for matte jobs

        vm = GPUJob(JobType.VIDEOMAMA_ALPHA, "c2")
        assert set_job_min_vram(vm, (1920, 1080)) == 10.0
        assert probed == []

        ext = GPUJob(JobType.VIDEO_EXTRACT, "c3")
        assert set_job_min_vram(ext, (3840, 2160)) == 0.0
        assert probed == []

        portrait_1440p = GPUJob(JobType.INFERENCE, "c4")
        assert set_job_min_vram(portrait_1440p, (1440, 2560)) == 4.0
        assert portrait_1440p.min_vram_gb == 4.0

        uhd = GPUJob(JobType.INFERENCE, "c5")
        assert set_job_min_vram(uhd, (3840, 2160)) == 6.0

        unknown = GPUJob(JobType.INFERENCE, "c6")
        assert set_job_min_vram(unknown, None) == 6.0

    def test_waiting_message_when_only_small_nodes_connected(self, monkeypatch):
        from backend.job_queue import _WAITING_ENGINE_PREFIX, GPUJob, JobType
        from web.api.routes.jobs import _stamp_job

        backend = create_in_memory_backend()
        backend.nodes.register(
            NodeInfo(node_id="small", name="small", host="127.0.0.1", vram_total_gb=4.0, vram_free_gb=4.0)
        )
        monkeypatch.setattr("web.api.routes.jobs.get_node_state", lambda: backend.nodes)
        monkeypatch.setattr("web.api.worker.get_local_gpu_enabled", lambda: False)
        monkeypatch.setattr("web.api.routes.clips._clip_dimensions", lambda clip: clip)

        gvm = GPUJob(JobType.GVM_ALPHA, "shot-gvm")
        _stamp_job(gvm, None, clip=(1920, 1080))
        assert gvm.min_vram_gb == 10.0
        assert gvm.error_message == f"{_WAITING_ENGINE_PREFIX}at least 10 GB VRAM"

        hd = GPUJob(JobType.INFERENCE, "shot-1080p")
        _stamp_job(hd, None, clip=(1920, 1080))
        assert hd.min_vram_gb == 4.0
        assert hd.error_message is None

    def test_retry_failed_shards_preserves_min_vram(self):
        from backend.job_queue import GPUJob, GPUJobQueue, JobType

        q = GPUJobQueue()
        shard = GPUJob(
            job_type=JobType.INFERENCE,
            clip_name="shot4k",
            shard_group="sg-1",
            shard_index=0,
            shard_total=1,
            min_vram_gb=6.0,
        )
        assert q.submit(shard)
        claimed = q.claim_job("local")
        q.fail_job(claimed, "boom")
        retried = q.retry_failed_shards("sg-1")
        assert len(retried) == 1
        assert retried[0].min_vram_gb == 6.0

    def test_requeue_preserves_min_vram(self):
        from backend.job_queue import GPUJob, GPUJobQueue, JobType

        q = GPUJobQueue()
        job = GPUJob(job_type=JobType.INFERENCE, clip_name="shot4k", min_vram_gb=6.0)
        assert q.submit(job)
        claimed = q.claim_job("node-1")
        q.requeue_job(claimed)
        queued = q.next_job()
        assert queued is not None
        assert queued.min_vram_gb == 6.0

