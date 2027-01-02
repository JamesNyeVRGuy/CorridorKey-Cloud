"""Tests for durable, exact-once credit settlement (CKC-148)."""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import fakeredis
import pytest
from fastapi import BackgroundTasks

from backend.job_queue import OWN_NODES_ONLY, GPUJob, JobStatus, JobType
from web.api import credit_guard, credit_settlement, gpu_credits, reaper, redis_client, redis_state, worker
from web.api.database import get_pg_conn
from web.api.nodes import NodeInfo
from web.api.routes import nodes as nodes_routes
from web.api.state import InMemoryJobState


@pytest.fixture()
def fake_redis(monkeypatch):
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr(redis_client, "_client", client)
    monkeypatch.setattr(redis_client, "_REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setattr("web.api.distributed.shared_client", lambda: client)
    redis_client._script_shas.clear()
    return client


def _usage_daily() -> dict[tuple[str, str], tuple[float, int]]:
    with get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT kind, org_id, seconds, events FROM ck.usage_daily")
        return {(k, o): (float(s), int(e)) for k, o, s, e in cur.fetchall()}


def _settlement_ids() -> set[str]:
    with get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM ck.credit_settlements")
        return {row[0] for row in cur.fetchall()}


def _node(node_id="n1", org_id="node-org", visibility="shared") -> NodeInfo:
    return NodeInfo(
        node_id=node_id,
        name=node_id,
        host="127.0.0.1",
        org_id=org_id,
        visibility=visibility,
        status="online",
        last_heartbeat=time.time(),
    )


def _charge(job_id="job-1", debit="org-a", d_sec=150.0, credit="org-b", c_sec=150.0, created_at=None):
    return credit_guard.make_settlement(
        job_id,
        debit_org=debit,
        debit_seconds=d_sec,
        credit_org=credit,
        credit_seconds=c_sec,
        created_at=created_at,
    )


def _finish(q, job_id="j1", settlement=None, org_id="org-a"):
    job = GPUJob(JobType.INFERENCE, f"shot-{job_id}", id=job_id, org_id=org_id, billable_frames=10)
    q.submit(job)
    claimed = q.claim_job("n1")
    return claimed, q.complete_job(claimed, settlement=settlement)


class TestSettlementQueue:
    def test_finish_stores_atomically_and_lost_claim_stores_nothing(self, fake_redis):
        q = redis_state.RedisJobState()
        charge = _charge(job_id="j1")
        claimed, ok = _finish(q, "j1", settlement=charge)
        assert ok is True
        assert [c["id"] for c in q.pending_settlements()] == [charge["id"]]

        # Duplicate / stale finish writes nothing.
        extra = _charge(job_id="j1")
        assert q.complete_job(claimed, settlement=extra) is False
        assert q.mark_cancelled(claimed, settlement=extra) is False
        assert [c["id"] for c in q.pending_settlements()] == [charge["id"]]

        # Lost claim after requeue writes nothing.
        job2 = GPUJob(JobType.INFERENCE, "shot2", id="j2", org_id="org-a", billable_frames=10)
        q.submit(job2)
        stale_claim = q.claim_job("n1")
        q.requeue_job(q.find_job_by_id("j2"))
        assert q.complete_job(stale_claim, settlement=_charge(job_id="j2")) is False
        assert [c["id"] for c in q.pending_settlements()] == [charge["id"]]

    def test_rolling_update_old_finish_without_settlement(self, fake_redis):
        q = redis_state.RedisJobState()
        claimed, ok = _finish(q, "old1", settlement=None)
        assert ok is True and q.pending_settlements() == []
        assert q.complete_job(claimed, settlement=_charge(job_id="old1")) is False
        assert q.pending_settlements() == []

    def test_waiting_charge_survives_history_trim_clear_and_remove(self, fake_redis, monkeypatch):
        q = redis_state.RedisJobState()
        monkeypatch.setattr(redis_state, "_MAX_HISTORY", 2)
        charges = [_charge(job_id=f"h{i}", created_at=100.0 + i) for i in range(4)]
        for i, charge in enumerate(charges):
            assert _finish(q, f"h{i}", settlement=charge)[1] is True

        assert len(q.history_snapshot) == 2
        assert [c["id"] for c in q.pending_settlements()] == [c["id"] for c in charges]
        q.remove_job("h3")
        q.clear_history()
        assert q.history_snapshot == []
        assert [c["id"] for c in q.pending_settlements()] == [c["id"] for c in charges]

    def test_in_memory_charge_survives_history_clear_and_remove(self):
        q = InMemoryJobState()
        charge = _charge(job_id="m1")
        assert _finish(q, "m1", settlement=charge)[1] is True
        q.remove_job("m1")
        q.clear_history()
        assert [c["id"] for c in q.pending_settlements()] == [charge["id"]]
        q.remove_settlement(charge["id"])
        assert q.pending_settlements() == []


class TestSettleIdempotencyAndAtomicity:
    def test_concurrent_duplicate_and_reused_job_id(self, migrated_postgres):
        charge = _charge(job_id="dup1", d_sec=90.0, c_sec=90.0)
        results: list[bool] = []
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def _worker():
            barrier.wait()
            won = gpu_credits.settle(charge)
            with lock:
                results.append(won)

        threads = [threading.Thread(target=_worker), threading.Thread(target=_worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert sorted(results) == [False, True]
        assert gpu_credits.settle(charge) is False
        # Reused 8-char job id gets a distinct uuid and settles independently.
        reused = _charge(job_id="dup1", d_sec=30.0, c_sec=30.0)
        assert reused["id"] != charge["id"]
        assert gpu_credits.settle(reused) is True
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 120.0
        assert gpu_credits.get_org_credits("org-b").contributed_seconds == 120.0
        assert _usage_daily() == {("used", "org-a"): (120.0, 2), ("node", "org-b"): (120.0, 2)}

    def test_opposite_org_orders_do_not_deadlock(self, migrated_postgres):
        c1 = _charge(job_id="dl1", debit="org-a", d_sec=30.0, credit="org-b", c_sec=30.0)
        c2 = _charge(job_id="dl2", debit="org-b", d_sec=45.0, credit="org-a", c_sec=45.0)
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def _run(c):
            try:
                barrier.wait()
                for _ in range(10):
                    gpu_credits.settle(c)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_run, args=(c1,)), threading.Thread(target=_run, args=(c2,))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        assert errors == []
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 30.0
        assert gpu_credits.get_org_credits("org-a").contributed_seconds == 45.0
        assert gpu_credits.get_org_credits("org-b").consumed_seconds == 45.0
        assert gpu_credits.get_org_credits("org-b").contributed_seconds == 30.0

    def test_failures_before_insert_between_updates_and_after_commit(self, migrated_postgres, fake_redis, monkeypatch):
        q = redis_state.RedisJobState()
        charge = _charge(job_id="atom1", d_sec=15.0, c_sec=15.0)
        assert _finish(q, "atom1", settlement=charge)[1] is True

        # 1. Failure before insert.
        orig_pg_conn = gpu_credits._pg_conn
        monkeypatch.setattr(gpu_credits, "_pg_conn", lambda: (_ for _ in ()).throw(RuntimeError("pg down")))
        assert credit_guard.settle_charge(q, charge) is False
        assert [c["id"] for c in q.pending_settlements()] == [charge["id"]]
        monkeypatch.setattr(gpu_credits, "_pg_conn", orig_pg_conn)

        # 2. Failure between the two balance changes rolls back ledger + first change.
        orig_change = gpu_credits._change_with_cursor
        calls = 0

        def _fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("boom between updates")
            return orig_change(*args, **kwargs)

        monkeypatch.setattr(gpu_credits, "_change_with_cursor", _fail_second)
        assert credit_guard.settle_charge(q, charge) is False
        assert _settlement_ids() == set()
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 0.0
        assert gpu_credits.get_org_credits("org-b").contributed_seconds == 0.0
        assert _usage_daily() == {}
        assert [c["id"] for c in q.pending_settlements()] == [charge["id"]]
        monkeypatch.setattr(gpu_credits, "_change_with_cursor", orig_change)

        # 3. Commit succeeds, but removing from queue fails (same as lost commit ack).
        orig_remove = q.remove_settlement
        monkeypatch.setattr(q, "remove_settlement", lambda _sid: (_ for _ in ()).throw(RuntimeError("redis blip")))
        assert credit_guard.settle_charge(q, charge) is False
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 15.0
        assert [c["id"] for c in q.pending_settlements()] == [charge["id"]]
        monkeypatch.setattr(q, "remove_settlement", orig_remove)

        # 4. Sweep retries as a no-op and clears the waiting entry.
        stats = credit_settlement.sweep_pending_settlements(q)
        assert stats == {"pending": 1, "settled": 0, "already_settled": 1, "failed": 0}
        assert q.pending_settlements() == []
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 15.0
        assert gpu_credits.get_org_credits("org-b").contributed_seconds == 15.0
        assert _usage_daily() == {("used", "org-a"): (15.0, 1), ("node", "org-b"): (15.0, 1)}


class TestRecoveryAndRules:
    def test_crash_after_finish_recovers_with_frozen_amounts_and_orgs(self, migrated_postgres, fake_redis, monkeypatch):
        q1 = redis_state.RedisJobState()
        job = GPUJob(JobType.INFERENCE, "shot", id="crash1", org_id="org-a", billable_frames=20)
        q1.submit(job)
        claimed = q1.claim_job("n1")
        node = _node("n1", org_id="org-b", visibility="shared")
        monkeypatch.setattr(credit_guard, "is_own_gpu", lambda *_: False)
        monkeypatch.setattr(nodes_routes, "_get_claim_info", lambda _j: None)

        charge = credit_guard.decide_charge(claimed, status="completed", node=node, node_id="n1")
        assert q1.complete_job(claimed, settlement=charge) is True
        # Simulated API crash: price and node org change before recovery.
        monkeypatch.setitem(credit_guard.SECONDS_PER_FRAME, "inference", 99.0)
        node.org_id, node.visibility = "org-other", "private"

        q2 = redis_state.RedisJobState()
        assert credit_settlement.sweep_pending_settlements(q2) == {
            "pending": 1,
            "settled": 1,
            "already_settled": 0,
            "failed": 0,
        }
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 30.0
        assert gpu_credits.get_org_credits("org-b").contributed_seconds == 30.0
        assert gpu_credits.get_org_credits("org-other").contributed_seconds == 0.0

    def test_verification_failure_recovers_without_debiting_org(self, migrated_postgres, fake_redis, monkeypatch):
        q = redis_state.RedisJobState()
        job = GPUJob(JobType.VERIFY_INFERENCE, "shot", id="ver1", org_id="org-a", billable_frames=10)
        q.submit(job)
        claimed = q.claim_job("n1", claimer_tags=["node:n1", "org:org-b"], claimer_org="org-b")
        node = _node("n1", org_id="org-b", visibility="shared")
        monkeypatch.setattr(nodes_routes, "get_queue", lambda: q)
        monkeypatch.setattr(nodes_routes, "get_node_state", lambda: SimpleNamespace(set_idle=lambda _n: None))
        monkeypatch.setattr(
            nodes_routes, "_get_claim_info", lambda _j: SimpleNamespace(own_gpu=False, node_org="org-b", frames=None)
        )
        monkeypatch.setattr(nodes_routes, "_count_uploaded_frames", lambda *a, **k: 10)
        monkeypatch.setattr(nodes_routes, "_enabled_output_passes", lambda _j: [])
        monkeypatch.setattr(nodes_routes, "clear_uploaded_frames", lambda _j: None)
        monkeypatch.setattr(nodes_routes.verification, "finish", lambda *a: None)
        monkeypatch.setattr("web.api.node_reputation.record_job_completed", lambda *a, **k: None)

        orig_settle = gpu_credits.settle
        monkeypatch.setattr(gpu_credits, "settle", lambda _c: (_ for _ in ()).throw(RuntimeError("db down")))
        req = nodes_routes.JobResultRequest(job_id=claimed.id, status="completed")
        assert nodes_routes._finish_verification("n1", node, claimed, req, 1.0, BackgroundTasks()) == {"status": "ok"}
        assert len(q.pending_settlements()) == 1

        monkeypatch.setattr(gpu_credits, "settle", orig_settle)
        credit_settlement.sweep_pending_settlements(q)
        assert q.pending_settlements() == []
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 0.0
        assert gpu_credits.get_org_credits("org-b").contributed_seconds == 15.0

    def test_deleted_org_and_bad_entry_do_not_block_others(self, migrated_postgres, fake_redis):
        from web.api.orgs import get_org_store

        store = get_org_store()
        store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Gone Team", "u1")
        assert store.delete_org(team.org_id) is True
        assert store.try_purge_org(team.org_id, time.time() + 10)[0] is not None

        q = redis_state.RedisJobState()
        c_gone = _charge(job_id="gone1", debit=team.org_id, d_sec=15.0, credit="org-b", c_sec=15.0, created_at=10.0)
        c_bad = {"id": "bad-id", "job_id": "bad1", "debit_org": "org-x", "debit_seconds": -5.0, "created_at": 20.0}
        c_ok = _charge(job_id="ok1", debit="org-c", d_sec=30.0, credit=None, c_sec=0.0, created_at=30.0)
        for idx, charge in enumerate((c_gone, c_bad, c_ok)):
            assert _finish(q, f"b{idx}", settlement=charge, org_id="org-c")[1] is True

        stats = credit_settlement.sweep_pending_settlements(q)
        assert stats == {"pending": 3, "settled": 2, "already_settled": 0, "failed": 1}
        assert [c["id"] for c in q.pending_settlements()] == ["bad-id"]
        assert gpu_credits.get_org_credits("org-b").contributed_seconds == 15.0
        assert gpu_credits.get_org_credits("org-c").consumed_seconds == 30.0

    def test_empty_queue_single_redis_read_stale_warning_and_order(self, fake_redis, monkeypatch, caplog):
        q = redis_state.RedisJobState()
        reads = 0
        orig_hgetall = fake_redis.hgetall

        def _counting(key):
            nonlocal reads
            reads += 1
            return orig_hgetall(key)

        monkeypatch.setattr(fake_redis, "hgetall", _counting)
        monkeypatch.setattr(gpu_credits, "settle", lambda _c: (_ for _ in ()).throw(AssertionError("unexpected pg")))
        assert credit_settlement.sweep_pending_settlements(q)["pending"] == 0
        assert reads == 1

        older = _charge(job_id="old", created_at=100.0)
        newer = _charge(job_id="new", created_at=5000.0)
        assert _finish(q, "w0", settlement=newer)[1] is True
        assert _finish(q, "w1", settlement=older)[1] is True

        seen = []
        monkeypatch.setattr(gpu_credits, "settle", lambda c: seen.append(c["job_id"]) or True)
        with caplog.at_level(logging.WARNING, logger="web.api.credit_settlement"):
            credit_settlement.sweep_pending_settlements(q, now=5100.0)
        assert seen == ["old", "new"]
        assert any("old" in r.message for r in caplog.records)
        assert not any("new" in r.message for r in caplog.records)

    def test_prune_deletes_old_rows_but_never_waiting_ones(self, migrated_postgres, fake_redis):
        q = redis_state.RedisJobState()
        old_waiting, old_done, recent_done = _charge("wait1"), _charge("done1"), _charge("new1")
        for c in (old_waiting, old_done, recent_done):
            assert gpu_credits.settle(c) is True
        with get_pg_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE ck.credit_settlements SET settled_at = NOW() - INTERVAL '100 days' WHERE id = ANY(%s)",
                ([old_waiting["id"], old_done["id"]],),
            )
        assert _finish(q, "wait1", settlement=old_waiting)[1] is True
        assert credit_settlement.prune_old_settlements(q, keep_days=90) == 1
        assert _settlement_ids() == {old_waiting["id"], recent_done["id"]}

    def test_free_cases_worker_and_reaper(self, fake_redis, monkeypatch):
        monkeypatch.setattr(nodes_routes, "_get_claim_info", lambda _j: None)
        pre_key = GPUJob(
            JobType.INFERENCE, "s", org_id="org-a", billable_frames=100, current_frame=40, phase="downloading"
        )
        assert credit_guard.decide_charge(pre_key, status="cancelled") is None
        own_only = GPUJob(
            JobType.INFERENCE, "s", org_id="org-a", billable_frames=100, params={OWN_NODES_ONLY: ["org-a"]}
        )
        assert credit_guard.decide_charge(own_only, status="completed") is None
        no_org = GPUJob(JobType.INFERENCE, "s", billable_frames=100)
        assert credit_guard.decide_charge(no_org, status="completed") is None

        q = redis_state.RedisJobState()
        monkeypatch.setattr(gpu_credits, "settle", lambda _c: (_ for _ in ()).throw(RuntimeError("db down")))
        monkeypatch.setattr(worker.manager, "send_job_status", lambda *a, **k: None)
        monkeypatch.setattr(worker, "_execute_gpu_job", lambda *a, **k: 20)
        monkeypatch.setattr(worker, "_chain_next_pipeline_step", lambda *a, **k: None)
        monkeypatch.setattr(reaper.manager, "send_job_status", lambda *a, **k: None)

        q.submit(GPUJob(JobType.INFERENCE, "s1", id="wk1", org_id="org-a", billable_frames=10))
        worker._run_job_inner(None, q.claim_job("local:1"), q, "/tmp")

        j2 = GPUJob(
            JobType.INFERENCE, "s2", id="rp1", org_id="org-a", billable_frames=100, current_frame=20, phase="keying"
        )
        q.submit(j2)
        c2 = q.claim_job("n1")
        q.cancel_job(c2)
        assert reaper.release_job(q, c2) == JobStatus.CANCELLED
        rows = [(p["job_id"], p["debit_org"], p["debit_seconds"], p["credit_org"]) for p in q.pending_settlements()]
        assert rows == [("wk1", "org-a", 15.0, None), ("rp1", "org-a", 30.0, None)]


class TestRealCallersAndLoop:
    @pytest.mark.parametrize("status", ["completed", "cancelled"])
    def test_remote_report_job_result_recovers_after_db_failure(
        self, status, migrated_postgres, fake_redis, monkeypatch
    ):
        q = redis_state.RedisJobState()
        node = _node("n1", org_id="org-b", visibility="shared")
        frames = 10 if status == "completed" else 4
        job = GPUJob(
            JobType.INFERENCE,
            "shot",
            id=f"rmt-{status[:3]}",
            org_id="org-a",
            billable_frames=10,
            current_frame=frames,
            phase="keying",
        )
        q.submit(job)
        claimed = q.claim_job("n1")
        if status == "cancelled":
            q.cancel_job(claimed)

        monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_: None)
        monkeypatch.setattr(nodes_routes, "_get_node_owner_id", lambda *_: None)
        monkeypatch.setattr(nodes_routes, "get_queue", lambda: q)
        monkeypatch.setattr(
            nodes_routes,
            "get_node_state",
            lambda: SimpleNamespace(get_node=lambda nid: node if nid == "n1" else None, set_idle=lambda _n: None),
        )
        monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _d: []))
        monkeypatch.setattr(nodes_routes, "_node_clips_dir", lambda *a, **k: "/tmp")
        monkeypatch.setattr(nodes_routes, "_get_claim_info", lambda _j: None)
        monkeypatch.setattr(nodes_routes, "_count_uploaded_frames", lambda *a, **k: frames)
        monkeypatch.setattr(nodes_routes, "clear_uploaded_frames", lambda _j: None)
        monkeypatch.setattr(nodes_routes.manager, "send_job_status", lambda *a, **k: None)
        monkeypatch.setattr(credit_guard, "is_own_gpu", lambda *_: False)
        monkeypatch.setattr("web.api.node_reputation.record_job_completed", lambda *a, **k: None)
        monkeypatch.setattr("web.api.worker._chain_next_pipeline_step", lambda *a, **k: None)

        expected = frames * 1.5
        orig_settle = gpu_credits.settle
        monkeypatch.setattr(gpu_credits, "settle", lambda _c: (_ for _ in ()).throw(RuntimeError("db down")))
        req = nodes_routes.JobResultRequest(job_id=claimed.id, status=status)
        assert nodes_routes.report_job_result("n1", req, None, BackgroundTasks()) == {"status": "ok"}

        pending = q.pending_settlements()
        assert len(pending) == 1
        row = pending[0]
        assert (row["job_id"], row["debit_org"], row["debit_seconds"], row["credit_org"], row["credit_seconds"]) == (
            claimed.id,
            "org-a",
            expected,
            "org-b",
            expected,
        )

        monkeypatch.setattr(gpu_credits, "settle", orig_settle)
        assert credit_settlement.sweep_pending_settlements(q) == {
            "pending": 1,
            "settled": 1,
            "already_settled": 0,
            "failed": 0,
        }
        assert q.pending_settlements() == []
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == expected
        assert gpu_credits.get_org_credits("org-b").contributed_seconds == expected
        assert _usage_daily() == {("used", "org-a"): (expected, 1), ("node", "org-b"): (expected, 1)}

    def test_local_cancelled_recovers_after_db_failure(self, migrated_postgres, fake_redis, monkeypatch):
        from backend.errors import JobCancelledError

        q = redis_state.RedisJobState()
        job = GPUJob(
            JobType.INFERENCE, "shot", id="lcan1", org_id="org-a", billable_frames=10, current_frame=4, phase="keying"
        )
        q.submit(job)
        claimed = q.claim_job("local:1")

        orig_settle = gpu_credits.settle
        monkeypatch.setattr(gpu_credits, "settle", lambda _c: (_ for _ in ()).throw(RuntimeError("db down")))
        monkeypatch.setattr(worker.manager, "send_job_status", lambda *a, **k: None)
        monkeypatch.setattr("web.api.app._save_history_snapshot", lambda _q: None)
        monkeypatch.setattr(
            worker, "_execute_gpu_job", lambda *a, **k: (_ for _ in ()).throw(JobCancelledError("shot", 4))
        )

        worker._run_job_inner(None, claimed, q, "/tmp")
        pending = q.pending_settlements()
        assert len(pending) == 1
        row = pending[0]
        assert (row["job_id"], row["debit_org"], row["debit_seconds"], row["credit_org"], row["credit_seconds"]) == (
            "lcan1",
            "org-a",
            6.0,
            None,
            0.0,
        )

        monkeypatch.setattr(gpu_credits, "settle", orig_settle)
        assert credit_settlement.sweep_pending_settlements(q) == {
            "pending": 1,
            "settled": 1,
            "already_settled": 0,
            "failed": 0,
        }
        assert q.pending_settlements() == []
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 6.0
        assert _usage_daily() == {("used", "org-a"): (6.0, 1)}

    def test_subprocess_completed_recovers_after_db_failure(self, migrated_postgres, fake_redis, monkeypatch, tmp_path):
        import web.api.gpu_pool as gp

        q = redis_state.RedisJobState()
        job = GPUJob(JobType.INFERENCE, "shot", id="sp1", org_id="org-a", billable_frames=10)
        q.submit(job)
        claimed = q.claim_job("local:1")
        callbacks: dict = {}
        stop = threading.Event()

        class FakePool:
            gpu_count = 2

            def set_callbacks(self, **kw):
                callbacks.update(kw)

            def start(self):
                stop.set()

            def stop(self):
                pass

        monkeypatch.setattr(gp, "GPUWorkerPool", FakePool)
        monkeypatch.setattr(worker, "local_gpu_capable", lambda force=False: (True, None))
        monkeypatch.setattr(worker, "local_gpu_allowed", lambda: True)
        monkeypatch.setattr(worker.gpu_sandbox, "enabled", lambda: False)
        monkeypatch.setattr(worker.manager, "send_job_status", lambda *a, **k: None)
        monkeypatch.setattr(worker.manager, "send_clip_state_changed", lambda *a, **k: None)
        monkeypatch.setattr(worker, "_chain_next_pipeline_step", lambda *a, **k: None)
        monkeypatch.setattr("web.api.org_isolation.resolve_node_clips_dir", lambda _o: None)

        worker.worker_loop(SimpleNamespace(), q, str(tmp_path), stop, 2, 1)
        orig_settle = gpu_credits.settle
        monkeypatch.setattr(gpu_credits, "settle", lambda _c: (_ for _ in ()).throw(RuntimeError("db down")))
        callbacks["on_completed"](claimed.id, claimed.clip_name, "KEYED")

        pending = q.pending_settlements()
        assert len(pending) == 1
        row = pending[0]
        assert (row["job_id"], row["debit_org"], row["debit_seconds"], row["credit_org"], row["credit_seconds"]) == (
            "sp1",
            "org-a",
            15.0,
            None,
            0.0,
        )

        monkeypatch.setattr(gpu_credits, "settle", orig_settle)
        assert credit_settlement.sweep_pending_settlements(q) == {
            "pending": 1,
            "settled": 1,
            "already_settled": 0,
            "failed": 0,
        }
        assert q.pending_settlements() == []
        assert gpu_credits.get_org_credits("org-a").consumed_seconds == 15.0
        assert _usage_daily() == {("used", "org-a"): (15.0, 1)}

    def test_app_lifespan_starts_settlement_thread(self, monkeypatch, tmp_path):
        import asyncio

        from fastapi import FastAPI

        from web.api import app as app_mod

        fake_storage = SimpleNamespace(load_job_history=lambda: [], save_job_history=lambda _h: None)
        fake_service = SimpleNamespace(detect_device=lambda: "cpu")
        fake_state = SimpleNamespace(jobs=InMemoryJobState(), nodes=SimpleNamespace())

        async def _noop_async():
            return None

        # Leaving the lifespan marks the process as shutting down: keep that out of later tests.
        monkeypatch.setattr("web.api.shutdown._draining", threading.Event())
        monkeypatch.setenv("CK_CLIPS_DIR", str(tmp_path))
        monkeypatch.setattr(app_mod, "CLIPS_DIR", str(tmp_path))
        monkeypatch.setattr("web.api.email.validate_startup_config", lambda: None)
        monkeypatch.setattr(app_mod, "get_storage", lambda: fake_storage)
        monkeypatch.setattr(app_mod, "check_no_legacy_state", lambda _d: None)
        monkeypatch.setattr("web.api.worker.restore_settings", lambda: None)
        monkeypatch.setattr(app_mod.media_sandbox, "install", lambda: None)
        monkeypatch.setattr(app_mod.media_sandbox, "uninstall", lambda: None)
        monkeypatch.setattr(app_mod, "get_service", lambda: fake_service)
        monkeypatch.setattr(app_mod, "get_state", lambda: fake_state)
        monkeypatch.setattr("web.api.redis_pubsub.start_subscriber", _noop_async)
        monkeypatch.setattr("web.api.redis_pubsub.stop_subscriber", _noop_async)
        monkeypatch.setattr(app_mod, "start_heartbeat", lambda _e: None)
        monkeypatch.setattr(app_mod, "delete_heartbeat", lambda: None)
        monkeypatch.setattr(
            app_mod,
            "start_worker",
            lambda *a, **k: (SimpleNamespace(join=lambda timeout=5: None), k["stop_event"]),
        )
        monkeypatch.setattr(app_mod, "start_reaper", lambda *a, **k: SimpleNamespace(join=lambda timeout=5: None))
        monkeypatch.setattr("web.api.clip_retention.start_cleanup", lambda *a, **k: None)
        monkeypatch.setattr("web.api.credit_scheduler.start_grant_scheduler", lambda *a, **k: None)
        monkeypatch.setattr("web.api.status.start_status_sampler", lambda **k: None)
        monkeypatch.setattr("web.api.status.stop_status_sampler", lambda: None)
        monkeypatch.setattr("web.api.orgs.heal_missing_personal_orgs", lambda: None)
        monkeypatch.setattr("web.api.migrate.run_migrations", lambda: True)
        monkeypatch.setattr(app_mod.manager, "close_all", _noop_async)

        async def _run():
            test_app = FastAPI()
            async with app_mod.lifespan(test_app):
                names = [t.name for t in threading.enumerate() if t.is_alive()]
                assert "credit-settlement-scheduler" in names

        asyncio.run(_run())

    def test_settlement_loop_prunes_once_per_interval_without_redis(self, monkeypatch):
        monkeypatch.setattr("web.api.distributed.shared_client", lambda: None)
        monkeypatch.setattr(credit_settlement, "_SETTLEMENT_STARTUP_DELAY", 0)
        monkeypatch.setattr(credit_settlement, "_SETTLEMENT_INTERVAL", 60)
        monkeypatch.setattr(credit_settlement, "_PRUNE_INTERVAL", 24 * 3600)

        sweeps = 0
        prunes = 0
        waits = 0
        now = [1000.0]
        stop = threading.Event()

        def _wait(_secs):
            nonlocal waits
            waits += 1
            if waits >= 6:  # initial delay + 5 loop ticks
                stop.set()
            elif waits > 1:
                now[0] += 60.0
            return stop.is_set()

        monkeypatch.setattr(stop, "wait", _wait)
        monkeypatch.setattr(credit_settlement.time, "monotonic", lambda: now[0])

        def _sweep(_q):
            nonlocal sweeps
            sweeps += 1
            return {"pending": 0}

        def _prune(_q):
            nonlocal prunes
            prunes += 1
            return 0

        monkeypatch.setattr(credit_settlement, "sweep_pending_settlements", _sweep)
        monkeypatch.setattr(credit_settlement, "prune_old_settlements", _prune)

        credit_settlement.settlement_loop(InMemoryJobState(), stop)
        assert sweeps == 5
        assert prunes == 1

    def test_decide_charge_returns_none_when_ownership_unknown(self, monkeypatch, caplog):
        job = GPUJob(JobType.INFERENCE, "shot", id="ownerr1", org_id="org-a", billable_frames=10)
        node = _node("n1", org_id="org-a2", visibility="shared")
        monkeypatch.setattr(nodes_routes, "_get_claim_info", lambda _j: None)
        monkeypatch.setattr(credit_guard, "is_own_gpu", lambda *_: (_ for _ in ()).throw(RuntimeError("org db down")))

        with caplog.at_level(logging.WARNING, logger="web.api.credit_guard"):
            assert credit_guard.decide_charge(job, status="completed", node=node, node_id="n1") is None

        text = "\n".join(r.message for r in caplog.records)
        assert "ownerr1" in text and "15.0" in text
