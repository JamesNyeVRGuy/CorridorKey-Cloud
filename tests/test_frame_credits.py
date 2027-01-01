"""Tests for fixed per-frame GPU credit pricing and queued-work enforcement."""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.clip_state import ClipEntry, ClipState
from backend.errors import JobCancelledError
from backend.job_queue import GPUJob, GPUJobQueue, JobStatus, JobType
from web.api import app as app_mod
from web.api import credit_guard, redis_state, worker
from web.api import orgs as orgs_mod
from web.api.auth import UserContext
from web.api.nodes import NodeInfo
from web.api.routes import jobs as jobs_routes
from web.api.routes import nodes as nodes_routes
from web.api.state import InMemoryJobState


@pytest.fixture
def org_env(monkeypatch):
    monkeypatch.setattr(orgs_mod, "_org_store", None)
    monkeypatch.setattr(credit_guard, "AUTH_ENABLED", True)
    monkeypatch.setattr(credit_guard, "CREDIT_RATIO", 2.0)
    monkeypatch.setattr(credit_guard, "CREDIT_GRACE", 3600.0)
    queue = GPUJobQueue()
    monkeypatch.setattr("web.api.deps.get_queue", lambda: queue)
    yield orgs_mod.get_org_store(), queue
    orgs_mod._org_store = None


def _req(org_id: str = "", user_id: str = "u1", tier: str = "member"):
    return SimpleNamespace(
        headers={"X-Org-Id": org_id},
        query_params={},
        state=SimpleNamespace(user=UserContext(user_id=user_id, tier=tier)),
    )


def _node(node_id: str, org_id: str, visibility: str = "private") -> NodeInfo:
    return NodeInfo(
        node_id=node_id,
        name=node_id,
        host="127.0.0.1",
        org_id=org_id,
        visibility=visibility,
        status="busy",
        last_heartbeat=time.time(),
    )


class TestRatesAndEnvOverrides:
    def test_defaults(self):
        assert credit_guard.job_price("inference", 100) == 150.0
        assert credit_guard.job_price("gvm_alpha", 100) == 250.0
        assert credit_guard.job_price("videomama_alpha", 100) == 150.0
        assert credit_guard.job_price("video_extract", 100) == 0.0
        assert credit_guard.job_price("video_stitch", 100) == 0.0
        assert credit_guard.job_price("inference", -10) == 0.0

    def test_env_overrides(self, monkeypatch):
        monkeypatch.setenv("CK_CREDIT_SECONDS_PER_FRAME_INFERENCE", "2.0")
        monkeypatch.setenv("CK_CREDIT_SECONDS_PER_FRAME_GVM", "4.0")
        monkeypatch.setenv("CK_CREDIT_SECONDS_PER_FRAME_VIDEOMAMA", "0")
        rates = credit_guard._load_rates()
        assert rates["inference"] == 2.0
        assert rates["gvm_alpha"] == 4.0
        assert rates["videomama_alpha"] == 0.0
        assert rates["video_extract"] == 0.0
        assert rates["video_stitch"] == 0.0

    @pytest.mark.parametrize("bad", ["abc", "-1.5", "nan", "inf", "-inf"])
    def test_bad_env_values_fall_back_with_warning(self, monkeypatch, caplog, bad):
        monkeypatch.setenv("CK_CREDIT_SECONDS_PER_FRAME_INFERENCE", bad)
        with caplog.at_level(logging.WARNING, logger="web.api.credit_guard"):
            rates = credit_guard._load_rates()
        assert rates["inference"] == credit_guard._DEFAULT_RATES["inference"]
        assert any("CK_CREDIT_SECONDS_PER_FRAME_INFERENCE" in rec.message for rec in caplog.records)


