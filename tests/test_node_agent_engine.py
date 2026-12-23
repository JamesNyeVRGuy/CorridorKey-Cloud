"""Node behavior after the server switches to CorridorKey 2.0 only."""

from __future__ import annotations

import threading
import time

from backend.job_queue import GPUJob, GPUJobQueue, JobType
from web.node.agent import NodeAgent


def _agent() -> NodeAgent:
    agent = NodeAgent.__new__(NodeAgent)
    agent._stop = threading.Event()
    agent._busy_gpus = set()
    agent._busy_lock = threading.Lock()
    return agent


def test_register_payload_does_not_advertise_engine_routing(monkeypatch):
    from web.node import agent as agent_module

    captured = {}
    monkeypatch.setattr(
        agent_module,
        "enumerate_gpus",
        lambda: [type("GPU", (), {"index": 0, "name": "gpu", "vram_total_gb": 24, "vram_free_gb": 20})()],
    )
    node = NodeAgent.__new__(NodeAgent)
    node._gpu_indices = [0]
    node.node_id = "node-a"
    node.name = "node"
    node.shared_storage = None
    node.tray = None
    node._model_compiled = False
    node._host_ip = lambda: "127.0.0.1"

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {}

    def api(_method, _path, **kwargs):
        captured.update(kwargs["json"])
        return Response()

    node._api = api
    assert node._register()
    assert "engines" not in captured


def test_queue_claims_jobs_without_engine_capability_filter():
    queue = GPUJobQueue()
    job = GPUJob(JobType.INFERENCE, "clip", params={"inference_params": {"engine": "v1"}})
    queue.submit(job)
    assert queue.claim_job("legacy-node", engines=[]) is job


def test_claim_clears_only_transient_waiting_warning():
    queue = GPUJobQueue()
    job = GPUJob(JobType.INFERENCE, "clip", error_message="Waiting for a node with v2 engine capability")
    queue.submit(job)
    assert queue.claim_job("node") is job
    assert job.error_message is None


def test_node_info_null_engines_defaults_to_v2():
    from web.api.nodes import NodeInfo

    node = NodeInfo.from_dict({"node_id": "legacy", "name": "legacy", "host": "localhost", "engines": None})
    assert node.engines == ["v2"]


def test_process_jobs_no_longer_serialize_by_engine(monkeypatch):
    agent = _agent()
    started = []
    release = threading.Event()

    def fake_process(job, gpu):
        started.append(job["id"])
        release.wait(2)

    monkeypatch.setattr(agent, "_process_job", fake_process)
    a = threading.Thread(target=agent._process_job_on_gpu, args=({"id": "a", "engine": "v1"}, 0))
    b = threading.Thread(target=agent._process_job_on_gpu, args=({"id": "b", "engine": "v2"}, 1))
    a.start()
    b.start()
    deadline = time.monotonic() + 2
    while len(started) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert set(started) == {"a", "b"}
    release.set()
    a.join(5)
    b.join(5)


def test_worker_claim_backoff_waits():
    from web.api.worker import _wait_for_job_claim

    calls = []

    class StopEvent:
        def wait(self, timeout):
            calls.append(timeout)
            return False

    _wait_for_job_claim(StopEvent())
    assert calls == [0.5]
