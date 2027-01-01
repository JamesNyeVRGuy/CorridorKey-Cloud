"""Tests for per-replica liveness heartbeats, local:<instance> claiming, and reaping."""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import fakeredis
import pytest

from backend.job_queue import GPUJob, JobStatus, JobType
from web.api import distributed, reaper, replica_liveness, worker
from web.api.nodes import NodeInfo
from web.api.redis_state import RedisJobState, RedisNodeState
from web.api.routes import jobs as jobs_routes
from web.api.routes import nodes_mgmt
from web.api.state import InMemoryJobState


@pytest.fixture()
def two_replicas(monkeypatch):
    """Two fakeredis clients sharing one server, wired as replica A (client_a) and B (client_b)."""
    server = fakeredis.FakeServer()
    client_a = fakeredis.FakeRedis(server=server, decode_responses=True)
    client_b = fakeredis.FakeRedis(server=server, decode_responses=True)

    import web.api.redis_client as rc

    rc._script_shas.clear()
    monkeypatch.setattr(rc, "_client", client_b)
    monkeypatch.setattr(rc, "_REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setattr(distributed, "shared_client", lambda: client_b)

    jobs = RedisJobState()
    nodes = RedisNodeState()
    status_events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        reaper.manager,
        "send_job_status",
        lambda job_id, status, **_kw: status_events.append((job_id, status)),
    )
    failures: list[str] = []
    monkeypatch.setattr("web.api.node_reputation.record_job_failed", failures.append)
    idle_calls: list[str] = []
    orig_set_idle = nodes.set_idle

    def spy_set_idle(node_id: str) -> None:
        idle_calls.append(node_id)
        orig_set_idle(node_id)

    nodes.set_idle = spy_set_idle

    return SimpleNamespace(
        server=server,
        client_a=client_a,
        client_b=client_b,
        jobs=jobs,
        nodes=nodes,
        status_events=status_events,
        failures=failures,
        idle_calls=idle_calls,
    )


def _submit_and_claim(jobs, claimer_id: str, job_type: JobType = JobType.INFERENCE, clip: str = "shot-1") -> GPUJob:
    job = GPUJob(job_type=job_type, clip_name=clip, params={})
    assert jobs.submit(job)
    claimed = jobs.claim_job(claimer_id)
    assert claimed is not None
    assert claimed.id == job.id
    return claimed


class TestLocalJobReaping:
    def test_dead_local_replica_job_is_requeued_without_node_penalties(self, two_replicas):
        env = two_replicas
        claimed = _submit_and_claim(env.jobs, "local:dead-replica-a")
        # No liveness key exists for dead-replica-a.
        assert env.client_b.exists(replica_liveness.api_alive_key("dead-replica-a")) == 0

        reaper._reap_once(env.jobs, env.nodes)

        after = env.jobs.find_job_by_id(claimed.id)
        assert after is not None
        assert after.status == JobStatus.QUEUED
        assert after.claimed_by is None
        assert env.jobs.has_pending
        assert env.jobs.running_jobs == []
        assert env.status_events == [(claimed.id, JobStatus.QUEUED.value)]
        assert env.failures == []
        assert env.idle_calls == []

    def test_dead_local_replica_job_with_pending_cancel_is_cancelled(self, two_replicas):
        env = two_replicas
        claimed = _submit_and_claim(env.jobs, "local:dead-replica-a")
        env.jobs.cancel_job(claimed)

        reaper._reap_once(env.jobs, env.nodes)

        after = env.jobs.find_job_by_id(claimed.id)
        assert after is not None
        assert after.status == JobStatus.CANCELLED
        assert not env.jobs.has_pending
        assert env.jobs.running_jobs == []
        assert env.status_events == [(claimed.id, JobStatus.CANCELLED.value)]
        assert env.failures == []
        assert env.idle_calls == []

    def test_live_local_replica_job_is_untouched_even_past_stall_timeout(self, two_replicas, monkeypatch):
        env = two_replicas
        monkeypatch.setattr(reaper, "_STALL_TIMEOUT", 10)
        env.client_a.set(replica_liveness.api_alive_key("live-replica-a"), "1", ex=60)
        claimed = _submit_and_claim(env.jobs, "local:live-replica-a")
        claimed.last_progress_at = time.time() - 3600
        env.jobs.update_job(claimed)

        reaper._reap_once(env.jobs, env.nodes)

        after = env.jobs.find_job_by_id(claimed.id)
        assert after is not None
        assert after.status == JobStatus.RUNNING
        assert after.claimed_by == "local:live-replica-a"
        assert env.status_events == []
        assert env.failures == []

    def test_transient_redis_error_does_not_reap_local_job(self, two_replicas, monkeypatch):
        env = two_replicas
        claimed = _submit_and_claim(env.jobs, "local:flaky-replica-a")

        def boom(_instance_id: str) -> bool:
            raise ConnectionError("redis temporarily unreachable")

        monkeypatch.setattr(reaper, "is_replica_alive", boom)

        reaper._reap_once(env.jobs, env.nodes)

        after = env.jobs.find_job_by_id(claimed.id)
        assert after is not None
        assert after.status == JobStatus.RUNNING
        assert after.claimed_by == "local:flaky-replica-a"
        assert env.status_events == []

    def test_legacy_local_claim_is_still_skipped(self, two_replicas):
        env = two_replicas
        claimed = _submit_and_claim(env.jobs, "local")

        reaper._reap_once(env.jobs, env.nodes)

        after = env.jobs.find_job_by_id(claimed.id)
        assert after is not None
        assert after.status == JobStatus.RUNNING
        assert after.claimed_by == "local"
        assert env.status_events == []


