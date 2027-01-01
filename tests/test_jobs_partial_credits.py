"""Submitting several clips without credits for all of them queues what fits and lists the rest."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.clip_state import ClipState
from backend.job_queue import GPUJobQueue
from web.api import credit_guard
from web.api.auth import UserContext
from web.api.routes import jobs as jobs_routes
from web.api.schemas import ExtractJobRequest, InferenceJobRequest, JobBatchResponse, PipelineJobRequest


def _clip(name, frames, state=ClipState.RAW):
    asset = SimpleNamespace(frame_count=frames, asset_type="sequence")
    return SimpleNamespace(name=name, state=state, root_path=f"/tmp/{name}", input_asset=asset)


@pytest.fixture
def submit(monkeypatch):
    """Run a submit route for an org with 1000 GPU-seconds (1.5 per frame) and nothing else."""
    queue = GPUJobQueue()
    clips = []
    user = UserContext(user_id="u1", tier="member")
    org = credit_guard.OrgCredits(org_id="o1", contributed_seconds=0, consumed_seconds=0)

    monkeypatch.setattr(credit_guard, "AUTH_ENABLED", True)
    monkeypatch.setattr(credit_guard, "CREDIT_RATIO", 2.0)
    monkeypatch.setattr(credit_guard, "CREDIT_GRACE", 1000.0)
    monkeypatch.setitem(credit_guard.SECONDS_PER_FRAME, "inference", 1.5)
    monkeypatch.setattr(credit_guard, "get_budget", lambda _o: credit_guard.Budget(org=org, others=[]))
    monkeypatch.setattr("web.api.deps.get_queue", lambda: queue)
    monkeypatch.setattr(credit_guard, "resolve_org_id", lambda _r: "o1")
    monkeypatch.setattr(credit_guard, "get_current_user", lambda _r: user)
    monkeypatch.setattr(jobs_routes, "restrict_to_own_nodes", lambda *_a: False)
    monkeypatch.setattr(jobs_routes, "get_current_user", lambda _r: user)
    monkeypatch.setattr(jobs_routes, "_submit_lock", lambda _r: credit_guard.owner_credit_lock(None))
    monkeypatch.setattr(jobs_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(jobs_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _d: clips))
    monkeypatch.setattr(jobs_routes, "_check_maintenance", lambda: None)
    monkeypatch.setattr(jobs_routes, "_maybe_set_waiting_for_vram", lambda _j: None)
    monkeypatch.setattr("web.api.routes.clips.set_job_min_vram", lambda *_a: None)
    monkeypatch.setattr("web.api.tier_limits.check_tier_limits", lambda *_a, **_k: None)
    monkeypatch.setattr("web.api.org_isolation.resolve_clips_dir", lambda _r: "/tmp")
    monkeypatch.setattr("web.api.org_isolation.resolve_org_id", lambda _r: "o1")

    def _submit(kind, *frames):
        clips[:] = [_clip(f"c{i}", n) for i, n in enumerate(frames)]
        names = [c.name for c in clips]
        route, model = {
            "inference": (jobs_routes.submit_inference, InferenceJobRequest),
            "pipeline": (jobs_routes.submit_pipeline, PipelineJobRequest),
        }[kind]
        return JobBatchResponse.model_validate(route(model(clip_names=names), object()))

    _submit.queue = queue
    _submit.org = org
    return _submit


def _names(items):
    return [i.clip_name for i in items]


@pytest.mark.parametrize("kind", ["inference", "pipeline"])
def test_clips_past_the_balance_are_left_out(submit, kind):
    # Each clip fits alone; the queued first one uses up the room for the second.
    result = submit(kind, 400, 400, 400)
    assert _names(result.queued) == ["c0"]
    assert _names(result.left_out) == ["c1", "c2"]
    assert "GPU credit limit" in result.left_out[0].reason
    assert _names(submit.queue.queue_snapshot) == ["c0"]


def test_a_later_smaller_clip_can_still_fit(submit):
    result = submit("inference", 400, 400, 100)
    assert _names(result.queued) == ["c0", "c2"]
    assert _names(result.left_out) == ["c1"]


def test_nothing_left_out_when_all_fit(submit):
    result = submit("inference", 100, 100)
    assert _names(result.queued) == ["c0", "c1"]
    assert result.left_out == []


@pytest.mark.parametrize("kind", ["inference", "pipeline"])
def test_nothing_queued_is_still_402_with_the_first_reason(submit, kind):
    with pytest.raises(HTTPException) as error:
        submit(kind, 800, 900)
    assert error.value.status_code == 402
    assert "Add a node to earn credits" in error.value.detail
    assert submit.queue.queue_snapshot == []


def _limit_at(frames, status):
    def _check(_request, frame_count=0):
        if frame_count == frames:
            raise HTTPException(status_code=status, detail="Limit")

    return _check


@pytest.mark.parametrize("status", [403, 429])
def test_clips_over_a_tier_limit_are_left_out(submit, monkeypatch, status):
    monkeypatch.setattr("web.api.tier_limits.check_tier_limits", _limit_at(200, status))
    result = submit("inference", 100, 200)
    assert _names(result.queued) == ["c0"]
    assert [(i.clip_name, i.reason) for i in result.left_out] == [("c1", "Limit")]
    with pytest.raises(HTTPException) as error:
        submit("inference", 200)
    assert (error.value.status_code, error.value.detail) == (status, "Limit")


def test_other_errors_still_fail_the_request(submit, monkeypatch):
    monkeypatch.setattr("web.api.tier_limits.check_tier_limits", _limit_at(200, 503))
    with pytest.raises(HTTPException) as error:
        submit("inference", 100, 200)
    assert error.value.status_code == 503


def test_extract_uses_the_same_shape(submit):
    result = jobs_routes.submit_extract(ExtractJobRequest(clip_names=["a", "b"]), object())
    assert _names(JobBatchResponse.model_validate(result).queued) == ["a", "b"]
    assert result["left_out"] == []

    submit.org.consumed_seconds = 5000
    with pytest.raises(HTTPException) as error:
        jobs_routes.submit_extract(ExtractJobRequest(clip_names=["c"]), object())
    assert error.value.status_code == 402
