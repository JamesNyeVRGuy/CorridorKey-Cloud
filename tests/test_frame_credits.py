"""Tests for fixed per-frame GPU credit pricing, review fixes, and queued-work enforcement."""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from backend.clip_state import ClipEntry, ClipState
from backend.errors import JobCancelledError
from backend.job_queue import GPUJob, GPUJobQueue, JobStatus, JobType
from web.api import app as app_mod
from web.api import credit_guard, reaper, redis_state, worker
from web.api import orgs as orgs_mod
from web.api.auth import UserContext
from web.api.nodes import NodeInfo
from web.api.routes import jobs as jobs_routes
from web.api.routes import nodes as nodes_routes
from web.api.state import InMemoryJobState

_REQUEST = SimpleNamespace(state=SimpleNamespace())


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


def _node(node_id: str, org_id: str, visibility: str = "private", shared_storage: str | None = None) -> NodeInfo:
    return NodeInfo(
        node_id=node_id,
        name=node_id,
        host="127.0.0.1",
        org_id=org_id,
        visibility=visibility,
        shared_storage=shared_storage,
        status="busy",
        last_heartbeat=time.time(),
    )


def _fake_clip(name: str, state: ClipState, frames: int, asset_type: str = "sequence", root_path: str = ""):
    asset = SimpleNamespace(asset_type=asset_type, frame_count=frames, get_frame_files=lambda: [])
    return ClipEntry(name=name, root_path=root_path or f"/tmp/{name}", state=state, input_asset=asset)


def _upload_frames(job: GPUJob, count: int, passes: list[str] | None = None) -> None:
    target_passes = passes if passes is not None else nodes_routes._enabled_output_passes(job)
    names = [f"frame_{i:04d}.png" for i in range(count)]
    for pass_name in target_passes:
        nodes_routes._record_uploaded_frames(job, pass_name, names)