class TestLocalOnlyClaimGating:
    @pytest.fixture(params=["memory", "redis"])
    def job_queue(self, request, monkeypatch):
        if request.param == "redis":
            client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
            import web.api.redis_client as rc

            rc._script_shas.clear()
            monkeypatch.setattr(rc, "_client", client)
            monkeypatch.setattr(rc, "_REDIS_URL", "redis://fake:6379/0")
            return RedisJobState()
        return InMemoryJobState()

    @pytest.mark.parametrize("job_type", [JobType.VIDEO_EXTRACT, JobType.VIDEO_STITCH])
    def test_local_and_local_instance_can_claim_while_remote_nodes_cannot(self, job_queue, job_type):
        j1 = GPUJob(job_type=job_type, clip_name="clip-a")
        job_queue.submit(j1)
        assert job_queue.claim_job("node-remote") is None
        assert job_queue.claim_job("localnode") is None
        c1 = job_queue.claim_job("local:replica-1")
        assert c1 is not None and c1.id == j1.id
        assert c1.claimed_by == "local:replica-1"

        j2 = GPUJob(job_type=job_type, clip_name="clip-b")
        job_queue.submit(j2)
        c2 = job_queue.claim_job("local")
        assert c2 is not None and c2.id == j2.id
        assert c2.claimed_by == "local"


class TestHeartbeatLifecycle:
    def test_local_claimer_id_follows_redis_mode(self, monkeypatch):
        monkeypatch.setattr(distributed, "INSTANCE_ID", "abc123")
        monkeypatch.setattr(distributed, "shared_client", lambda: None)
        assert replica_liveness.local_claimer_id() == "local"

        client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        monkeypatch.setattr(distributed, "shared_client", lambda: client)
        assert replica_liveness.local_claimer_id() == "local:abc123"

    def test_start_heartbeat_sets_key_synchronously_and_delete_removes_it(self, monkeypatch):
        client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        monkeypatch.setattr(distributed, "INSTANCE_ID", "inst-99")
        monkeypatch.setattr(distributed, "shared_client", lambda: client)
        stop = threading.Event()

        thread = replica_liveness.start_heartbeat(stop)
        try:
            key = replica_liveness.api_alive_key("inst-99")
            assert thread is not None and thread.is_alive()
            assert client.exists(key) == 1
            ttl = client.ttl(key)
            assert 0 < ttl <= replica_liveness.HEARTBEAT_TTL
            assert replica_liveness.is_replica_alive("inst-99", client=client) is True
        finally:
            stop.set()
            if thread is not None:
                thread.join(timeout=2)

        replica_liveness.delete_heartbeat(client=client)
        assert client.exists(key) == 0
        assert replica_liveness.is_replica_alive("inst-99", client=client) is False

    def test_start_heartbeat_is_noop_without_redis(self, monkeypatch):
        monkeypatch.setattr(distributed, "shared_client", lambda: None)
        assert replica_liveness.start_heartbeat(threading.Event()) is None

    def test_heartbeat_logs_warning_on_expiry_and_recovery(self, monkeypatch, caplog):
        client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        state = {"down": False, "now": 100.0}
        first_fail = threading.Event()
        recovered = threading.Event()

        class FlakyClient:
            def set(self, *args, **kwargs):
                if state["down"]:
                    state["now"] += replica_liveness.HEARTBEAT_TTL + 1
                    first_fail.set()
                    raise ConnectionError("redis down")
                res = client.set(*args, **kwargs)
                if first_fail.is_set():
                    recovered.set()
                return res

            def delete(self, *args, **kwargs):
                return client.delete(*args, **kwargs)

        flaky = FlakyClient()
        monkeypatch.setattr(distributed, "INSTANCE_ID", "inst-flaky")
        monkeypatch.setattr(distributed, "shared_client", lambda: flaky)
        monkeypatch.setattr(replica_liveness, "HEARTBEAT_INTERVAL", 0.01)
        monkeypatch.setattr(replica_liveness, "time", SimpleNamespace(monotonic=lambda: state["now"]))

        stop = threading.Event()
        with caplog.at_level(logging.WARNING):
            thread = replica_liveness.start_heartbeat(stop)
            try:
                state["down"] = True
                assert first_fail.wait(timeout=2.0)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not any("has not renewed" in r.message for r in caplog.records):
                    time.sleep(0.01)
                assert any("has not renewed" in r.message for r in caplog.records)

                state["down"] = False
                assert recovered.wait(timeout=2.0)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not any(
                    "heartbeat restored" in r.message.lower() for r in caplog.records
                ):
                    time.sleep(0.01)
                assert any("heartbeat restored" in r.message.lower() for r in caplog.records)
            finally:
                stop.set()
                thread.join(timeout=2)


