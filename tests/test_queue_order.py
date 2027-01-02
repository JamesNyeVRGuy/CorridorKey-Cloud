"""Jobs run by priority, then oldest first, with both job stores."""

from __future__ import annotations

import itertools
import json
import time
from types import SimpleNamespace

import fakeredis
import pytest
from fastapi import HTTPException

from backend.job_queue import GPUJob, JobStatus, JobType
from web.api import redis_state
from web.api.routes import jobs as jobs_routes
from web.api.state import InMemoryJobState

HOUR_NS = 3600 * 10**9


@pytest.fixture
def clock(monkeypatch):
    """Time in ns for the Redis store; every job arrives 50 us after the previous one."""
    now = SimpleNamespace(ns=1_800_000_000 * 10**9)

    def time_ns():
        now.ns += 50_000
        return now.ns

    monkeypatch.setattr(redis_state.time, "time_ns", time_ns)
    return now


@pytest.fixture(params=["mem", "redis"])
def queue(request, monkeypatch, clock):
    if request.param == "mem":
        return InMemoryJobState()
    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_state, "get_redis", lambda: r)
    monkeypatch.setattr(redis_state, "run_script", lambda n, s, keys, args: r.eval(s, len(keys), *keys, *args))
    return redis_state.RedisJobState()


def _add(queue, name: str, priority: int = 0) -> GPUJob:
    job = GPUJob(JobType.INFERENCE, name, priority=priority)
    assert queue.submit(job)
    return job


def _claim_all(queue) -> list[str]:
    names = []
    for i in itertools.count():
        job = queue.claim_job(f"n{i}")
        if job is None:
            return names
        names.append(job.clip_name)


def _listed(queue) -> list[str]:
    return [j.clip_name for j in queue.queue_snapshot]


def test_oldest_first(queue):
    names = [f"c{i}" for i in range(40)]
    for name in names:
        _add(queue, name)
    assert queue.next_job().clip_name == "c0"
    assert _listed(queue) == names
    assert _claim_all(queue) == names


def test_priority_beats_age(queue, clock):
    _add(queue, "old low", -1)
    _add(queue, "old")
    clock.ns += 48 * HOUR_NS
    _add(queue, "urgent", 5)
    _add(queue, "new")
    assert _claim_all(queue) == ["urgent", "old", "new", "old low"]


def test_requeued_job_goes_first_in_its_priority(queue, clock):
    _add(queue, "a")
    job = queue.claim_job("n1")
    _add(queue, "b")
    clock.ns += HOUR_NS
    _add(queue, "urgent", 1)
    queue.requeue_job(job)
    assert _claim_all(queue) == ["urgent", "a", "b"]


def test_requeue_rejects_snapshot_after_finish(queue):
    job = _add(queue, "a")
    claimed = queue.claim_job("n1")
    stale = GPUJob.from_dict(claimed.to_dict())
    assert queue.complete_job(claimed)
    assert queue.requeue_job(stale) is False
    current = queue.find_job_by_id(job.id)
    assert current.status == JobStatus.COMPLETED
    assert queue.queue_snapshot == []


def test_requeue_rejects_snapshot_after_claim_changes(queue):
    job = _add(queue, "a")
    claimed = queue.claim_job("n1")
    stale = GPUJob.from_dict(claimed.to_dict())
    assert queue.requeue_job(claimed)
    latest = queue.claim_job("n2")
    assert queue.requeue_job(stale) is False
    assert latest.claimed_by == "n2"
    assert queue.find_job_by_id(job.id).status == JobStatus.RUNNING


def test_requeue_rejects_snapshot_after_the_same_node_claimed_again(queue, monkeypatch):
    job = _add(queue, "a")
    now = time.time()
    monkeypatch.setattr("time.time", lambda: now)
    stale = GPUJob.from_dict(queue.claim_job("n1").to_dict())
    assert queue.requeue_job(GPUJob.from_dict(stale.to_dict()))
    monkeypatch.setattr("time.time", lambda: now + 0.1)
    assert queue.claim_job("n1").id == job.id
    assert queue.requeue_job(stale) is False
    assert queue.find_job_by_id(job.id).status == JobStatus.RUNNING
    assert queue.queue_snapshot == []


def test_requeue_updates_the_snapshot_it_was_given(queue):
    _add(queue, "a")
    snapshot = GPUJob.from_dict(queue.claim_job("n1").to_dict())
    assert queue.requeue_job(snapshot)
    assert (snapshot.status, snapshot.claimed_by) == (JobStatus.QUEUED, None)


def test_changing_the_priority_reorders(queue):
    jobs = [_add(queue, n) for n in "abc"]
    assert queue.set_job_priority(jobs[1].id, 3)
    assert queue.find_job_by_id(jobs[1].id).priority == 3
    assert _listed(queue) == ["b", "a", "c"]
    assert queue.set_job_priority(jobs[1].id, 0)
    assert _listed(queue) == ["a", "c", "b"]


def test_priority_of_a_claimed_or_unknown_job_stays(queue):
    job = _add(queue, "a")
    queue.claim_job("n1")
    assert not queue.set_job_priority(job.id, 3)
    assert not queue.set_job_priority("nope", 3)
    running = queue.find_job_by_id(job.id)
    assert (running.priority, running.status.value, running.claimed_by) == (0, "running", "n1")
    assert queue.queue_snapshot == []


def test_priority_route(queue, monkeypatch):
    monkeypatch.setattr(jobs_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(jobs_routes, "_check_job_ownership", lambda *a: None)
    _add(queue, "a")
    job = _add(queue, "b")
    jobs_routes.set_job_priority(job.id, 1, None)
    assert _listed(queue) == ["b", "a"]
    queue.claim_job("n1")
    with pytest.raises(HTTPException) as exc:
        jobs_routes.set_job_priority(job.id, 2, None)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("start", range(4))
@pytest.mark.parametrize("position", [-1, 0, 1, 2, 3, 9])
def test_move_to_position(queue, start, position):
    jobs = [_add(queue, n) for n in "abcd"]
    expected = [n for n in "abcd" if n != "abcd"[start]]
    expected.insert(max(0, position), "abcd"[start])
    assert queue.move_job(jobs[start].id, position)
    assert _listed(queue) == expected
    assert not queue.move_job("nope", 0)


def test_jobs_queued_before_the_update_still_run(monkeypatch, clock):
    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_state, "get_redis", lambda: r)
    monkeypatch.setattr(redis_state, "run_script", lambda n, s, keys, args: r.eval(s, len(keys), *keys, *args))
    queue = redis_state.RedisJobState()
    old = GPUJob(JobType.INFERENCE, "old")
    r.set(f"ck:job:{old.id}", json.dumps(old.to_dict()))
    r.zadd("ck:queue", {old.id: -(clock.ns - HOUR_NS)})
    _add(queue, "new")
    assert _claim_all(queue) == ["old", "new"]