class TestNodePricingAndCharging:
    def _patch_node_result(self, monkeypatch, queue, nodes_by_id):
        consumed, contributed, rep_completed, failed_logged = [], [], [], []
        node_state = SimpleNamespace(
            get_node=lambda nid: nodes_by_id.get(nid),
            set_idle=lambda nid: None,
        )
        monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_: None)
        monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
        monkeypatch.setattr(nodes_routes, "get_node_state", lambda: node_state)
        monkeypatch.setattr(nodes_routes.manager, "send_job_status", lambda *a, **k: None)
        monkeypatch.setattr(nodes_routes.manager, "send_job_progress", lambda *a, **k: None)
        monkeypatch.setattr("web.api.gpu_credits.add_consumed", lambda org, s: consumed.append((org, s)))
        monkeypatch.setattr("web.api.gpu_credits.add_contributed", lambda org, s: contributed.append((org, s)))
        monkeypatch.setattr(
            "web.api.node_reputation.record_job_completed",
            lambda *a, **k: rep_completed.append(a),
        )
        monkeypatch.setattr("web.api.node_reputation.record_job_failed", lambda *a, **k: None)
        monkeypatch.setattr("web.api.usage_log.record_failed_job", lambda *a, **k: failed_logged.append(a))
        monkeypatch.setattr("web.api.worker._chain_next_pipeline_step", lambda *a, **k: None)
        return consumed, contributed, rep_completed, failed_logged

    def test_same_price_for_fast_and_slow_node_and_reputation_uses_elapsed(self, monkeypatch):
        queue = InMemoryJobState()
        fast = _node("fast", "node-org", visibility="shared")
        slow = _node("slow", "node-org", visibility="shared")
        consumed, contributed, rep_completed, _ = self._patch_node_result(
            monkeypatch, queue, {"fast": fast, "slow": slow}
        )

        now = time.time()
        fast_job = GPUJob(
            JobType.INFERENCE,
            "shot1",
            org_id="user-org",
            billable_frames=100,
            total_frames=100,
        )
        queue.submit(fast_job)
        claimed_fast = queue.claim_job("fast")
        claimed_fast.started_at = now - 20

        slow_job = GPUJob(
            JobType.INFERENCE,
            "shot2",
            org_id="user-org",
            billable_frames=100,
            total_frames=100,
        )
        queue.submit(slow_job)
        claimed_slow = queue.claim_job("slow")
        claimed_slow.started_at = now - 600

        nodes_routes.report_job_result(
            "fast", nodes_routes.JobResultRequest(job_id=fast_job.id, status="completed"), None
        )
        nodes_routes.report_job_result(
            "slow", nodes_routes.JobResultRequest(job_id=slow_job.id, status="completed"), None
        )

        assert consumed == [("user-org", 150.0), ("user-org", 150.0)]
        assert contributed == [("node-org", 150.0), ("node-org", 150.0)]
        # Node reputation still gets real elapsed time.
        fast_elapsed = rep_completed[0][2]
        slow_elapsed = rep_completed[1][2]
        assert 15 <= fast_elapsed <= 30
        assert 590 <= slow_elapsed <= 610

    def test_private_other_org_node_earns_nothing(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("priv", "other-org", visibility="private")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"priv": node})
        job = GPUJob(JobType.INFERENCE, "shot1", org_id="user-org", billable_frames=40)
        queue.submit(job)
        queue.claim_job("priv")

        nodes_routes.report_job_result("priv", nodes_routes.JobResultRequest(job_id=job.id, status="completed"), None)
        assert consumed == [("user-org", 60.0)]
        assert contributed == []

    def test_failed_job_charges_nothing_and_logs_elapsed(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("n1", "node-org", visibility="shared")
        consumed, contributed, _, failed_logged = self._patch_node_result(monkeypatch, queue, {"n1": node})
        job = GPUJob(JobType.INFERENCE, "shot1", org_id="user-org", billable_frames=100)
        queue.submit(job)
        claimed = queue.claim_job("n1")
        claimed.started_at = time.time() - 45

        nodes_routes.report_job_result(
            "n1",
            nodes_routes.JobResultRequest(job_id=job.id, status="failed", error_message="oom"),
            None,
        )
        assert consumed == []
        assert contributed == []
        assert len(failed_logged) == 1
        assert failed_logged[0][0] == "user-org"
        assert 40 <= failed_logged[0][1] <= 55

    @pytest.mark.parametrize("reported_total", [1, 10**9])
    def test_node_total_frames_cannot_change_charge(self, monkeypatch, reported_total):
        queue = InMemoryJobState()
        node = _node("n1", "node-org", visibility="shared")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"n1": node})
        job = GPUJob(JobType.INFERENCE, "shot1", org_id="user-org", billable_frames=100)
        queue.submit(job)
        queue.claim_job("n1")

        nodes_routes.report_job_progress("n1", job.id, reported_total, reported_total, None, phase="keying")
        assert job.billable_frames == 100
        assert job.total_frames == reported_total

        nodes_routes.report_job_result("n1", nodes_routes.JobResultRequest(job_id=job.id, status="completed"), None)
        assert consumed == [("user-org", 150.0)]
        assert contributed == [("node-org", 150.0)]

    def test_replayed_result_does_not_charge_twice_and_local_hook_skips_remote(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("n1", "node-org", visibility="shared")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"n1": node})
        queue.on_completion = lambda _clip: app_mod._track_consumed_credits(queue)

        job = GPUJob(JobType.GVM_ALPHA, "shot1", org_id="user-org", billable_frames=40)
        queue.submit(job)
        queue.claim_job("n1")

        req = nodes_routes.JobResultRequest(job_id=job.id, status="completed")
        assert nodes_routes.report_job_result("n1", req, None) == {"status": "ok"}
        assert nodes_routes.report_job_result("n1", req, None) == {"status": "ignored"}

        assert consumed == [("user-org", 100.0)]
        assert contributed == [("node-org", 100.0)]

    def test_local_completion_and_cancel_use_charge_job(self, monkeypatch):
        consumed = []
        monkeypatch.setattr("web.api.gpu_credits.add_consumed", lambda org, s: consumed.append((org, s)))
        monkeypatch.setattr("web.api.app._save_history_snapshot", lambda q: None)
        monkeypatch.setattr(worker.manager, "send_job_status", lambda *a, **k: None)

        queue = GPUJobQueue()
        local_job = GPUJob(JobType.INFERENCE, "s1", org_id="user-org", billable_frames=20)
        queue.submit(local_job)
        claimed = queue.claim_job("local:api-1")
        claimed.started_at = time.time() - 999
        queue.complete_job(claimed)
        app_mod._track_consumed_credits(queue)
        assert consumed == [("user-org", 30.0)]

        cancel_job = GPUJob(
            JobType.INFERENCE,
            "s2",
            org_id="user-org",
            billable_frames=100,
            current_frame=50,
            phase="keying",
        )
        queue.submit(cancel_job)
        claimed_cancel = queue.claim_job("local:api-1")
        claimed_cancel.started_at = time.time() - 999

        def _raise_cancel(*a, **k):
            raise JobCancelledError("s2", 50)

        monkeypatch.setattr(worker, "_execute_gpu_job", _raise_cancel)
        worker._run_job_inner(None, claimed_cancel, queue, "/tmp")
        assert consumed == [("user-org", 30.0), ("user-org", 75.0)]