class TestLocalClaimDisplayAndChaining:
    def test_jobs_schema_returns_local_for_instance_claims(self, monkeypatch):
        nodes = SimpleNamespace(
            get_node=lambda nid: NodeInfo(node_id=nid, name="Rig-1", host="h") if nid == "n1" else None
        )
        monkeypatch.setattr(jobs_routes, "get_node_state", lambda: nodes)

        local_job = GPUJob(JobType.INFERENCE, "clip-local")
        local_job.claimed_by = "local:deadbeef1234"
        assert jobs_routes._job_to_schema(local_job).claimed_by == "local"

        remote_job = GPUJob(JobType.INFERENCE, "clip-remote")
        remote_job.claimed_by = "n1"
        assert jobs_routes._job_to_schema(remote_job).claimed_by == "Rig-1"

    def test_nodes_mgmt_index_ignores_local_instance_claims(self, monkeypatch):
        local_job = GPUJob(JobType.VIDEO_EXTRACT, "clip-l")
        local_job.claimed_by = "local:inst-1"
        remote_job = GPUJob(JobType.INFERENCE, "clip-r")
        remote_job.claimed_by = "node-7"
        fake_queue = SimpleNamespace(running_jobs=[local_job, remote_job])
        monkeypatch.setattr("web.api.deps.get_queue", lambda: fake_queue)

        by_id, by_node = nodes_mgmt._running_jobs_index()
        assert set(by_id) == {local_job.id, remote_job.id}
        assert list(by_node) == ["node-7"]

    def test_pipeline_chain_does_not_pin_to_local_instance(self, monkeypatch):
        submitted: list[GPUJob] = []
        fake_queue = SimpleNamespace(
            submit=lambda job: submitted.append(job) or True,
            shard_group_all_done=lambda _g: True,
        )
        fake_clip = SimpleNamespace(
            name="clip-1",
            state=SimpleNamespace(value="RAW"),
            input_asset=SimpleNamespace(frame_count=10),
        )
        monkeypatch.setattr(worker, "_find_clip", lambda *_a: fake_clip)

        local_job = GPUJob(JobType.VIDEO_EXTRACT, "clip-1", params={"pipeline": True})
        local_job.claimed_by = "local:inst-1"
        worker._chain_next_pipeline_step(local_job, fake_queue, "/tmp", None)
        assert len(submitted) == 1
        assert submitted[0].preferred_node is None

        submitted.clear()
        remote_job = GPUJob(JobType.VIDEO_EXTRACT, "clip-1", params={"pipeline": True})
        remote_job.claimed_by = "node-1"
        worker._chain_next_pipeline_step(remote_job, fake_queue, "/tmp", None)
        assert len(submitted) == 1
        assert submitted[0].preferred_node == "node-1"


