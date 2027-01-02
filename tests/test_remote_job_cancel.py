"""Cancelling a job that runs on a remote node must stop it, and it must stay cancelled."""

from __future__ import annotations

import queue as queue_module
import threading
import time
from types import SimpleNamespace

import fakeredis
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import web.shared.gpu_subprocess  # noqa: F401 - imported lazily by the node agent
from backend.errors import JobCancelledError
from backend.job_queue import GPUJob, JobStatus, JobType
from web.api import reaper
from web.api.nodes import NodeInfo
from web.api.routes import nodes as nodes_routes
from web.node import agent as agent_module
from web.node.agent import NodeAgent

NODE = "node-a"


@pytest.fixture(params=["memory", "redis"])
def server(request, monkeypatch):
    """The real node routes over each real queue backend, with one registered node."""
    if request.param == "redis":
        client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        monkeypatch.setattr("web.api.redis_client._client", client)
        monkeypatch.setattr("web.api.redis_client._REDIS_URL", "redis://fake:6379/0")
        import web.api.redis_client as rc

        rc._script_shas.clear()
        from web.api.redis_state import RedisJobState, RedisNodeState

        jobs, nodes = RedisJobState(), RedisNodeState()
    else:
        from web.api.state import InMemoryJobState, InMemoryNodeState

        jobs, nodes = InMemoryJobState(), InMemoryNodeState()

    nodes.register(NodeInfo(node_id=NODE, name="a", host="10.0.0.1"))
    failures: list[str] = []
    monkeypatch.setattr("web.api.node_reputation.record_job_failed", failures.append)
    monkeypatch.setattr("web.api.node_reputation.record_security_warning", lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: jobs)
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: nodes)
    monkeypatch.setattr(nodes_routes, "get_service", lambda: None)
    monkeypatch.setattr(nodes_routes, "_node_clips_dir", lambda *_a, **_k: "")
    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "_reject_node_takeover", lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "_get_node_owner_id", lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "_restore_node_config", lambda *_a: None)

    app = FastAPI()
    app.include_router(nodes_routes.router)
    http = TestClient(app)

    def start_job(claimer=NODE) -> GPUJob:
        jobs.submit(GPUJob(JobType.INFERENCE, f"shot-{claimer}", params={"inference_params": {}}))
        return jobs.claim_job(claimer)

    def progress(job, current=0, total=0):
        params = {"job_id": job.id, "current": current, "total": total}
        return http.post(f"/api/nodes/{NODE}/job-progress", params=params).json()["status"]

    def result(job, status):
        body = {"job_id": job.id, "status": status}
        return http.post(f"/api/nodes/{NODE}/job-result", json=body)

    def register(**extra):
        body = {"node_id": NODE, "name": "a", "host": "h", "vram_total_gb": 24, **extra}
        response = http.post("/api/nodes/register", json=body)
        assert response.status_code == 200, response.text

    return SimpleNamespace(
        jobs=jobs,
        nodes=nodes,
        failures=failures,
        start_job=start_job,
        progress=progress,
        result=result,
        register=register,
        status=lambda job: jobs.find_job_by_id(job.id).status,
    )


def test_node_is_told_to_stop_a_cancelled_job(server):
    job = server.start_job()
    assert server.progress(job, 1, 10) == "ok"
    server.jobs.cancel_job(server.jobs.find_job_by_id(job.id))
    assert server.progress(job) == "cancelled"  # the cancel check
    assert server.progress(job, 2, 10) == "cancelled"  # an ordinary frame report


def test_older_node_reporting_its_cancel_as_failed_still_cancels(server):
    job = server.start_job()
    server.jobs.cancel_job(server.jobs.find_job_by_id(job.id))
    server.result(job, "failed")
    assert server.status(job) == JobStatus.CANCELLED
    assert server.failures == []


def test_real_failures_and_late_completions_keep_their_status(server):
    failed = server.start_job()
    server.result(failed, "failed")
    assert server.status(failed) == JobStatus.FAILED

    done = server.start_job()
    server.jobs.cancel_job(server.jobs.find_job_by_id(done.id))
    server.result(done, "completed")
    assert server.status(done) == JobStatus.COMPLETED


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("why", ["dead", "stalled"])
def test_reaper_requeues_only_jobs_nobody_cancelled(server, monkeypatch, why, cancel):
    job = server.start_job()
    if cancel:
        server.jobs.cancel_job(server.jobs.find_job_by_id(job.id))
    if why == "dead":
        nodes = SimpleNamespace(get_node=lambda _id: None)
    else:
        nodes = SimpleNamespace(get_node=lambda _id: SimpleNamespace(is_alive=True), set_idle=lambda _id: None)
        later = time.time() + reaper._STALL_TIMEOUT + 60
        monkeypatch.setattr(reaper, "time", SimpleNamespace(time=lambda: later))

    reaper._reap_once(server.jobs, nodes)

    assert server.status(job) == (JobStatus.CANCELLED if cancel else JobStatus.QUEUED)
    assert server.jobs.running_jobs == []
    assert server.failures == [NODE]