class TestRatesAndEnvOverrides:
    def test_defaults(self):
        assert credit_guard.job_price("inference", 100) == 150.0
        assert credit_guard.job_price("gvm_alpha", 100) == 150.0
        assert credit_guard.job_price("videomama_alpha", 100) == 150.0
        assert credit_guard.job_price("video_extract", 100) == 0.0
        assert credit_guard.job_price("video_stitch", 100) == 0.0
        assert credit_guard.job_price("inference", -10) == 0.0

    def test_env_overrides(self, monkeypatch):
        monkeypatch.setenv("CK_CREDIT_SECONDS_PER_FRAME_INFERENCE", "2.0")
        rates = credit_guard._load_rates()
        assert rates["inference"] == 2.0
        assert rates["gvm_alpha"] == 2.0
        assert rates["videomama_alpha"] == 2.0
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
    def _patch_node_result(self, monkeypatch, queue, nodes_by_id, clips=()):
        consumed, contributed, rep_completed, failed_logged = [], [], [], []
        node_state = SimpleNamespace(
            get_node=lambda nid: nodes_by_id.get(nid),
            set_idle=lambda nid: None,
            set_busy=lambda nid, jid: None,
        )
        service = SimpleNamespace(scan_clips=lambda _d: list(clips))
        monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_: None)
        monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
        monkeypatch.setattr(nodes_routes, "get_node_state", lambda: node_state)
        monkeypatch.setattr(nodes_routes, "get_service", lambda: service)
        monkeypatch.setattr(nodes_routes, "_node_clips_dir", lambda *a, **k: "/tmp")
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
        fast_job = GPUJob(JobType.INFERENCE, "shot1", org_id="user-org", billable_frames=100, total_frames=100)
        queue.submit(fast_job)
        claimed_fast = queue.claim_job("fast")
        claimed_fast.started_at = now - 20
        _upload_frames(claimed_fast, 100)

        slow_job = GPUJob(JobType.INFERENCE, "shot2", org_id="user-org", billable_frames=100, total_frames=100)
        queue.submit(slow_job)
        claimed_slow = queue.claim_job("slow")
        claimed_slow.started_at = now - 600
        _upload_frames(claimed_slow, 100)

        req_fast = nodes_routes.JobResultRequest(job_id=fast_job.id, status="completed")
        req_slow = nodes_routes.JobResultRequest(job_id=slow_job.id, status="completed")
        nodes_routes.report_job_result("fast", req_fast, _REQUEST, BackgroundTasks())
        nodes_routes.report_job_result("slow", req_slow, _REQUEST, BackgroundTasks())

        assert consumed == [("user-org", 150.0), ("user-org", 150.0)]
        assert contributed == [("node-org", 150.0), ("node-org", 150.0)]
        assert 15 <= rep_completed[0][2] <= 30
        assert 590 <= rep_completed[1][2] <= 610

    def test_private_other_org_node_earns_nothing(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("priv", "other-org", visibility="private")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"priv": node})
        job = GPUJob(JobType.INFERENCE, "shot1", org_id="user-org", billable_frames=40)
        queue.submit(job)
        claimed = queue.claim_job("priv")
        _upload_frames(claimed, 40)

        nodes_routes.report_job_result(
            "priv", nodes_routes.JobResultRequest(job_id=job.id, status="completed"), _REQUEST, BackgroundTasks()
        )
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
            _REQUEST,
            BackgroundTasks(),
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
        claimed = queue.claim_job("n1")
        _upload_frames(claimed, 100)

        nodes_routes.report_job_progress("n1", job.id, reported_total, reported_total, None, phase="keying")
        assert job.billable_frames == 100
        assert job.total_frames == reported_total

        nodes_routes.report_job_result(
            "n1", nodes_routes.JobResultRequest(job_id=job.id, status="completed"), _REQUEST, BackgroundTasks()
        )
        assert consumed == [("user-org", 150.0)]
        assert contributed == [("node-org", 150.0)]

    def test_replayed_result_does_not_charge_twice(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("n1", "node-org", visibility="shared")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"n1": node})

        job = GPUJob(JobType.GVM_ALPHA, "shot1", org_id="user-org", billable_frames=40)
        queue.submit(job)
        claimed = queue.claim_job("n1")
        _upload_frames(claimed, 40)

        req = nodes_routes.JobResultRequest(job_id=job.id, status="completed")
        assert nodes_routes.report_job_result("n1", req, _REQUEST, BackgroundTasks()) == {"status": "ok"}
        assert nodes_routes.report_job_result("n1", req, _REQUEST, BackgroundTasks()) == {"status": "ignored"}

        assert consumed == [("user-org", 60.0)]
        assert contributed == [("node-org", 60.0)]

    def test_finding2_completion_without_uploads_fails_and_partial_caps_charge(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("n1", "node-org", visibility="shared")
        consumed, contributed, _, failed_logged = self._patch_node_result(monkeypatch, queue, {"n1": node})

        no_upload = GPUJob(JobType.INFERENCE, "empty", org_id="user-org", billable_frames=100)
        queue.submit(no_upload)
        queue.claim_job("n1")
        nodes_routes.report_job_result(
            "n1", nodes_routes.JobResultRequest(job_id=no_upload.id, status="completed"), _REQUEST, BackgroundTasks()
        )
        assert no_upload.status == JobStatus.FAILED
        assert consumed == [] and contributed == [] and len(failed_logged) == 1

        partial = GPUJob(
            JobType.INFERENCE,
            "partial",
            org_id="user-org",
            billable_frames=100,
            params={
                "output_config": {
                    "fg_enabled": True,
                    "matte_enabled": False,
                    "comp_enabled": False,
                    "processed_enabled": True,
                }
            },
        )
        queue.submit(partial)
        claimed = queue.claim_job("n1")
        # 20 frames in processed, only 10 in fg -> billed for min(10, 20) = 10 frames.
        _upload_frames(claimed, 20, passes=["processed"])
        _upload_frames(claimed, 10, passes=["fg"])
        nodes_routes.report_job_result(
            "n1", nodes_routes.JobResultRequest(job_id=partial.id, status="completed"), _REQUEST, BackgroundTasks()
        )
        assert consumed == [("user-org", 15.0)]
        assert contributed == [("node-org", 15.0)]

    def test_finding2_shared_storage_counts_disk_outputs(self, monkeypatch, tmp_path):
        # One org on both sides keeps the setup small; test_own_gpu.py covers that own jobs are free.
        monkeypatch.setattr("web.api.credit_guard.is_own_gpu", lambda *_: False)
        clip_dir = tmp_path / "shot"
        proc_dir = clip_dir / "Output" / "Processed"
        comp_dir = clip_dir / "Output" / "Comp"
        proc_dir.mkdir(parents=True)
        comp_dir.mkdir(parents=True)
        for i in range(6):
            (proc_dir / f"{i:04d}.exr").write_bytes(b"x")
        for i in range(4):
            (comp_dir / f"{i:04d}.png").write_bytes(b"x")

        clip = _fake_clip("shot", ClipState.RAW, 10, root_path=str(clip_dir))
        queue = InMemoryJobState()
        node = _node("s1", "user-org", visibility="private", shared_storage="/shared")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"s1": node}, clips=[clip])
        monkeypatch.setattr(nodes_routes, "_may_use_shared_storage", lambda *a, **k: True)

        job = GPUJob(JobType.INFERENCE, "shot", org_id="user-org", billable_frames=10)
        queue.submit(job)
        queue.claim_job("s1")
        nodes_routes.report_job_result(
            "s1", nodes_routes.JobResultRequest(job_id=job.id, status="completed"), _REQUEST, BackgroundTasks()
        )
        assert consumed == [("user-org", 6.0)]
        assert contributed == [("user-org", 6.0)]

    def test_finding2_cancelled_without_cancel_request_fails_without_charge(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("n1", "node-org", visibility="shared")
        consumed, contributed, _, failed_logged = self._patch_node_result(monkeypatch, queue, {"n1": node})
        job = GPUJob(
            JobType.INFERENCE,
            "shot",
            org_id="user-org",
            billable_frames=100,
            current_frame=90,
            phase="keying",
        )
        queue.submit(job)
        queue.claim_job("n1")
        nodes_routes.report_job_result(
            "n1", nodes_routes.JobResultRequest(job_id=job.id, status="cancelled"), _REQUEST, BackgroundTasks()
        )
        assert job.status == JobStatus.FAILED
        assert consumed == [] and contributed == [] and len(failed_logged) == 1

    def test_finding6_progress_with_frames_and_no_phase_sets_keying(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("n1", "node-org", visibility="shared")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"n1": node})
        job = GPUJob(JobType.INFERENCE, "shot", org_id="user-org", billable_frames=100, phase="downloading")
        queue.submit(job)
        claimed = queue.claim_job("n1")

        # Multi-GPU / GVM / VideoMaMa send frame counts without phase.
        nodes_routes.report_job_progress("n1", job.id, 99, 100, None, phase=None)
        assert claimed.phase == "keying"

        queue.cancel_job(claimed)
        nodes_routes.report_job_result(
            "n1", nodes_routes.JobResultRequest(job_id=job.id, status="cancelled"), _REQUEST, BackgroundTasks()
        )
        assert consumed == [("user-org", 99 * 1.5)]
        assert contributed == [("node-org", 99 * 1.5)]

    def test_finding7_in_memory_finish_returns_false_when_not_running(self):
        queue = GPUJobQueue()
        job = GPUJob(JobType.INFERENCE, "shot", org_id="user-org", billable_frames=100)
        queue.submit(job)
        claimed = queue.claim_job("n1")
        assert queue.complete_job(claimed) is True
        assert queue.complete_job(claimed) is False
        assert queue.mark_cancelled(claimed) is False
        assert queue.fail_job(claimed, "err") is False

    def test_finding8_history_save_error_does_not_stop_charge_or_chaining(self, monkeypatch):
        queue = InMemoryJobState()
        node = _node("n1", "node-org", visibility="shared")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"n1": node})
        chained = []
        monkeypatch.setattr("web.api.worker._chain_next_pipeline_step", lambda *a, **k: chained.append(1))
        monkeypatch.setattr(
            app_mod, "_save_history_snapshot", lambda _q: (_ for _ in ()).throw(RuntimeError("db down"))
        )

        def _failing_persist(_clip: str) -> None:
            try:
                app_mod._save_history_snapshot(queue)
            except Exception:
                pass

        queue.on_completion = _failing_persist
        job = GPUJob(JobType.INFERENCE, "shot", org_id="user-org", billable_frames=20)
        queue.submit(job)
        claimed = queue.claim_job("n1")
        _upload_frames(claimed, 20)

        assert nodes_routes.report_job_result(
            "n1", nodes_routes.JobResultRequest(job_id=job.id, status="completed"), _REQUEST, BackgroundTasks()
        ) == {"status": "ok"}
        assert consumed == [("user-org", 30.0)]
        assert contributed == [("node-org", 30.0)]
        assert chained == [1]

    def test_finding4_local_completion_charges_exact_finished_job(self, monkeypatch):
        consumed = []
        monkeypatch.setattr("web.api.gpu_credits.add_consumed", lambda org, s: consumed.append((org, s)))
        monkeypatch.setattr("web.api.app._save_history_snapshot", lambda q: None)
        monkeypatch.setattr(worker.manager, "send_job_status", lambda *a, **k: None)
        monkeypatch.setattr(worker, "_execute_gpu_job", lambda *a, **k: 20)

        queue = InMemoryJobState()
        j_big = GPUJob(JobType.INFERENCE, "big", org_id="user-org", billable_frames=1000)
        j_small = GPUJob(JobType.INFERENCE, "small", org_id="user-org", billable_frames=10)
        queue.submit(j_big)
        queue.submit(j_small)
        c_big = queue.claim_job("local:1")
        c_small = queue.claim_job("local:1")

        # Even if another job lands at history[-1] right after complete_job,
        # worker charges c_big itself (never history[-1]).
        orig_complete = queue.complete_job

        def _complete_and_append_other(j):
            res = orig_complete(j)
            if j is c_big:
                queue._queue._history.append(c_small)
            return res

        monkeypatch.setattr(queue, "complete_job", _complete_and_append_other)
        worker._run_job_inner(None, c_big, queue, "/tmp")
        assert consumed == [("user-org", 1500.0)]

        # Local cancel charges only keyed frames.
        cancel_job = GPUJob(
            JobType.INFERENCE, "s2", org_id="user-org", billable_frames=100, current_frame=50, phase="keying"
        )
        queue.submit(cancel_job)
        claimed_cancel = queue.claim_job("local:1")
        monkeypatch.setattr(
            worker, "_execute_gpu_job", lambda *a, **k: (_ for _ in ()).throw(JobCancelledError("s2", 50))
        )
        worker._run_job_inner(None, claimed_cancel, queue, "/tmp")
        assert consumed == [("user-org", 1500.0), ("user-org", 75.0)]

    def test_finding3_clip_swapped_after_submit_fails_on_claim(self, monkeypatch):
        swapped = _fake_clip("shot", ClipState.RAW, 300)
        queue = InMemoryJobState()
        node = _node("n1", "user-org", visibility="private")
        consumed, contributed, _, _ = self._patch_node_result(monkeypatch, queue, {"n1": node}, clips=[swapped])
        monkeypatch.setattr(nodes_routes, "_is_user_banned", lambda *_: False)
        monkeypatch.setattr(nodes_routes, "_get_node_owner_id", lambda *_: None)
        node.last_heartbeat = time.time()
        node.status = "online"

        job = GPUJob(JobType.INFERENCE, "shot", org_id="user-org", billable_frames=1, params={"_clip_frame_count": 1})
        queue.submit(job)

        import asyncio

        res = asyncio.run(nodes_routes.get_next_job("n1", _req("user-org")))
        assert res == {"job": None}
        assert queue.find_job_by_id(job.id).status == JobStatus.FAILED
        assert "changed after submission" in queue.find_job_by_id(job.id).error_message
        assert consumed == [] and contributed == []

        # Local worker also rejects swapped clip.
        job2 = GPUJob(JobType.INFERENCE, "shot", org_id="user-org", billable_frames=1, params={"_clip_frame_count": 1})
        queue.submit(job2)
        claimed2 = queue.claim_job("local:1")
        monkeypatch.setattr(worker, "_find_clip", lambda *a, **k: swapped)
        monkeypatch.setattr(worker.manager, "send_job_status", lambda *a, **k: None)
        worker._run_job_inner(None, claimed2, queue, "/tmp")
        assert queue.find_job_by_id(job2.id).status == JobStatus.FAILED
        assert "changed after submission" in queue.find_job_by_id(job2.id).error_message

    def test_finding11_reaper_charges_cancelled_job(self, monkeypatch):
        consumed = []
        monkeypatch.setattr("web.api.gpu_credits.add_consumed", lambda org, s: consumed.append((org, s)))
        monkeypatch.setattr(reaper.manager, "send_job_status", lambda *a, **k: None)

        queue = InMemoryJobState()
        job = GPUJob(
            JobType.INFERENCE, "shot", org_id="user-org", billable_frames=100, current_frame=90, phase="keying"
        )
        queue.submit(job)
        claimed = queue.claim_job("n1")
        queue.cancel_job(claimed)

        assert reaper.release_job(queue, claimed) == JobStatus.CANCELLED
        assert consumed == [("user-org", 135.0)]