class TestCancelPhasesAndLegacy:
    @pytest.mark.parametrize("phase", ["downloading", "first_pass"])
    def test_cancel_before_keying_is_free(self, phase):
        job = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.CANCELLED,
            billable_frames=100,
            current_frame=40,  # even if non-zero, phase says keying hasn't started
            phase=phase,
        )
        assert credit_guard.job_price_for_job(job) == 0.0

    def test_cancel_halfway_pays_half_and_clamps_bounds(self):
        half = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.CANCELLED,
            billable_frames=100,
            current_frame=50,
            phase="keying",
        )
        assert credit_guard.job_price_for_job(half) == 75.0

        neg = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.CANCELLED,
            billable_frames=100,
            current_frame=-10,
            phase="keying",
        )
        assert credit_guard.job_price_for_job(neg) == 0.0

        over = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.CANCELLED,
            billable_frames=100,
            current_frame=10**9,
            phase="keying",
        )
        assert credit_guard.job_price_for_job(over) == 150.0

    def test_cancel_during_uploading_uses_keyed_frames_not_bytes(self):
        job = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.CANCELLED,
            billable_frames=100,
            current_frame=100,
            phase="uploading",
            phase_current=500_000_000,
            phase_total=900_000_000,
        )
        assert credit_guard.job_price_for_job(job) == 150.0

    def test_legacy_job_falls_back_to_total_frames_clamped_to_range(self):
        job = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.COMPLETED,
            billable_frames=0,
            total_frames=1000,
            params={"frame_range": [10, 29]},
        )
        assert credit_guard.job_price_for_job(job) == 20 * 1.5

        unbounded = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.COMPLETED,
            billable_frames=0,
            total_frames=50,
        )
        assert credit_guard.job_price_for_job(unbounded) == 50 * 1.5
        assert credit_guard.job_price_for_job(unbounded, clip_frame_count=30) == 30 * 1.5


