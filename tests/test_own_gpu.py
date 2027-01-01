"""Your own jobs on your own GPU are free and earn nothing. Credits come from running other people's clips."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import fakeredis
import pytest
from fastapi import HTTPException

from backend.job_queue import OWN_NODES_ONLY, GPUJob, JobStatus, JobType
from tests.test_legacy_state_import_postgres import backend  # noqa: F401  (fixture)
from tests.test_org_limits import _request, store  # noqa: F401  (fixture)
from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import credit_guard, redis_state
from web.api.gpu_credits import add_consumed, get_org_credits
from web.api.nodes import NodeInfo
from web.api.routes import jobs as jobs_routes
from web.api.routes import nodes as nodes_routes
from web.api.state import InMemoryJobState

SPENT = 100 * 3600


def _node(org_id: str, **kw) -> NodeInfo:
    return NodeInfo(**{"node_id": "n1", "name": "n1", "host": "h", "org_id": org_id, "vram_total_gb": 24.0, **kw})


def _job(org_id: str, job_type=JobType.INFERENCE, **kw) -> GPUJob:
    return GPUJob(job_type, kw.pop("clip", "shot"), org_id=org_id, billable_frames=100, **kw)


@pytest.fixture(params=["mem", "redis"])
def queue(request, monkeypatch):
    if request.param == "mem":
        return InMemoryJobState()
    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_state, "get_redis", lambda: r)
    monkeypatch.setattr(redis_state, "run_script", lambda n, s, keys, args: r.eval(s, len(keys), *keys, *args))
    return redis_state.RedisJobState()


class TestCharge:
    def _run(self, job_org, node_org, **node):
        credit_guard.charge_job(_job(job_org), status="completed", node=_node(node_org, **node))
        return get_org_credits(job_org).consumed_seconds, get_org_credits(node_org).contributed_seconds

    @pytest.mark.parametrize("visibility", ["private", "shared"])
    def test_same_org_is_free(self, store, visibility):  # noqa: F811
        org = store.ensure_personal_org("u1", "a@example.test").org_id
        assert self._run(org, org, visibility=visibility) == (0, 0)

    def test_another_org_of_the_same_owner_is_free(self, store):  # noqa: F811
        home = store.ensure_personal_org("u1", "a@example.test").org_id
        team = store.create_org("Team", "u1").org_id
        assert self._run(team, home, visibility="shared") == (0, 0)
        assert self._run(home, team, visibility="shared") == (0, 0)

    def test_someone_elses_job_is_charged_and_earns(self, store):  # noqa: F811
        mine = store.ensure_personal_org("u1", "a@example.test").org_id
        theirs = store.ensure_personal_org("u2", "b@example.test").org_id
        assert self._run(theirs, mine, visibility="shared") == (150, 150)

    def test_a_member_of_the_team_still_earns_from_the_owners_team(self, store):  # noqa: F811
        team = store.create_org("Team", "u1").org_id
        store.add_member(team, "u2", role="member")
        helper = store.ensure_personal_org("u2", "b@example.test").org_id
        assert self._run(team, helper, visibility="shared") == (150, 150)


class TestClaim:
    def test_only_the_orgs_own_node_gets_the_job(self, queue):
        queue.submit(_job("o1", params={OWN_NODES_ONLY: True}))
        assert queue.claim_job("other", claimer_org="o2") is None
        assert queue.claim_job("no-org") is None
        assert queue.claim_job("local:a", accepted_types=["inference"]) is None
        assert queue.claim_job("mine", claimer_org="o1").claimed_by == "mine"

    def test_other_jobs_are_not_held_up(self, queue):
        queue.submit(_job("o1", params={OWN_NODES_ONLY: True}))
        queue.submit(_job("o1", clip="paid"))
        assert queue.claim_job("other", claimer_org="o2").clip_name == "paid"

    def test_the_server_still_extracts_for_a_pipeline(self, queue):
        queue.submit(_job("o1", JobType.VIDEO_EXTRACT, params={OWN_NODES_ONLY: True}))
        assert queue.claim_job("local:a") is not None

    def test_waiting_message_goes_away_when_claimed(self, queue):
        job = _job("o1", params={OWN_NODES_ONLY: True})
        job.error_message = "Waiting for a node with your own GPU."
        queue.submit(job)
        assert queue.claim_job("mine", claimer_org="o1").error_message is None


class TestSubmitWithoutCredits:
    @pytest.fixture
    def ctx(self, store, monkeypatch):  # noqa: F811
        org = store.ensure_personal_org("u1", "a@example.test").org_id
        add_consumed(org, SPENT)
        nodes: list[NodeInfo] = []
        state = SimpleNamespace(list_nodes=lambda: nodes)
        q = InMemoryJobState()
        monkeypatch.setattr("web.api.deps.get_node_state", lambda: state)
        monkeypatch.setattr(jobs_routes, "get_node_state", lambda: state)
        monkeypatch.setattr("web.api.deps.get_queue", lambda: q)
        monkeypatch.setattr("web.api.tier_limits.check_tier_limits", lambda *a, **k: None)
        monkeypatch.setattr("web.api.routes.clips.set_job_min_vram", lambda job, clip: None)
        return SimpleNamespace(org=org, nodes=nodes, queue=q, request=_request(tier="member", org_id=org))

    def _submit(self, ctx, job_type=JobType.INFERENCE, **kw):
        return jobs_routes._stamp_job(_job(ctx.org, job_type, **kw), ctx.request, estimated_seconds=150)

    def test_refused_without_an_own_gpu(self, ctx):
        ctx.nodes.append(_node("someone-else", visibility="shared"))
        with pytest.raises(HTTPException) as exc:
            self._submit(ctx)
        assert exc.value.status_code == 402

    def test_refused_when_the_own_gpu_is_too_small(self, ctx):
        ctx.nodes.append(_node(ctx.org, vram_total_gb=4.0))
        with pytest.raises(HTTPException):
            self._submit(ctx, min_vram_gb=10.0)

    @pytest.mark.parametrize("job_type", [JobType.INFERENCE, JobType.VIDEO_EXTRACT])
    def test_accepted_for_the_own_gpu_only(self, ctx, job_type):
        ctx.nodes.append(_node(ctx.org))
        job = self._submit(ctx, job_type)
        assert job.params[OWN_NODES_ONLY] is True
        ctx.queue.submit(job)
        assert credit_guard._pending_seconds_by_org({ctx.org}) == {}

    def test_normal_job_when_credits_are_left(self, ctx):
        from web.api.gpu_credits import add_contributed

        add_contributed(ctx.org, SPENT, kind="node")
        ctx.nodes.append(_node(ctx.org))
        assert OWN_NODES_ONLY not in self._submit(ctx).params


def test_opting_out_of_shared_nodes_keeps_your_own_shared_node(monkeypatch):
    q = InMemoryJobState()
    node = _node("o1", visibility="shared", status="online")
    monkeypatch.setattr(type(node), "is_alive", property(lambda _s: True))
    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_: None)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: q)
    monkeypatch.setattr(nodes_routes, "_get_node_owner_id", lambda *_: None)
    monkeypatch.setattr("web.api.routes.admin.is_maintenance_active", lambda: False)
    monkeypatch.setattr("web.api.org_prefs.get_orgs_disallowing_shared_nodes", lambda: {"o1", "o2"})
    monkeypatch.setattr(
        "web.api.node_reputation.get_reputation", lambda *_: SimpleNamespace(completed_jobs=0, failed_jobs=0)
    )
    monkeypatch.setattr(
        nodes_routes,
        "get_node_state",
        lambda: SimpleNamespace(get_node=lambda _i: node, set_idle=lambda _i: None, set_busy=lambda *_: None),
    )
    # The claim is what matters here; stop right after it.
    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _d: []))
    monkeypatch.setattr(nodes_routes, "_node_clips_dir", lambda *a, **k: (_ for _ in ()).throw(ValueError()))
    theirs, mine = _job("o2", clip="theirs"), _job("o1", clip="mine")
    q.submit(theirs)
    q.submit(mine)
    asyncio.run(nodes_routes.get_next_job("n1", _request(), None))
    assert mine.status != JobStatus.QUEUED
    assert theirs.status == JobStatus.QUEUED