class TestCancelPhasesAndLegacy:
    @pytest.mark.parametrize("phase", ["downloading", "first_pass"])
    def test_cancel_before_keying_is_free(self, phase):
        job = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.CANCELLED,
            billable_frames=100,
            current_frame=40,
            phase=phase,
        )
        assert credit_guard.job_price_for_job(job) == 0.0

    def test_cancel_halfway_pays_half_and_clamps_bounds(self):
        half = GPUJob(
            JobType.INFERENCE, "shot", status=JobStatus.CANCELLED, billable_frames=100, current_frame=50, phase="keying"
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

    def test_finding1_legacy_none_vs_real_zero_never_trusts_node_total(self):
        real_zero = GPUJob(JobType.INFERENCE, "shot", status=JobStatus.COMPLETED, billable_frames=0, total_frames=10**9)
        assert credit_guard.job_price_for_job(real_zero) == 0.0

        legacy_no_server_count = GPUJob(
            JobType.INFERENCE, "shot", status=JobStatus.COMPLETED, billable_frames=None, total_frames=10**9
        )
        assert credit_guard.job_price_for_job(legacy_no_server_count) == 0.0

        legacy_with_server_count = GPUJob(
            JobType.INFERENCE,
            "shot",
            status=JobStatus.COMPLETED,
            billable_frames=None,
            total_frames=10**9,
            params={"frame_range": [10, 29]},
        )
        assert credit_guard.job_price_for_job(legacy_with_server_count, clip_frame_count=500) == 20 * 1.5
        assert (
            credit_guard.job_price_for_job(
                GPUJob(JobType.INFERENCE, "shot", status=JobStatus.COMPLETED, billable_frames=None, total_frames=10**9),
                clip_frame_count=30,
            )
            == 30 * 1.5
        )


class TestEstimateAndShards:
    def test_estimate_equals_charge_and_wall_clock_uses_history(self, monkeypatch):
        queue = GPUJobQueue()
        hist_job = GPUJob(
            JobType.INFERENCE,
            "old",
            status=JobStatus.COMPLETED,
            total_frames=100,
            started_at=1000.0,
            completed_at=1400.0,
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


class TestSubmissionsAndQueuedWork:
    def _patch_jobs_routes(self, monkeypatch, queue, org_id, clips):
        fake_service = SimpleNamespace(scan_clips=lambda _d: clips)
        monkeypatch.setattr(jobs_routes, "get_queue", lambda: queue)
        monkeypatch.setattr(jobs_routes, "get_service", lambda: fake_service)
        monkeypatch.setattr(jobs_routes, "_check_maintenance", lambda: None)
        monkeypatch.setattr(jobs_routes, "get_current_user", lambda _r: UserContext(user_id="u1", tier="member"))
        monkeypatch.setattr("web.api.org_isolation.resolve_clips_dir", lambda _r: "/tmp")
        monkeypatch.setattr("web.api.org_isolation.resolve_org_id", lambda _r: org_id)
        monkeypatch.setattr("web.api.credit_guard.resolve_org_id", lambda _r: org_id)
        monkeypatch.setattr(
            "web.api.credit_guard.get_current_user", lambda _r: UserContext(user_id="u1", tier="member")
        )
        monkeypatch.setattr("web.api.tier_limits.check_tier_limits", lambda *a, **k: None)
        monkeypatch.setattr("web.api.routes.clips.set_job_min_vram", lambda *a, **k: None)
        monkeypatch.setattr(jobs_routes, "_maybe_set_waiting_for_vram", lambda *a, **k: None)
        return fake_service

    def test_finding1_rejects_missing_or_zero_frame_clips(self, org_env, monkeypatch):
        store, queue = org_env
        home = store.ensure_personal_org("u1", "a@example.test")
        empty = _fake_clip("empty", ClipState.RAW, 0)
        self._patch_jobs_routes(monkeypatch, queue, home.org_id, [empty])

        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_inference(jobs_routes.InferenceJobRequest(clip_names=["missing"]), _req(home.org_id))
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_inference(jobs_routes.InferenceJobRequest(clip_names=["empty"]), _req(home.org_id))
        assert exc.value.status_code == 422
        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_gvm(jobs_routes.GVMJobRequest(clip_names=["missing"]), _req(home.org_id))
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_gvm(jobs_routes.GVMJobRequest(clip_names=["empty"]), _req(home.org_id))
        assert exc.value.status_code == 422
        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_videomama(jobs_routes.VideoMaMaJobRequest(clip_names=["missing"]), _req(home.org_id))
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_videomama(jobs_routes.VideoMaMaJobRequest(clip_names=["empty"]), _req(home.org_id))
        assert exc.value.status_code == 422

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

        queued = GPUJob(JobType.INFERENCE, "clip1", org_id=home.org_id, billable_frames=2000)
        queue.submit(queued)

        with pytest.raises(HTTPException) as exc:
            credit_guard.check_credit_balance(_req(team.org_id), 3000.0)
        assert exc.value.status_code == 402
        assert "queued" in exc.value.detail.lower()
        assert lookups["count"] == 1

        lookups["count"] = 0
        with pytest.raises(ValueError, match="queued"):
            credit_guard.check_credit_balance_by_org(team.org_id, 3000.0)
        assert lookups["count"] == 1

        credit_guard.check_credit_balance(_req(team.org_id), 300.0)

        claimed = queue.claim_job("n1")
        with pytest.raises(ValueError, match="queued"):
            credit_guard.check_credit_balance_by_org(team.org_id, 3000.0)
        credit_guard.check_credit_balance_by_org(team.org_id, 3000.0, exclude_job_ids={claimed.id})

    def test_finding12_and_13_extract_pipeline_pending_and_dedup_by_id(self, org_env, monkeypatch):
        store, queue = org_env
        home = store.ensure_personal_org("u1", "a@example.test")
        e1 = _fake_clip("e1", ClipState.EXTRACTING, 2000, asset_type="video")
        e2 = _fake_clip("e2", ClipState.EXTRACTING, 2000, asset_type="video")
        fake_service = self._patch_jobs_routes(monkeypatch, queue, home.org_id, [e1])

        jobs_routes.submit_pipeline(jobs_routes.PipelineJobRequest(clip_names=["e1"]), _req(home.org_id))
        assert len(queue.queue_snapshot) == 1
        assert queue.queue_snapshot[0].params["_estimated_billable_frames"] == 2000

        # Separate pipeline request sees the queued extract job's future inference cost.
        fake_service.scan_clips = lambda _d: [e2]
        with pytest.raises(HTTPException) as exc:
            jobs_routes.submit_pipeline(jobs_routes.PipelineJobRequest(clip_names=["e2"]), _req(home.org_id))
        assert exc.value.status_code == 402
        assert "queued" in exc.value.detail.lower()

        # Finding 13: a job appearing in both queue_snapshot and running_jobs is counted once.
        dup_job = GPUJob(JobType.INFERENCE, "dup", org_id=home.org_id, billable_frames=2000)
        fake_queue = SimpleNamespace(queue_snapshot=[dup_job], running_jobs=[dup_job])
        monkeypatch.setattr("web.api.deps.get_queue", lambda: fake_queue)
        totals = credit_guard._pending_seconds_by_org({home.org_id})
        assert totals[home.org_id] == 3000.0

    def test_finding5_parallel_submissions_serialized_per_owner(self, org_env, monkeypatch):
        store, queue = org_env
        home = store.ensure_personal_org("u1", "a@example.test")
        clips = [_fake_clip(f"c{i}", ClipState.RAW, 2000) for i in range(5)]
        self._patch_jobs_routes(monkeypatch, queue, home.org_id, clips)

        results: list[str] = []
        lock = threading.Lock()
        barrier = threading.Barrier(5)

        def _submit(idx: int):
            barrier.wait()
            try:
                jobs_routes.submit_inference(jobs_routes.InferenceJobRequest(clip_names=[f"c{idx}"]), _req(home.org_id))
                with lock:
                    results.append("ok")
            except HTTPException as exc:
                with lock:
                    results.append(str(exc.status_code))

        threads = [threading.Thread(target=_submit, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert results.count("ok") == 1
        assert results.count("402") == 4
        assert len(queue.queue_snapshot) == 1

    def test_finding9_pipeline_started_while_extracting_applies_frame_range(self):
        clip = _fake_clip("clip", ClipState.RAW, 300)
        service = SimpleNamespace(scan_clips=lambda _d: [clip])
        queue = GPUJobQueue()
        job = GPUJob(
            JobType.VIDEO_EXTRACT,
            "clip",
            billable_frames=0,
            params={
                "pipeline": True,
                "frame_range": None,
                "inference_params": {"frame_start": 0, "frame_end": 9},
            },
        )
        worker._chain_next_pipeline_step(job, queue, "/tmp/clip", service)
        chained = queue.next_job()
        assert chained is not None
        assert chained.params["frame_range"] == [0, 9]
        assert chained.params["_clip_frame_count"] == 300
        assert chained.billable_frames == 10

    def test_worker_chain_sets_billable_frames_respecting_frame_range(self):
        clip = _fake_clip("clip", ClipState.RAW, 240)
        service = SimpleNamespace(scan_clips=lambda _d: [clip])
        queue = GPUJobQueue()
        job = GPUJob(
            JobType.VIDEO_EXTRACT, "clip", billable_frames=0, params={"pipeline": True, "frame_range": [10, 49]}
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

        legacy = GPUJob(JobType.INFERENCE, "old", billable_frames=None)
        assert GPUJob.from_dict(legacy.to_dict()).billable_frames is None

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
        job = GPUJob(JobType.INFERENCE, "shot", org_id="org-1", shard_group="g1", billable_frames=77)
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
            JobType.GVM_ALPHA, "shot", status=JobStatus.COMPLETED, billable_frames=88, total_frames=5, org_id="org-1"
        )
        queue._history.append(job)
        app_mod._save_history_snapshot(queue)

        saved = memory_storage.load_job_history()
        assert len(saved) == 1
        assert saved[0]["billable_frames"] == 88

        restored = GPUJob(JobType(saved[0]["job_type"]), saved[0]["clip_name"])
        raw = saved[0].get("billable_frames")
        restored.billable_frames = None if raw is None else max(0, int(raw))
        assert restored.billable_frames == 88
