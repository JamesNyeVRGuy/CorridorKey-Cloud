"""Your own jobs on your own GPU are free and earn nothing. Credits come from running other people's clips."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import fakeredis
import pytest
from fastapi import HTTPException

from backend.clip_state import ClipState
from backend.job_queue import OWN_NODES_ONLY, GPUJob, JobStatus, JobType
from tests.test_legacy_state_import_postgres import backend  # noqa: F401  (fixture)
from tests.test_org_limits import _request, store  # noqa: F401  (fixture)
from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import credit_guard, reaper, redis_state, worker
from web.api.gpu_credits import add_consumed, get_org_credits
from web.api.nodes import NodeInfo
from web.api.routes import jobs as jobs_routes
from web.api.routes import nodes as nodes_routes
from web.api.state import InMemoryJobState

SPENT = 100 * 3600


def _node(org_id: str, **kw) -> NodeInfo:
    base = {"node_id": "n1", "name": "n1", "host": "h", "vram_total_gb": 24.0, "last_heartbeat": time.time()}
    return NodeInfo(**{**base, "org_id": org_id, **kw})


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

    def test_a_limited_job_is_free_without_claim_info(self, store):  # noqa: F811
        mine = store.ensure_personal_org("u1", "a@example.test").org_id
        job = _job(mine, params={OWN_NODES_ONLY: [mine]})
        assert credit_guard.charge_job(job, status="completed", node=None) == 0
        assert get_org_credits(mine).consumed_seconds == 0


class TestDecidedAtClaim:
    """The node record can disappear or change hands while a job runs."""

    @pytest.fixture
    def orgs(self, store, monkeypatch):  # noqa: F811
        monkeypatch.setattr("web.api.distributed.shared_client", lambda: None)
        a = store.ensure_personal_org("u1", "a@example.test").org_id
        b = store.ensure_personal_org("u2", "b@example.test").org_id
        return SimpleNamespace(a=a, b=b)

    def _claimed(self, job, node):
        job.claimed_by, job.started_at = node.node_id, time.time()
        nodes_routes._record_claim_info(job, False, None, node)
        return job

    def _balances(self, orgs):
        return get_org_credits(orgs.a).consumed_seconds, get_org_credits(orgs.b).contributed_seconds

    @pytest.mark.parametrize("own_only", [False, True])
    def test_node_registered_again_by_another_account_earns_nothing(self, orgs, own_only):
        params = {OWN_NODES_ONLY: [orgs.a]} if own_only else {}
        job = self._claimed(_job(orgs.a, params=params), _node(orgs.a))
        credit_guard.charge_job(job, status="completed", node=_node(orgs.b, visibility="shared"))
        assert self._balances(orgs) == (0, 0)

    def test_someone_elses_node_that_moved_is_not_paid(self, orgs, store):  # noqa: F811
        third = store.ensure_personal_org("u3", "c@example.test").org_id
        job = self._claimed(_job(orgs.a), _node(third, visibility="shared"))
        credit_guard.charge_job(job, status="completed", node=_node(orgs.b, visibility="shared"))
        assert self._balances(orgs) == (150, 0)

    def test_node_gone_is_still_free(self, orgs):
        job = self._claimed(_job(orgs.a), _node(orgs.a))
        credit_guard.charge_job(job, status="completed", node=None)
        assert self._balances(orgs) == (0, 0)

    def test_cancelled_by_the_reaper_is_still_free(self, orgs, monkeypatch):
        monkeypatch.setattr(reaper.manager, "send_job_status", lambda *a, **k: None)
        q = InMemoryJobState()
        job = _job(orgs.a)
        q.submit(job)
        job = q.claim_job("n1", claimer_org=orgs.a)
        nodes_routes._record_claim_info(job, False, None, _node(orgs.a))
        job.current_frame, job.phase = 50, "keying"
        q.cancel_job(job)
        assert reaper.release_job(q, job) == JobStatus.CANCELLED
        assert self._balances(orgs) == (0, 0)


class TestClaim:
    def test_only_the_orgs_own_node_gets_the_job(self, queue):
        queue.submit(_job("o1", params={OWN_NODES_ONLY: ["o1"]}))
        assert queue.claim_job("other", claimer_org="o2") is None
        assert queue.claim_job("no-org") is None
        assert queue.claim_job("local:a", accepted_types=["inference"]) is None
        assert queue.claim_job("mine", claimer_org="o1").claimed_by == "mine"

    def test_other_jobs_are_not_held_up(self, queue):
        queue.submit(_job("o1", params={OWN_NODES_ONLY: ["o1"]}))
        queue.submit(_job("o1", clip="paid"))
        assert queue.claim_job("other", claimer_org="o2").clip_name == "paid"

    def test_the_server_still_extracts_for_a_pipeline(self, queue):
        queue.submit(_job("o1", JobType.VIDEO_EXTRACT, params={OWN_NODES_ONLY: ["o1"]}))
        assert queue.claim_job("local:a") is not None

    def test_waiting_message_goes_away_when_claimed(self, queue):
        job = _job("o1", params={OWN_NODES_ONLY: ["o1"]})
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
        assert job.params[OWN_NODES_ONLY] == [ctx.org]
        ctx.queue.submit(job)
        assert credit_guard._pending_seconds_by_org({ctx.org}) == {}

    def test_refused_when_the_own_gpu_is_offline(self, ctx):
        ctx.nodes.append(_node(ctx.org, last_heartbeat=time.time() - 600))
        with pytest.raises(HTTPException):
            self._submit(ctx)

    @pytest.mark.parametrize(
        ("visibility", "opted_out", "ok"), [("shared", False, True), ("private", False, False), ("shared", True, False)]
    )
    def test_gpu_in_another_org_of_the_same_owner(self, ctx, store, monkeypatch, visibility, opted_out, ok):  # noqa: F811
        team = store.create_org("Team", "u1").org_id
        monkeypatch.setattr(
            "web.api.org_prefs.get_orgs_disallowing_shared_nodes", lambda: {team} if opted_out else set()
        )
        ctx.nodes.append(_node(ctx.org, visibility=visibility))
        job = _job(team)
        assert credit_guard.restrict_to_own_nodes(job, team) is ok
        if ok:
            ctx.queue.submit(job)
            assert ctx.queue.claim_job("other", claimer_org="o2") is None
            assert ctx.queue.claim_job("home", claimer_org=ctx.org) is not None

    @pytest.fixture
    def chain(self, ctx, monkeypatch):
        """Finish the extraction of a pipeline and return the warnings the user got."""
        warnings = []
        monkeypatch.setattr(worker.manager, "send_job_warning", lambda *a, **k: warnings.append(a[1]))
        clip = SimpleNamespace(
            name="shot",
            root_path="/x",
            state=ClipState.RAW,
            input_asset=SimpleNamespace(frame_count=100, asset_type="sequence"),
        )

        def run(already_limited):
            params = {"pipeline": True, **({OWN_NODES_ONLY: [ctx.org]} if already_limited else {})}
            extract = _job(ctx.org, JobType.VIDEO_EXTRACT, params=params)
            worker._chain_next_pipeline_step(extract, ctx.queue, "/x", SimpleNamespace(scan_clips=lambda _d: [clip]))
            return warnings

        return run

    @pytest.mark.parametrize("already_limited", [True, False])
    def test_pipeline_continues_on_the_own_gpu(self, ctx, chain, already_limited):
        ctx.nodes.append(_node(ctx.org))
        assert chain(already_limited) == []
        (job,) = ctx.queue.queue_snapshot
        assert job.params[OWN_NODES_ONLY] == [ctx.org] and "your own GPU" in job.error_message

    def test_limited_pipeline_continues_while_the_own_gpu_is_offline(self, ctx, chain):
        assert chain(already_limited=True) == []
        (job,) = ctx.queue.queue_snapshot
        assert job.params[OWN_NODES_ONLY] == [ctx.org]

    @pytest.mark.parametrize("already_limited", [True, False])
    def test_pipeline_when_the_node_lookup_fails(self, ctx, chain, monkeypatch, already_limited):
        def broken(*_a):
            raise RuntimeError("database gone")

        monkeypatch.setattr(credit_guard, "restrict_to_own_nodes", broken)
        warnings = chain(already_limited)
        if already_limited:
            (job,) = ctx.queue.queue_snapshot
            assert job.params[OWN_NODES_ONLY] == [ctx.org] and warnings == []
        else:
            assert ctx.queue.queue_snapshot == [] and "Pipeline stopped" in warnings[0]

    def test_retrying_shards_on_the_own_gpu_needs_no_credits(self, ctx, monkeypatch):
        monkeypatch.setattr(jobs_routes, "get_queue", lambda: ctx.queue)
        monkeypatch.setattr("web.api.auth.AUTH_ENABLED", True)
        job = _job(ctx.org, params={OWN_NODES_ONLY: [ctx.org]}, shard_group="g", shard_total=2, submitted_by="u1")
        ctx.queue.submit(job)
        ctx.queue.fail_job(ctx.queue.claim_job("n1", claimer_org=ctx.org), "x")
        assert jobs_routes.retry_shard_group("g", ctx.request)["resubmitted"] == 1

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
    theirs = _job("o2", clip="theirs")
    mine = _job("o1", clip="mine", params={OWN_NODES_ONLY: ["o1"]})
    q.submit(theirs)
    q.submit(mine)
    asyncio.run(nodes_routes.get_next_job("n1", _request(), None))
    assert mine.status != JobStatus.QUEUED
    assert theirs.status == JobStatus.QUEUED