class TestEstimateAndShards:
    def test_estimate_equals_charge_and_wall_clock_uses_history(self, monkeypatch):
        queue = GPUJobQueue()
        hist_job = GPUJob(
            JobType.INFERENCE,
            "old",
            status=JobStatus.COMPLETED,
            total_frames=100,
            started_at=1000.0,
            completed_at=1400.0,  # 4.0 s/f historical wall-clock speed
        )
        queue._history.append(hist_job)
        monkeypatch.setattr("web.api.deps.get_queue", lambda: queue)

        est = jobs_routes.estimate_job_cost(job_type="inference", frame_count=120, num_shards=2)
        assert est["estimated_gpu_seconds"] == 180.0
        assert est["estimated_gpu_minutes"] == 3.0
        assert est["avg_seconds_per_frame"] == 4.0
        assert est["estimated_wall_clock_seconds"] == 240.0

        job = GPUJob(JobType.INFERENCE, "new", status=JobStatus.COMPLETED, billable_frames=120)
        assert credit_guard.job_price_for_job(job) == est["estimated_gpu_seconds"]

    def test_uneven_shards_sum_to_whole_and_retry_keeps_billable_frames(self):
        queue = GPUJobQueue()
        splits = [(0, 32), (33, 65), (66, 99)]
        shards = []
        for idx, (s, e) in enumerate(splits):
            j = GPUJob(
                JobType.INFERENCE,
                "clip",
                shard_group="grp1",
                shard_index=idx,
                shard_total=len(splits),
                billable_frames=e - s + 1,
                params={"frame_range": [s, e]},
            )
            queue.submit(j)
            shards.append(j)
        assert sum(s.billable_frames for s in shards) == 100
        assert sum(credit_guard.job_price_for_job(s, status="completed") for s in shards) == credit_guard.job_price(
            "inference", 100
        )

        claimed = queue.claim_job("n1")
        queue.fail_job(claimed, "boom")
        retried = queue.retry_failed_shards("grp1")
        assert len(retried) == 1
        assert retried[0].billable_frames == claimed.billable_frames


