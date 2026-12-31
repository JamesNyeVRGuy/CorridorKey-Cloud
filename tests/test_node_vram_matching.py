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
