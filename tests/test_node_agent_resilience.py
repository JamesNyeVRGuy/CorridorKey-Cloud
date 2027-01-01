"""The agent riding out a server update: retries, refused requests, job results."""

from __future__ import annotations

import logging
import threading

import httpx
import pytest

from web.node import agent as agent_mod
from web.node import file_transfer as transfer_mod
from web.node.agent import NodeAgent

TOKEN = "fake-env-token"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class Stop:
    """A stop event whose waits only advance the clock."""

    def __init__(self, clock):
        self.clock = clock
        self.waits = []
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        self.waits.append(seconds)
        self.clock.now += seconds
        return self.stopped


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(agent_mod.config, "AUTH_TOKEN", TOKEN)
    clock = Clock()
    monkeypatch.setattr(agent_mod.time, "monotonic", clock.monotonic)
    agent = NodeAgent.__new__(NodeAgent)
    agent.main_url = "http://server"
    agent.node_id = "n1"
    agent.tray = None
    agent.clock = clock
    agent._stop = Stop(clock)
    agent._busy_lock = threading.Lock()
    agent._busy_gpus = set()
    agent._job_runs = {}
    agent._check_gpu_ready = lambda *_: True
    agent.calls = []
    agent.replies = []

    def api(method, path, **_kwargs):
        agent.calls.append(path)
        reply = agent.replies.pop(0) if len(agent.replies) > 1 else agent.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(reply[0], json=reply[1])

    agent._api = api
    return agent


OK = (200, {"status": "ok"})
REFUSED = (401, {"detail": "Create a per-node token"})


def _errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), (500, {}), (503, {}), (401, {})])
def test_result_is_retried_until_the_server_takes_it(agent, caplog, failure):
    caplog.set_level("INFO")
    agent.replies = [failure, failure, failure, OK]
    agent._report_result("job-1", "completed")
    assert len(agent.calls) == 4
    assert agent._stop.waits == [2, 4, 8]
    assert "Reported job job-1 as completed" in caplog.text


def test_result_retries_stop_after_a_few_minutes(agent, caplog):
    agent.replies = [(500, {})]
    agent._report_result("job-1", "completed")
    assert 270 <= sum(agent._stop.waits) <= 300
    assert "Gave up reporting the result of job job-1 (HTTP 500)" in caplog.text


@pytest.mark.parametrize("status", [400, 403, 404, 422])
def test_rejected_result_is_not_retried(agent, caplog, status):
    agent.replies = [(status, {})]
    agent._report_result("job-1", "failed", "boom")
    assert len(agent.calls) == 1
    assert "rejected the result of job job-1" in caplog.text


def test_stopping_the_agent_ends_the_retries(agent):
    agent.replies = [(503, {})]
    agent._stop.stopped = True
    agent._report_result("job-1", "completed")
    assert len(agent.calls) == 1 and agent._stop.waits == []


@pytest.mark.parametrize("call", ["_heartbeat", "_poll_job"])
@pytest.mark.parametrize("status", [401, 403])
def test_refusal_is_logged_once_then_every_ten_minutes(agent, caplog, call, status):
    caplog.set_level("INFO")
    agent.replies = [(status, {"detail": "Create a per-node token"})]
    for _ in range(60):
        getattr(agent, call)()
        agent.clock.now += 10
    assert len(_errors(caplog)) == 1
    assert "Create a per-node token" in _errors(caplog)[0]
    getattr(agent, call)()
    assert len(_errors(caplog)) == 2
    assert TOKEN not in caplog.text

    agent.replies = [OK]
    for _ in range(3):
        getattr(agent, call)()
    assert caplog.text.count("accepts this node again") == 1


def test_heartbeat_and_poll_share_one_refusal_message(agent, caplog):
    caplog.set_level("INFO")
    agent.replies = [REFUSED]
    agent._heartbeat()
    agent._poll_job()
    assert len(_errors(caplog)) == 1
    agent.replies = [OK]
    agent._heartbeat()
    assert "accepts this node again" not in caplog.text  # the poll has not got through yet
    agent._poll_job()
    assert "accepts this node again" in caplog.text


def test_transfers_retry_a_500(monkeypatch):
    monkeypatch.setattr(transfer_mod, "_time", type("T", (), {"sleep": staticmethod(lambda _s: None)}))
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            response = httpx.Response(500, request=httpx.Request("GET", "http://server"))
            response.raise_for_status()
        return "done"

    assert transfer_mod._with_retry(flaky) == "done"
    assert len(calls) == 2


def test_listing_files_retries_a_500(monkeypatch):
    monkeypatch.setattr(transfer_mod._time, "sleep", lambda _s: None)
    replies = [httpx.Response(500), httpx.Response(200, json={"directory": "Frames", "files": ["0001.png"]})]
    client = httpx.Client
    monkeypatch.setattr(
        transfer_mod.httpx,
        "Client",
        lambda **kw: client(transport=httpx.MockTransport(lambda _request: replies.pop(0)), **kw),
    )
    transfer = transfer_mod.FileTransfer("http://server", "n1", auth_token=TOKEN)
    transfer.set_job_id("job-1", job_routes=True)
    assert transfer.list_files("job-1", "input") == ("Frames", ["0001.png"])
    assert replies == []


def test_late_result_is_dropped_when_another_gpu_runs_the_job_again(agent, caplog):
    """The server requeued the job while GPU 0 was still retrying; GPU 1 now runs it."""
    agent._release_gpu_memory = lambda: None
    agent._process_job = lambda job, _gpu: agent._report_result(job["id"], "completed")
    agent.replies = [(503, {})]
    wait = agent._stop.wait
    during_second_run = []

    def requeued_meanwhile(seconds):
        # A second run starts while the first is waiting, and is still going.
        def second_run(_job, _gpu):
            claimed.set()
            finish.wait(10)
            agent.replies = [OK]
            agent._report_result("job-1", "completed")

        if not during_second_run:
            agent._process_job = second_run
            run = threading.Thread(target=agent._process_job_on_gpu, args=({"id": "job-1"}, 1))
            during_second_run.append(run)
            run.start()
            assert claimed.wait(10)
        return wait(seconds)

    claimed, finish = threading.Event(), threading.Event()
    agent._stop.wait = requeued_meanwhile
    agent._process_job_on_gpu({"id": "job-1"}, 0)
    assert len(agent.calls) == 1
    assert "this node is running it again" in caplog.text
    finish.set()
    during_second_run[0].join(10)
    assert len(agent.calls) == 2  # the newer run reports as usual
    assert agent._job_runs == {}