class TestStaleClaimAfterDisconnect:
    def test_reaped_job_cannot_be_overwritten_or_completed_by_stale_replica(self, two_replicas, caplog):
        env = two_replicas
        completed_clips: list[str] = []
        env.jobs.on_completion = completed_clips.append

        stale_job = _submit_and_claim(env.jobs, "local:replica-a")
        # Replica A drops Redis for >60s; replica B reaps and requeues it.
        reaper._reap_once(env.jobs, env.nodes)
        assert env.jobs.find_job_by_id(stale_job.id).status == JobStatus.QUEUED

        # Replica A reconnects and tries to push progress and complete the stale job.
        stale_job.current_frame = 50
        with caplog.at_level(logging.WARNING):
            env.jobs.update_job(stale_job)
            finished = env.jobs.complete_job(stale_job)

        assert finished is False
        after = env.jobs.find_job_by_id(stale_job.id)
        assert after.status == JobStatus.QUEUED
        assert after.claimed_by is None
        assert after.current_frame == 0
        assert env.jobs.has_pending
        assert env.jobs.history_snapshot == []
        assert completed_clips == []
        assert any("no longer active" in rec.message for rec in caplog.records)

    def test_reclaimed_job_is_protected_from_stale_complete_fail_cancel_and_update(self, two_replicas, caplog):
        env = two_replicas
        events: list[str] = []
        env.jobs.on_completion = lambda c: events.append(f"ok:{c}")
        env.jobs.on_error = lambda c, _e: events.append(f"err:{c}")

        stale_job = _submit_and_claim(env.jobs, "local:replica-a")
        reaper._reap_once(env.jobs, env.nodes)
        new_claim = env.jobs.claim_job("local:replica-b")
        assert new_claim is not None and new_claim.id == stale_job.id
        assert new_claim.claimed_by == "local:replica-b"

        stale_job.current_frame = 99
        with caplog.at_level(logging.WARNING):
            env.jobs.update_job(stale_job)
            assert env.jobs.complete_job(stale_job) is False
            assert env.jobs.fail_job(stale_job, "late crash") is False
            assert env.jobs.mark_cancelled(stale_job) is False

        after = env.jobs.find_job_by_id(stale_job.id)
        assert after.status == JobStatus.RUNNING
        assert after.claimed_by == "local:replica-b"
        assert after.current_frame == 0
        assert [j.id for j in env.jobs.running_jobs] == [new_claim.id]
        assert env.jobs.history_snapshot == []
        assert events == []
        assert any("local:replica-b" in rec.message for rec in caplog.records)

    def test_worker_skips_completion_broadcast_and_chaining_when_claim_lost(self, two_replicas, monkeypatch):
        env = two_replicas
        stale_job = _submit_and_claim(env.jobs, "local:replica-a")
        reaper._reap_once(env.jobs, env.nodes)

        ws_statuses: list[str] = []
        chained: list[str] = []
        monkeypatch.setattr(worker, "_execute_gpu_job", lambda *_a, **_k: None)
        monkeypatch.setattr(worker.manager, "send_job_status", lambda _id, status, **_k: ws_statuses.append(status))
        monkeypatch.setattr(worker, "_chain_next_pipeline_step", lambda j, *_a: chained.append(j.id))

        worker._run_job_inner(None, stale_job, env.jobs, "/tmp")

        assert ws_statuses == [JobStatus.RUNNING.value]
        assert chained == []
        assert env.jobs.find_job_by_id(stale_job.id).status == JobStatus.QUEUED


@pytest.mark.parametrize("status", ["completed", "cancelled", "failed"])
def test_node_result_that_loses_its_claim_midway_has_no_side_effects(two_replicas, monkeypatch, status):
    from web.api.routes import nodes as nodes_routes

    env = two_replicas
    claimed = _submit_and_claim(env.jobs, "node-1")
    claimed.org_id, claimed.started_at = "org-1", time.time() - 60
    env.jobs.update_job(claimed)
    # The route reads the job while it is still claimed; the reaper requeues it right after.
    seen_by_route = env.jobs.find_job_by_id(claimed.id)
    env.jobs.requeue_job(env.jobs.find_job_by_id(claimed.id))
    monkeypatch.setattr(env.jobs, "find_job_by_id", lambda _id: seen_by_route)

    charged, chained = [], []
    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_: None)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: env.jobs)
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: env.nodes)
    monkeypatch.setattr("web.api.gpu_credits.add_consumed", lambda *a: charged.append(a))
    monkeypatch.setattr(worker, "_chain_next_pipeline_step", lambda *a: chained.append(a))

    request = nodes_routes.JobResultRequest(job_id=claimed.id, status=status, error_message="boom")
    assert nodes_routes.report_job_result("node-1", request, None, None) == {"status": "ignored"}

    assert (charged, chained, env.status_events, env.failures) == ([], [], [], [])
    assert env.idle_calls == ["node-1"]
    assert [job.id for job in env.jobs.queue_snapshot] == [claimed.id]
