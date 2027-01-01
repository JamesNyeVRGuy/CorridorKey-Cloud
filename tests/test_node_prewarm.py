"""A node must never hold two copies of the model: the second runs jobs out of VRAM."""

from __future__ import annotations

import threading

import pytest

import backend.service as service_module
from web.node import agent as agent_module
from web.node.agent import NodeAgent


class FakeService:
    created: list[FakeService] = []

    def __init__(self):
        self.created.append(self)
        self.loads = 0

    def detect_device(self):
        return "cpu"

    def _get_engine(self):
        self.loads += 1
        return object()

    def scan_clips(self, _clips_dir):
        return []  # the job fails right after it has picked its service

    def unload_engines(self):
        pass


@pytest.fixture
def node(monkeypatch):
    FakeService.created = []
    monkeypatch.setattr(service_module, "CorridorKeyService", FakeService)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    agent = NodeAgent.__new__(NodeAgent)
    agent._gpu_indices = [0]
    agent._stop = threading.Event()
    agent._busy_gpus = {0}
    agent._busy_lock = threading.Lock()
    agent._job_runs = {}
    return agent


JOB = {"id": "j1", "job_type": "inference", "clip_name": "clip"}


def test_first_job_uses_the_prewarmed_model(node, tmp_path):
    node._prewarm()
    with pytest.raises(RuntimeError, match="not found"):
        node._run_single_gpu(JOB, str(tmp_path))
    assert len(FakeService.created) == 1

    # The first job takes the model with it, so the next one starts fresh.
    with pytest.raises(RuntimeError, match="not found"):
        node._run_single_gpu(JOB, str(tmp_path))
    assert len(FakeService.created) == 2


def test_gpu_memory_is_released_after_a_failed_job(node, monkeypatch):
    events = []
    monkeypatch.setattr(node, "_process_job", lambda *_: (_ for _ in ()).throw(RuntimeError("oom")))
    monkeypatch.setattr(node, "_report_result", lambda _id, status, *_: events.append(status))
    monkeypatch.setattr(node, "_release_gpu_memory", lambda: events.append(("release", set(node._busy_gpus))))
    node._process_job_on_gpu(JOB, 0)
    # Memory is freed before the GPU is offered to another job.
    assert events == ["failed", ("release", {0})]
    assert node._busy_gpus == set()


@pytest.mark.parametrize(("gpus", "prewarms"), [([0], 1), ([0, 1], 0)])
def test_prewarm_only_with_a_single_gpu(node, monkeypatch, gpus, prewarms):
    calls = []
    node._gpu_indices = gpus
    node.main_url = "http://server"
    node.name, node.node_id, node.shared_storage = "node", "n1", None
    monkeypatch.setattr(agent_module.config, "PREWARM", True)
    monkeypatch.setattr(agent_module, "sync_weights", lambda *_: node._stop.set())
    monkeypatch.setattr(node, "_check_gpu_compatibility", lambda: True)
    monkeypatch.setattr(node, "_prewarm", lambda: calls.append(1))
    monkeypatch.setattr(node, "_heartbeat_loop", lambda: None)
    node.run()
    assert len(calls) == prewarms
