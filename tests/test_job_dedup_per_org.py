"""Tests for per-org job deduplication, preview replacement, and progress scoping (CKC-109).

Runs against both GPUJobQueue (in-memory) and RedisJobState (fakeredis).
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import fakeredis
import pytest
from fastapi import HTTPException

from backend.job_queue import GPUJob, GPUJobQueue, JobStatus, JobType
from web.api.auth import UserContext
from web.api.redis_state import RedisJobState
from web.api.schemas import InferenceJobRequest


@pytest.fixture()
def fake_redis(monkeypatch):
    """Provide a fakeredis client wired into web.api.redis_client."""
    server = fakeredis.FakeServer()
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr("web.api.redis_client._client", client)
    monkeypatch.setattr("web.api.redis_client._REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setattr("web.api.deps._state", None)
    # Clear Lua script cache so scripts get loaded on the fake server
    import web.api.redis_client as rc

    rc._script_shas.clear()
    return client


@pytest.fixture(params=["memory", "redis"])
def queue(request, fake_redis):
    if request.param == "memory":
        return GPUJobQueue()
    return RedisJobState()


@pytest.fixture()
def redis_queue(fake_redis):
    return RedisJobState()


def _make_job(
    clip_name: str = "shot_010",
    job_type: JobType = JobType.INFERENCE,
    org_id: str | None = None,
    submitted_by: str | None = None,
) -> GPUJob:
    return GPUJob(job_type=job_type, clip_name=clip_name, org_id=org_id, submitted_by=submitted_by)


def _seed_raw_redis_job(client, job_id: str, payload: dict, *, running: bool = False) -> None:
    client.set(f"ck:job:{job_id}", json.dumps(payload))
    if running:
        client.sadd("ck:jobs:running", job_id)
    else:
        client.zadd("ck:queue", {job_id: -1.0})


def _make_request(user: UserContext, org_id: str | None = None) -> MagicMock:
    req = MagicMock()
    req.state.user = user
    req.headers = {"X-Org-Id": org_id} if org_id else {}
    req.query_params = {}
    return req


class TestSubmitDedupPerOrg:
    def test_two_orgs_can_queue_and_run_same_clip(self, queue):
        job_a = _make_job("shot_010", org_id="org-a")
        job_b = _make_job("shot_010", org_id="org-b")

        assert queue.submit(job_a) is True
        assert queue.submit(job_b) is True
        assert queue.pending_count == 2

        claimed_a = queue.claim_job("node-a", org_id="org-a")
        claimed_b = queue.claim_job("node-b", org_id="org-b")
        assert claimed_a is not None and claimed_a.id == job_a.id
        assert claimed_b is not None and claimed_b.id == job_b.id
        assert {j.id for j in queue.running_jobs} == {job_a.id, job_b.id}

    def test_org_b_can_queue_while_org_a_is_running_same_clip(self, queue):
        job_a = _make_job("shot_010", org_id="org-a")
        job_b = _make_job("shot_010", org_id="org-b")

        assert queue.submit(job_a) is True
        claimed_a = queue.claim_job("node-a", org_id="org-a")
        assert claimed_a is not None and claimed_a.status == JobStatus.RUNNING

        assert queue.submit(job_b) is True
        claimed_b = queue.claim_job("node-b", org_id="org-b")
        assert claimed_b is not None and claimed_b.id == job_b.id
        assert len(queue.running_jobs) == 2

    def test_duplicate_in_same_org_rejected_queued_and_running(self, queue):
        job_a1 = _make_job("shot_010", org_id="org-a")
        job_a2 = _make_job("shot_010", org_id="org-a")
        job_a3 = _make_job("shot_010", org_id="org-a")
        job_b1 = _make_job("shot_010", org_id="org-b")
        job_b2 = _make_job("shot_010", org_id="org-b")

        assert queue.submit(job_a1) is True
        assert queue.submit(job_a2) is False

        claimed_a = queue.claim_job("node-a", org_id="org-a")
        assert claimed_a is not None
        assert queue.submit(job_a3) is False

        assert queue.submit(job_b1) is True
        claimed_b = queue.claim_job("node-b", org_id="org-b")
        assert claimed_b is not None
        assert queue.submit(job_b2) is False

    def test_orgless_jobs_count_as_one_group(self, queue):
        job_none = _make_job("shot_010", org_id=None)
        job_empty = _make_job("shot_010", org_id="")
        job_org = _make_job("shot_010", org_id="org-a")

        assert queue.submit(job_none) is True
        assert queue.submit(_make_job("shot_010", org_id=None)) is False
        assert queue.submit(job_empty) is False
        assert queue.submit(job_org) is True

        queue.start_job(job_none)
        assert queue.submit(_make_job("shot_010", org_id=None)) is False
        assert queue.submit(_make_job("shot_010", org_id="")) is False

    def test_two_users_without_org_share_dedup_group(self, queue):
        job_u1 = _make_job("shot_010", org_id=None, submitted_by="user-1")
        job_u2 = _make_job("shot_010", org_id=None, submitted_by="user-2")

        assert queue.submit(job_u1) is True
        assert queue.submit(job_u2) is False

    @pytest.mark.parametrize("org_variant", ["missing", "null", "empty"])
    @pytest.mark.parametrize("running", [False, True])
    def test_redis_raw_orgless_variants_count_as_one_group(self, redis_queue, fake_redis, org_variant, running):
        payload = {
            "id": "legacy-1",
            "job_type": "inference",
            "clip_name": "shot_010",
            "params": {},
            "status": "running" if running else "queued",
        }
        if org_variant == "null":
            payload["org_id"] = None
        elif org_variant == "empty":
            payload["org_id"] = ""

        _seed_raw_redis_job(fake_redis, "legacy-1", payload, running=running)

        assert redis_queue.submit(_make_job("shot_010", org_id=None)) is False
        assert redis_queue.submit(_make_job("shot_010", org_id="")) is False
        assert redis_queue.submit(_make_job("shot_010", org_id="org-a")) is True


class TestPreviewReprocessPerOrg:
    def test_preview_reprocess_only_replaces_same_org(self, queue):
        a1 = _make_job("shot_010", job_type=JobType.PREVIEW_REPROCESS, org_id="org-a")
        b1 = _make_job("shot_010", job_type=JobType.PREVIEW_REPROCESS, org_id="org-b")
        a2 = _make_job("shot_010", job_type=JobType.PREVIEW_REPROCESS, org_id="org-a")

        assert queue.submit(a1) is True
        assert queue.submit(b1) is True
        assert {j.id for j in queue.queue_snapshot} == {a1.id, b1.id}

        assert queue.submit(a2) is True
        assert {j.id for j in queue.queue_snapshot} == {a2.id, b1.id}
        found_a1 = queue.find_job_by_id(a1.id)
        assert (found_a1 or a1).status == JobStatus.CANCELLED
        assert queue.find_job_by_id(b1.id).status == JobStatus.QUEUED

    def test_preview_reprocess_orgless_replaces_only_orgless(self, queue):
        org_a = _make_job("shot_010", job_type=JobType.PREVIEW_REPROCESS, org_id="org-a")
        none_1 = _make_job("shot_010", job_type=JobType.PREVIEW_REPROCESS, org_id=None)
        empty_2 = _make_job("shot_010", job_type=JobType.PREVIEW_REPROCESS, org_id="")

        assert queue.submit(org_a) is True
        assert queue.submit(none_1) is True
        assert queue.submit(empty_2) is True

        assert {j.id for j in queue.queue_snapshot} == {org_a.id, empty_2.id}
        found_none = queue.find_job_by_id(none_1.id)
        assert (found_none or none_1).status == JobStatus.CANCELLED

    @pytest.mark.parametrize("org_variant", ["missing", "null", "empty"])
    def test_redis_preview_reprocess_replaces_raw_orgless_only(self, redis_queue, fake_redis, org_variant):
        payload = {
            "id": "legacy-prev",
            "job_type": "preview_reprocess",
            "clip_name": "shot_010",
            "params": {},
            "status": "queued",
        }
        if org_variant == "null":
            payload["org_id"] = None
        elif org_variant == "empty":
            payload["org_id"] = ""

        _seed_raw_redis_job(fake_redis, "legacy-prev", payload, running=False)
        org_a = _make_job("shot_010", job_type=JobType.PREVIEW_REPROCESS, org_id="org-a")
        assert redis_queue.submit(org_a) is True
        assert {j.id for j in redis_queue.queue_snapshot} == {"legacy-prev", org_a.id}

        new_orgless = _make_job("shot_010", job_type=JobType.PREVIEW_REPROCESS, org_id=None)
        assert redis_queue.submit(new_orgless) is True
        assert {j.id for j in redis_queue.queue_snapshot} == {org_a.id, new_orgless.id}
        assert redis_queue.find_job_by_id("legacy-prev").status == JobStatus.CANCELLED


class TestReportProgressPerOrg:
    def test_report_progress_updates_matching_org_only(self, queue):
        job_a = _make_job("shot_010", org_id="org-a")
        job_b = _make_job("shot_010", org_id="org-b")
        assert queue.submit(job_a) is True
        assert queue.submit(job_b) is True
        claimed_a = queue.claim_job("node-a", org_id="org-a")
        claimed_b = queue.claim_job("node-b", org_id="org-b")
        assert claimed_a is not None and claimed_b is not None

        queue.report_progress("shot_010", 10, 10, org_id="org-b")

        refreshed_a = queue.find_job_by_id(job_a.id)
        refreshed_b = queue.find_job_by_id(job_b.id)
        assert refreshed_a.current_frame == 0 and refreshed_a.total_frames == 0
        assert refreshed_b.current_frame == 10 and refreshed_b.total_frames == 10

    def test_report_progress_empty_org_updates_orgless_only(self, queue):
        job_a = _make_job("shot_010", org_id="org-a")
        job_none = _make_job("shot_010", org_id=None)
        assert queue.submit(job_a) is True
        assert queue.submit(job_none) is True
        # Start org-a first so it sits ahead of orgless in the running list.
        queue.start_job(job_a)
        queue.start_job(job_none)

        queue.report_progress("shot_010", 5, 5, org_id="")

        refreshed_a = queue.find_job_by_id(job_a.id)
        refreshed_none = queue.find_job_by_id(job_none.id)
        assert refreshed_a.current_frame == 0 and refreshed_a.total_frames == 0
        assert refreshed_none.current_frame == 5 and refreshed_none.total_frames == 5


class TestInferenceRoutePerOrg:
    def test_two_orgs_submit_same_clip_no_409(self, queue, tmp_path, monkeypatch):
        import web.api.org_isolation as iso_mod
        import web.api.orgs as orgs_mod
        import web.api.routes.jobs as jobs_mod
        import web.api.tier_limits as tier_limits_mod

        orgs_mod._org_store = None
        iso_mod.set_base_clips_dir(str(tmp_path))
        monkeypatch.setattr(iso_mod, "AUTH_ENABLED", True)

        store = orgs_mod.get_org_store()
        org_a = store.create_org("Org A", "user-a")
        org_b = store.create_org("Org B", "user-b")
        user_a = UserContext(user_id="user-a", email="a@test.com", tier="member")
        user_b = UserContext(user_id="user-b", email="b@test.com", tier="member")

        clip_a = SimpleNamespace(
            name="shot_010", root_path=os.path.join(str(tmp_path), org_a.org_id, "shot_010"), input_asset=None
        )
        clip_b = SimpleNamespace(
            name="shot_010", root_path=os.path.join(str(tmp_path), org_b.org_id, "shot_010"), input_asset=None
        )
        service = MagicMock()
        service.scan_clips.side_effect = lambda d: [clip_a] if org_a.org_id in d else [clip_b]

        monkeypatch.setattr(jobs_mod, "get_queue", lambda: queue)
        monkeypatch.setattr(jobs_mod, "get_service", lambda: service)
        monkeypatch.setattr(jobs_mod, "check_credit_balance", lambda *a, **k: None)
        monkeypatch.setattr(jobs_mod, "_maybe_set_waiting_for_vram", lambda *a, **k: None)
        monkeypatch.setattr(tier_limits_mod, "check_tier_limits", lambda *a, **k: None)
        monkeypatch.setattr("web.api.routes.clips.set_job_min_vram", lambda job, clip=None: 0.0)

        try:
            req = InferenceJobRequest(clip_names=["shot_010"])
            submitted_a = jobs_mod.submit_inference(req, _make_request(user_a, org_a.org_id))
            assert len(submitted_a) == 1

            # Org B must not get 409 for its own shot_010.
            submitted_b = jobs_mod.submit_inference(req, _make_request(user_b, org_b.org_id))
            assert len(submitted_b) == 1

            # Real duplicate inside Org A is still refused.
            with pytest.raises(HTTPException) as exc:
                jobs_mod.submit_inference(req, _make_request(user_a, org_a.org_id))
            assert exc.value.status_code == 409

            # Still refused while Org A's job is running.
            claimed_a = queue.claim_job("node-a", org_id=org_a.org_id)
            assert claimed_a is not None
            with pytest.raises(HTTPException) as exc:
                jobs_mod.submit_inference(req, _make_request(user_a, org_a.org_id))
            assert exc.value.status_code == 409
        finally:
            orgs_mod._org_store = None

    def test_two_users_without_orgs_get_separate_personal_orgs(self, queue, tmp_path, monkeypatch):
        import web.api.org_isolation as iso_mod
        import web.api.orgs as orgs_mod
        import web.api.routes.jobs as jobs_mod
        import web.api.tier_limits as tier_limits_mod

        orgs_mod._org_store = None
        iso_mod.set_base_clips_dir(str(tmp_path))
        monkeypatch.setattr(iso_mod, "AUTH_ENABLED", True)

        user_1 = UserContext(user_id="no-org-1", email="u1@test.com", tier="member")
        user_2 = UserContext(user_id="no-org-2", email="u2@test.com", tier="member")

        service = MagicMock()
        service.scan_clips.side_effect = lambda d: [
            SimpleNamespace(name="shot_010", root_path=os.path.join(d, "shot_010"), input_asset=None)
        ]

        monkeypatch.setattr(jobs_mod, "get_queue", lambda: queue)
        monkeypatch.setattr(jobs_mod, "get_service", lambda: service)
        monkeypatch.setattr(jobs_mod, "check_credit_balance", lambda *a, **k: None)
        monkeypatch.setattr(jobs_mod, "_maybe_set_waiting_for_vram", lambda *a, **k: None)
        monkeypatch.setattr(tier_limits_mod, "check_tier_limits", lambda *a, **k: None)
        monkeypatch.setattr("web.api.routes.clips.set_job_min_vram", lambda job, clip=None: 0.0)

        try:
            req = InferenceJobRequest(clip_names=["shot_010"])
            submitted_1 = jobs_mod.submit_inference(req, _make_request(user_1))
            submitted_2 = jobs_mod.submit_inference(req, _make_request(user_2))
            assert len(submitted_1) == 1
            assert len(submitted_2) == 1

            job_1 = queue.find_job_by_id(submitted_1[0].id)
            job_2 = queue.find_job_by_id(submitted_2[0].id)
            assert job_1.org_id and job_2.org_id
            assert job_1.org_id != job_2.org_id
        finally:
            orgs_mod._org_store = None