class TestQueuedWorkAcrossOwnerOrgs:
    def test_queued_and_running_jobs_count_across_two_orgs_and_lookup_once(self, org_env, monkeypatch):
        store, queue = org_env
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")

        lookups = {"count": 0}
        real_get_queue = __import__("web.api.deps", fromlist=["get_queue"]).get_queue

        def _counting_get_queue():
            lookups["count"] += 1
            return real_get_queue()

        monkeypatch.setattr("web.api.deps.get_queue", _counting_get_queue)

        # 2000 frames * 1.5 = 3000s (50 min) queued on home org
        queued = GPUJob(JobType.INFERENCE, "clip1", org_id=home.org_id, billable_frames=2000)
        queue.submit(queued)

        # Grace is 3600s (1 h). Submitting another 50-min job on team must be blocked.
        with pytest.raises(HTTPException) as exc:
            credit_guard.check_credit_balance(_req(team.org_id), 3000.0)
        assert exc.value.status_code == 402
        assert "queued" in exc.value.detail.lower()
        assert lookups["count"] == 1

        # Same for check_credit_balance_by_org
        lookups["count"] = 0
        with pytest.raises(ValueError, match="queued"):
            credit_guard.check_credit_balance_by_org(team.org_id, 3000.0)
        assert lookups["count"] == 1

        # Small 5-min job (300s) still fits in remaining 10 min.
        credit_guard.check_credit_balance(_req(team.org_id), 300.0)

        # Running jobs also count, and exclude_job_ids skips the just-finished job.
        claimed = queue.claim_job("n1")
        with pytest.raises(ValueError, match="queued"):
            credit_guard.check_credit_balance_by_org(team.org_id, 3000.0)
        credit_guard.check_credit_balance_by_org(team.org_id, 3000.0, exclude_job_ids={claimed.id})

    def test_batch_submission_and_pipeline_count_each_other_without_double_count(self, org_env, monkeypatch):
        store, queue = org_env
        home = store.ensure_personal_org("u1", "a@example.test")

        def _fake_clip(name: str, state: ClipState, frames: int, asset_type: str = "sequence"):
            asset = SimpleNamespace(asset_type=asset_type, frame_count=frames, get_frame_files=lambda: [])
            return ClipEntry(name=name, root_path=f"/tmp/{name}", state=state, input_asset=asset)

        c1 = _fake_clip("c1", ClipState.RAW, 2000)
        c2 = _fake_clip("c2", ClipState.RAW, 2000)
        fake_service = SimpleNamespace(scan_clips=lambda _d: [c1, c2])
        monkeypatch.setattr(jobs_routes, "get_queue", lambda: queue)
        monkeypatch.setattr(jobs_routes, "get_service", lambda: fake_service)
        monkeypatch.setattr(jobs_routes, "_check_maintenance", lambda: None)
        monkeypatch.setattr(jobs_routes, "get_current_user", lambda _r: UserContext(user_id="u1", tier="member"))
        monkeypatch.setattr("web.api.org_isolation.resolve_clips_dir", lambda _r: "/tmp")
        monkeypatch.setattr("web.api.org_isolation.resolve_org_id", lambda _r: home.org_id)
        monkeypatch.setattr("web.api.credit_guard.resolve_org_id", lambda _r: home.org_id)
        monkeypatch.setattr(
            "web.api.credit_guard.get_current_user", lambda _r: UserContext(user_id="u1", tier="member")
        )
        monkeypatch.setattr("web.api.tier_limits.check_tier_limits", lambda *a, **k: None)
        monkeypatch.setattr("web.api.routes.clips.set_job_min_vram", lambda *a, **k: None)
        monkeypatch.setattr(jobs_routes, "_maybe_set_waiting_for_vram", lambda *a, **k: None)

        req = jobs_routes.InferenceJobRequest(clip_names=["c1", "c2"])
        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_inference(req, _req(home.org_id))
        assert exc.value.status_code == 402
        assert "queued" in exc.value.detail.lower()
        assert len(queue.queue_snapshot) == 1
        assert queue.queue_snapshot[0].billable_frames == 2000

        # Pipeline on RAW clips submits one INFERENCE job and checks cost once (no double count).
        queue.cancel_all()
        c3 = _fake_clip("c3", ClipState.RAW, 2000)
        fake_service.scan_clips = lambda _d: [c3]
        pipe_req = jobs_routes.PipelineJobRequest(clip_names=["c3"])
        submitted = jobs_routes.submit_pipeline(pipe_req, _req(home.org_id))
        assert len(submitted) == 1
        assert queue.queue_snapshot[0].billable_frames == 2000

        # Two EXTRACTING clips in one pipeline request see each other's future inference cost.
        queue.cancel_all()
        e1 = _fake_clip("e1", ClipState.EXTRACTING, 2000, asset_type="video")
        e2 = _fake_clip("e2", ClipState.EXTRACTING, 2000, asset_type="video")
        fake_service.scan_clips = lambda _d: [e1, e2]
        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_pipeline(jobs_routes.PipelineJobRequest(clip_names=["e1", "e2"]), _req(home.org_id))
        assert exc.value.status_code == 402
        assert len(queue.queue_snapshot) == 1
        assert queue.queue_snapshot[0].job_type == JobType.VIDEO_EXTRACT
        assert queue.queue_snapshot[0].billable_frames == 0

    def test_worker_chain_sets_billable_frames_respecting_frame_range(self):
        clip = ClipEntry(
            name="clip",
            root_path="/tmp/clip",
            state=ClipState.RAW,
            input_asset=SimpleNamespace(asset_type="sequence", frame_count=240),
        )
        service = SimpleNamespace(scan_clips=lambda _d: [clip])
        queue = GPUJobQueue()
        job = GPUJob(
            JobType.VIDEO_EXTRACT,
            "clip",
            params={"pipeline": True, "frame_range": [10, 49]},
        )
        worker._chain_next_pipeline_step(job, queue, "/tmp/clip", service)
        chained = queue.next_job()
        assert chained is not None
        assert chained.billable_frames == 40