def test_restarted_node_gives_its_jobs_back(server):
    kept = server.start_job()
    other = server.start_job("node-b")
    server.register(restarted=True)
    assert server.status(kept) == JobStatus.QUEUED
    assert server.status(other) == JobStatus.RUNNING
    assert server.failures == []


def test_restarted_node_does_not_revive_a_cancelled_job(server):
    job = server.start_job()
    server.jobs.cancel_job(server.jobs.find_job_by_id(job.id))
    server.register(restarted=True)
    assert server.status(job) == JobStatus.CANCELLED


def test_restarted_node_without_jobs_is_idle(server):
    server.nodes.set_busy(NODE, "gone-job")
    server.register(restarted=True)
    assert server.nodes.get_node(NODE).status == "online"


def _before_requeue(server, monkeypatch, action):
    """Run *action* after release_job looked for a cancel and before the job goes back to the queue."""
    requeue = server.jobs.requeue_job

    def late(job):
        action(server.jobs.find_job_by_id(job.id))
        return requeue(job)

    monkeypatch.setattr(server.jobs, "requeue_job", late)


def test_job_finished_just_before_it_is_taken_away_stays_finished(server, monkeypatch):
    sent = []
    monkeypatch.setattr(reaper.manager, "send_job_status", lambda _id, status, **_k: sent.append(status))
    job = server.start_job()
    _before_requeue(server, monkeypatch, server.jobs.complete_job)
    reaper._reap_once(server.jobs, SimpleNamespace(get_node=lambda _id: None))
    assert server.status(job) == JobStatus.COMPLETED
    assert server.jobs.queue_snapshot == []
    assert sent == []
    assert server.failures == []


def test_cancel_just_before_the_requeue_still_cancels(server, monkeypatch):
    job = server.start_job()
    _before_requeue(server, monkeypatch, server.jobs.cancel_job)
    # Also what the worker does when every GPU turned out to be busy.
    assert reaper.release_job(server.jobs, job) == JobStatus.CANCELLED
    assert server.status(job) == JobStatus.CANCELLED
    assert server.jobs.running_jobs == []


def test_reregistering_a_live_node_keeps_its_job(server):
    job = server.start_job()
    server.register()
    assert server.status(job) == JobStatus.RUNNING


# --- Node side ---


@pytest.fixture
def node():
    agent = NodeAgent.__new__(NodeAgent)
    agent.node_id = NODE
    agent.tray = None
    agent._gpu_indices = [0, 1]
    agent._busy_gpus = {0}
    agent._busy_lock = threading.Lock()
    agent._job_runs = {}
    agent.results = []
    agent._report_result = lambda job_id, status, *_a, **_k: agent.results.append((job_id, status))
    return agent


def test_node_reports_a_stopped_job_as_cancelled(node):
    def stop(*_a):
        raise JobCancelledError("clip", 3)

    node._process_job = stop
    node._process_job_on_gpu({"id": "j1"}, 0)
    assert node.results == [("j1", "cancelled")]
    assert node._busy_gpus == set()


def test_lost_progress_report_does_not_cancel_the_job(node):
    def offline(*_a, **_k):
        raise httpx.ConnectError("offline")

    node._api = offline
    assert node._report_progress("j1", 1, 10) is True


def test_multi_gpu_node_stops_its_worker_on_cancel(node, monkeypatch):
    messages = [{"status": "ready"}, {"status": "progress", "current": 1, "total": 10}, {"status": "completed"}]

    class Worker:
        def __init__(self, **_k):
            self.terminated = False
            workers.append(self)

        def start(self):
            pass

        def join(self, timeout=None):
            pass

        def is_alive(self):
            return not self.terminated

        def terminate(self):
            self.terminated = True

    class Queue(queue_module.Queue):
        def __init__(self):
            super().__init__()
            if not queues:  # the first is the task queue
                queues.append(self)
                return
            for message in messages:
                self.put(message)

    workers: list[Worker] = []
    queues: list[Queue] = []
    monkeypatch.setattr(agent_module, "_mp", SimpleNamespace(Queue=Queue, Process=Worker))
    node._report_progress = lambda *_a, **_k: False

    with pytest.raises(JobCancelledError):
        node._run_subprocess_gpu({"id": "j1", "clip_name": "clip"}, "/tmp", 0)
    assert workers[0].terminated


@pytest.mark.parametrize("restarted", [True, False])
def test_node_says_whether_it_just_started(node, monkeypatch, restarted):
    sent = {}
    node.name, node.shared_storage = "a", None
    node._host_ip = lambda: "h"
    monkeypatch.setattr(agent_module, "enumerate_gpus", lambda: [])

    def api(_method, _path, json):
        sent.update(json)
        return httpx.Response(200, json={}, request=httpx.Request("POST", "http://server"))

    node._api = api
    assert node._register(restarted=restarted)
    assert sent["restarted"] is restarted
