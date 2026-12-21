"""Per-job engine handling in NodeAgent: engine resolution and the mixed-engine guard."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from backend.job_queue import GPUJob, GPUJobQueue, JobType
from web.node.agent import NodeAgent


def _agent() -> NodeAgent:
    a = NodeAgent.__new__(NodeAgent)
    a._engine_cond = threading.Condition()
    a._active_engine = None
    a._active_engine_jobs = 0
    a._stop = threading.Event()
    a._busy_gpus = set()
    a._busy_lock = threading.Lock()
    return a


class TestJobEngine:
    def test_default_follows_env(self, monkeypatch):
        monkeypatch.delenv("CK_ENGINE_VERSION", raising=False)
        assert NodeAgent._job_engine({"params": {}}) == "v1"
        monkeypatch.setenv("CK_ENGINE_VERSION", "v2")
        assert NodeAgent._job_engine({"params": {}}) == "v2"

    def test_top_level_wins_over_inference_params(self):
        job = {"engine": "v2", "params": {"inference_params": {"engine": "v1"}}}
        assert NodeAgent._job_engine(job) == "v2"

    def test_inference_params_engine(self):
        assert NodeAgent._job_engine({"params": {"inference_params": {"engine": "V2"}}}) == "v2"

    def test_invalid_engine_falls_back(self, monkeypatch):
        monkeypatch.delenv("CK_ENGINE_VERSION", raising=False)
        assert NodeAgent._job_engine({"engine": "v9", "params": None}) == "v1"

    def test_registration_advertises_verified_engines(self, monkeypatch):
        from web.node import agent as agent_module

        captured = {}
        monkeypatch.setattr(
            agent_module,
            "enumerate_gpus",
            lambda: [SimpleNamespace(index=0, name="gpu", vram_total_gb=24, vram_free_gb=20)],
        )
        monkeypatch.setattr(agent_module, "available_engines", lambda has_gpu: ["v2"] if has_gpu else [])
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

        def api(method, path, **kwargs):
            captured.update(kwargs["json"])
            return Response()

        node._api = api
        assert node._register()
        assert captured["engines"] == ["v2"]


class TestEngineGuard:
    def test_same_engine_runs_concurrently(self):
        a = _agent()
        assert a._acquire_engine("v1")
        assert a._acquire_engine("v1")
        a._release_engine()
        a._release_engine()
        assert a._active_engine is None

    def test_other_engine_waits_until_idle(self):
        a = _agent()
        assert a._acquire_engine("v1")
        started = threading.Event()
        result = []

        def other():
            started.set()
            result.append(a._acquire_engine("v2"))

        t = threading.Thread(target=other)
        t.start()
        started.wait(2)
        time.sleep(0.2)
        assert not result  # queued behind the running v1 job
        assert a._active_engine == "v1"
        a._release_engine()
        t.join(10)
        assert result == [True]
        assert a._active_engine == "v2"
        a._release_engine()

    def test_stop_aborts_waiting(self, monkeypatch):
        a = _agent()
        assert a._acquire_engine("v1")
        a._stop.set()
        assert a._acquire_engine("v2") is False
        assert a._active_engine_jobs == 1


def test_queue_skips_jobs_for_unadvertised_engines(monkeypatch):
    from backend.engine import ENGINE_ENV_VAR

    monkeypatch.delenv(ENGINE_ENV_VAR, raising=False)
    queue = GPUJobQueue()
    v2 = GPUJob(JobType.INFERENCE, "clip", params={"inference_params": {"engine": "v2"}})
    v1 = GPUJob(JobType.INFERENCE, "clip-v1", params={"inference_params": {"engine": "v1"}})
    queue.submit(v2)
    queue.submit(v1)

    claimed = queue.claim_job("node-v1", engines=["v1"])

    assert claimed is v1
    assert v2.status.value == "queued"


def test_queue_uses_server_engine_as_default_for_node_routing(monkeypatch):
    queue = GPUJobQueue()
    job = GPUJob(JobType.INFERENCE, "clip", params={})
    queue.submit(job)

    assert queue.claim_job("node-v1", engines=["v1"], default_engine="v2") is None
    assert job.status.value == "queued"


def test_empty_capability_does_not_filter_non_engine_jobs():
    queue = GPUJobQueue()
    inference = GPUJob(JobType.INFERENCE, "inference")
    extract = GPUJob(JobType.VIDEO_EXTRACT, "extract")
    queue.submit(inference)
    queue.submit(extract)
    claimed = queue.claim_job("local", engines=[])
    assert claimed is not None and claimed.id == extract.id


def test_claim_clears_only_transient_waiting_warning():
    queue = GPUJobQueue()
    waiting = GPUJob(JobType.INFERENCE, "waiting", error_message="Waiting for a node with v2 engine capability")
    real_error = GPUJob(JobType.INFERENCE, "real", error_message="Previous processing error")
    queue.submit(waiting)
    queue.submit(real_error)
    assert queue.claim_job("node", engines=["v1"], default_engine="v1") is waiting
    assert waiting.error_message is None
    assert queue.claim_job("node", engines=["v1"], default_engine="v1") is real_error
    assert real_error.error_message == "Previous processing error"


def test_legacy_register_without_engines_is_accepted_as_missing():
    from web.api.nodes import NodeInfo
    from web.api.routes.nodes import NodeRegisterRequest

    request = NodeRegisterRequest(node_id="legacy", name="legacy", host="localhost")
    assert request.engines is None
    legacy = NodeInfo.from_dict({"node_id": "legacy", "name": "legacy", "host": "localhost"})
    queue = GPUJobQueue()
    job = GPUJob(JobType.INFERENCE, "clip")
    queue.submit(job)
    assert queue.claim_job("legacy", engines=legacy.engines, default_engine="v1") is job


def test_node_info_null_engines_defaults_to_legacy_v1():
    from web.api.nodes import NodeInfo

    node = NodeInfo.from_dict({"node_id": "legacy", "name": "legacy", "host": "localhost", "engines": None})
    assert node.engines == ["v1"]


def test_process_job_on_gpu_serialises_engines(monkeypatch):
    a = _agent()
    order = []
    gate = threading.Event()

    def fake_process(job, gpu):
        order.append(("start", job["id"]))
        if job["id"] == "a":
            gate.wait(5)
        order.append(("end", job["id"]))

    monkeypatch.setattr(a, "_process_job", fake_process)
    ta = threading.Thread(target=a._process_job_on_gpu, args=({"id": "a", "engine": "v1"}, 0))
    tb = threading.Thread(target=a._process_job_on_gpu, args=({"id": "b", "engine": "v2"}, 1))
    ta.start()
    while ("start", "a") not in order:
        time.sleep(0.01)
    tb.start()
    time.sleep(0.2)
    assert ("start", "b") not in order
    gate.set()
    ta.join(10)
    tb.join(10)
    assert order == [("start", "a"), ("end", "a"), ("start", "b"), ("end", "b")]


def test_worker_claim_backoff_waits(monkeypatch):
    from web.api.worker import _wait_for_job_claim

    calls = []

    class StopEvent:
        def wait(self, timeout):
            calls.append(timeout)
            return False

    _wait_for_job_claim(StopEvent())
    assert calls == [0.5]


def test_registration_filters_unknown_engines():
    from web.api.routes.nodes import _registered_engines

    assert _registered_engines(["v1", "bogus", "v2"]) == ["v1", "v2"]


def test_waiting_capability_check_ignores_stale_or_other_org_nodes():
    from types import SimpleNamespace

    from web.api.routes.nodes import _node_can_serve_waiting_job

    job = GPUJob(JobType.INFERENCE, "clip", org_id="org-a")
    stale = SimpleNamespace(
        is_alive=False,
        can_accept_jobs=True,
        engines=["v2"],
        accepts_job_type=lambda _job_type: True,
        visibility="private",
        org_id="org-a",
    )
    other_org = SimpleNamespace(
        is_alive=True,
        can_accept_jobs=True,
        engines=["v2"],
        accepts_job_type=lambda _job_type: True,
        visibility="private",
        org_id="org-b",
    )
    assert not _node_can_serve_waiting_job(stale, job, "v2")
    assert not _node_can_serve_waiting_job(other_org, job, "v2")


def test_waiting_job_visibility_does_not_cross_orgs():
    from types import SimpleNamespace

    from web.api.routes.nodes import _job_visible_to_node

    job = GPUJob(JobType.INFERENCE, "clip", org_id="org-b")
    poller = SimpleNamespace(visibility="private", org_id="org-a")
    assert not _job_visible_to_node(job, poller)


@pytest.mark.parametrize("engine", ["v1", "v2"])
def test_run_single_gpu_passes_engine(monkeypatch, tmp_path, engine):
    """The job's engine lands in InferenceParams.engine for run_inference."""
    import backend.service as svc_mod

    captured = {}

    class FakeClip:
        name = "c"

    class FakeService:
        def detect_device(self):
            pass

        def scan_clips(self, d):
            return [FakeClip()]

        def run_inference(self, clip, params, **kw):
            captured["engine"] = params.engine

        def unload_engines(self):
            pass

    monkeypatch.setattr(svc_mod, "CorridorKeyService", FakeService)
    a = _agent()
    a._gpu_indices = [0]
    job = {"id": "j", "job_type": "inference", "clip_name": "c", "engine": engine, "params": {}}
    a._run_single_gpu(job, str(tmp_path))
    assert captured["engine"] == engine