class TestPersistenceRoundTrip:
    def test_dict_and_requeue_round_trip(self):
        job = GPUJob(JobType.INFERENCE, "clip", billable_frames=123, total_frames=10, current_frame=5)
        restored = GPUJob.from_dict(job.to_dict())
        assert restored.billable_frames == 123

        queue = GPUJobQueue()
        queue.submit(job)
        claimed = queue.claim_job("n1")
        claimed.current_frame = 40
        claimed.total_frames = 123
        queue.requeue_job(claimed)
        requeued = queue.next_job()
        assert requeued.billable_frames == 123
        assert requeued.current_frame == 0
        assert requeued.total_frames == 0

    def test_redis_round_trip(self, monkeypatch):
        fakeredis = pytest.importorskip("fakeredis")
        fake = fakeredis.FakeRedis(decode_responses=True)
        monkeypatch.setattr(redis_state, "get_redis", lambda: fake)
        monkeypatch.setattr(
            redis_state,
            "run_script",
            lambda name, script, keys, args: fake.eval(script, len(keys), *keys, *args),
        )

        rq = redis_state.RedisJobState()
        job = GPUJob(
            JobType.INFERENCE,
            "shot",
            org_id="org-1",
            shard_group="g1",
            billable_frames=77,
        )
        assert rq.submit(job) is True
        assert rq.find_job_by_id(job.id).billable_frames == 77

        claimed = rq.claim_job("n1")
        assert claimed.billable_frames == 77
        rq.requeue_job(claimed)
        assert rq.find_job_by_id(job.id).billable_frames == 77

        claimed = rq.claim_job("n1")
        rq.fail_job(claimed, "err")
        retried = rq.retry_failed_shards("g1")
        assert len(retried) == 1
        assert retried[0].billable_frames == 77

    def test_history_save_and_restore(self, memory_storage):
        queue = GPUJobQueue()
        job = GPUJob(
            JobType.GVM_ALPHA,
            "shot",
            status=JobStatus.COMPLETED,
            billable_frames=88,
            total_frames=5,
            org_id="org-1",
        )
        queue._history.append(job)
        app_mod._save_history_snapshot(queue)

        saved = memory_storage.load_job_history()
        assert len(saved) == 1
        assert saved[0]["billable_frames"] == 88

        # Ensure dict matches what app.lifespan restores.
        restored = GPUJob(JobType(saved[0]["job_type"]), saved[0]["clip_name"])
        restored.billable_frames = max(0, int(saved[0].get("billable_frames", 0) or 0))
        assert restored.billable_frames == 88
