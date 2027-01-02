"""Tests for GPU credit tracking (CRKY-6, CRKY-185)."""

from types import SimpleNamespace

import pytest

from web.api.gpu_credits import (
    OrgCredits,
    add_consumed,
    add_contributed,
    get_org_credits,
    grant_monthly_credits,
    run_monthly_grant_cycle,
)


@pytest.fixture
def credits_store(migrated_postgres):
    """Initialize Postgres storage for credit tests."""

    yield


class TestOrgCredits:
    def test_balance_surplus(self):
        c = OrgCredits(org_id="o1", contributed_seconds=100, consumed_seconds=60)
        assert c.balance == 40

    def test_balance_deficit(self):
        c = OrgCredits(org_id="o1", contributed_seconds=50, consumed_seconds=80)
        assert c.balance == -30

    def test_ratio_normal(self):
        c = OrgCredits(org_id="o1", contributed_seconds=100, consumed_seconds=50)
        assert c.ratio == 0.5

    def test_ratio_zero_contributed(self):
        c = OrgCredits(org_id="o1", contributed_seconds=0, consumed_seconds=50)
        assert c.ratio == float("inf")

    def test_ratio_zero_both(self):
        c = OrgCredits(org_id="o1", contributed_seconds=0, consumed_seconds=0)
        assert c.ratio == 0.0

    def test_to_dict(self):
        c = OrgCredits(org_id="o1", contributed_seconds=3600, consumed_seconds=1800)
        d = c.to_dict()
        assert d["contributed_hours"] == 1.0
        assert d["consumed_hours"] == 0.5
        assert d["balance_seconds"] == 1800.0


class TestCreditTracking:
    def test_add_contributed(self, credits_store):
        add_contributed("org-1", 100)
        credits = get_org_credits("org-1")
        assert credits.contributed_seconds == 100

    def test_add_consumed(self, credits_store):
        add_consumed("org-1", 50)
        credits = get_org_credits("org-1")
        assert credits.consumed_seconds == 50

    def test_accumulates(self, credits_store):
        add_contributed("org-1", 100)
        add_contributed("org-1", 200)
        credits = get_org_credits("org-1")
        assert credits.contributed_seconds == 300

    def test_separate_orgs(self, credits_store):
        add_contributed("org-1", 100)
        add_contributed("org-2", 200)
        assert get_org_credits("org-1").contributed_seconds == 100
        assert get_org_credits("org-2").contributed_seconds == 200

    def test_empty_org(self, credits_store):
        credits = get_org_credits("nonexistent")
        assert credits.contributed_seconds == 0
        assert credits.consumed_seconds == 0

    def test_ignores_zero(self, credits_store):
        add_contributed("org-1", 0)
        add_consumed("org-1", 0)
        credits = get_org_credits("org-1")
        assert credits.contributed_seconds == 0

    def test_ignores_negative(self, credits_store):
        add_contributed("org-1", -50)
        credits = get_org_credits("org-1")
        assert credits.contributed_seconds == 0

    def test_ignores_empty_org_id(self, credits_store):
        add_contributed("", 100)
        add_consumed("", 100)
        # Should not create an entry for empty org_id
        credits = get_org_credits("")
        assert credits.contributed_seconds == 0


class TestMonthlyGrant:
    """CRKY-185 — recurring monthly credit grants."""

    def test_first_grant_wins(self, credits_store):
        assert grant_monthly_credits("org-a", "2026-04", 3600) is True
        assert get_org_credits("org-a").contributed_seconds == 3600

    def test_second_grant_same_period_is_noop(self, credits_store):
        assert grant_monthly_credits("org-a", "2026-04", 3600) is True
        # Second call for the same period must NOT bump the balance.
        assert grant_monthly_credits("org-a", "2026-04", 3600) is False
        assert get_org_credits("org-a").contributed_seconds == 3600

    def test_different_periods_both_apply(self, credits_store):
        assert grant_monthly_credits("org-a", "2026-04", 3600) is True
        assert grant_monthly_credits("org-a", "2026-05", 3600) is True
        assert get_org_credits("org-a").contributed_seconds == 7200

    def test_zero_amount_is_noop(self, credits_store):
        assert grant_monthly_credits("org-a", "2026-04", 0) is False
        assert get_org_credits("org-a").contributed_seconds == 0

    def test_empty_org_id_is_noop(self, credits_store):
        assert grant_monthly_credits("", "2026-04", 3600) is False

    def test_cycle_disabled_when_amount_zero(self, credits_store):
        result = run_monthly_grant_cycle(seconds=0, period="2026-04")
        assert result["disabled"] is True
        assert result["granted"] == 0

    def test_cycle_grants_once_per_confirmed_account(self, credits_store, monkeypatch):
        """Only the personal orgs of confirmed, unbanned owners get monthly credits."""
        from web.api.gpu_credits import run_monthly_grant_cycle

        class FakeOrg:
            def __init__(self, org_id, owner_id, personal):
                self.org_id = org_id
                self.owner_id = owner_id
                self.personal = personal

        class FakeUser:
            def __init__(self, tier, banned=False):
                self.tier = tier
                self.banned = banned

        orgs = [
            FakeOrg("org-approved", "user-1", personal=True),
            FakeOrg("org-pending", "user-2", personal=True),
            FakeOrg("org-banned", "user-3", personal=True),
            FakeOrg("org-gone", "user-4", personal=True),
            FakeOrg("org-team", "user-1", personal=False),
        ]
        users = {
            "user-1": FakeUser("member"),
            "user-2": FakeUser("pending"),
            "user-3": FakeUser("member", banned=True),
        }

        class FakeOrgStore:
            def list_orgs(self):
                return orgs

        class FakeUserStore:
            def get_user(self, uid):
                return users.get(uid)

        monkeypatch.setattr("web.api.gpu_credits.get_org_store", lambda: FakeOrgStore(), raising=False)
        monkeypatch.setattr("web.api.orgs.get_org_store", lambda: FakeOrgStore())
        monkeypatch.setattr("web.api.users.get_user_store", lambda: FakeUserStore())

        result = run_monthly_grant_cycle(seconds=3600, period="2026-04")
        assert result["granted"] == 1
        assert result["skipped"] == 3
        assert get_org_credits("org-approved").free_seconds == 3600
        for org_id in ("org-pending", "org-banned", "org-gone", "org-team"):
            assert get_org_credits(org_id).contributed_seconds == 0

    def test_cycle_is_idempotent_across_reruns(self, credits_store, monkeypatch):
        from web.api.gpu_credits import run_monthly_grant_cycle

        class FakeOrg:
            def __init__(self, org_id):
                self.org_id = org_id
                self.owner_id = org_id
                self.personal = True

        class FakeOrgStore:
            def list_orgs(self):
                return [FakeOrg("org-x"), FakeOrg("org-y")]

        class FakeUserStore:
            def get_user(self, uid):
                return SimpleNamespace(tier="member", banned=False)

        monkeypatch.setattr("web.api.orgs.get_org_store", lambda: FakeOrgStore())
        monkeypatch.setattr("web.api.users.get_user_store", lambda: FakeUserStore())

        first = run_monthly_grant_cycle(seconds=1800, period="2026-04")
        assert first["granted"] == 2
        second = run_monthly_grant_cycle(seconds=1800, period="2026-04")
        assert second["granted"] == 0
        assert second["skipped"] == 2
        # Balances didn't double.
        assert get_org_credits("org-x").contributed_seconds == 1800
        assert get_org_credits("org-y").contributed_seconds == 1800


class TestWithoutPostgres:
    """Credit operations fail closed without Postgres, without breaking no-login or finished jobs."""

    def test_credit_functions_raise_without_postgres(self, monkeypatch):
        from web.api import gpu_credits

        monkeypatch.setattr(gpu_credits, "monthly_grant_orgs", lambda: (["org-1"], 0))
        for call in (
            lambda: gpu_credits.get_credits_for(["org-1"]),
            lambda: gpu_credits.get_org_credits("org-1"),
            lambda: gpu_credits.add_contributed("org-1", 60),
            lambda: gpu_credits.add_consumed("org-1", 60),
            lambda: gpu_credits.get_all_credits(),
            lambda: gpu_credits.settle_deleted_org("team", "home", 2.0),
            lambda: gpu_credits.grant_monthly_credits("org-1", "2027-01", 3600),
            lambda: gpu_credits.run_monthly_grant_cycle(seconds=3600, period="2027-01"),
        ):
            with pytest.raises(RuntimeError, match="needs Postgres for GPU credits"):
                call()

    def test_try_purge_org_raises_without_postgres_before_cleanup(self):
        from web.api.orgs import OrgStore

        cleaned = []
        with pytest.raises(RuntimeError, match="needs Postgres for GPU credits"):
            OrgStore().try_purge_org("team", 0.0, before_delete=lambda org: cleaned.append(org))
        assert cleaned == []

    def test_no_login_mode_starts_and_runs_job_without_postgres(self, monkeypatch):
        from unittest.mock import MagicMock

        from backend.job_queue import GPUJob, JobStatus, JobType
        from web.api import credit_guard, worker
        from web.api.routes import jobs as jobs_routes
        from web.api.state import InMemoryJobState

        monkeypatch.setattr(credit_guard, "AUTH_ENABLED", False)
        req = MagicMock()
        req.state.user = None
        job = GPUJob(JobType.INFERENCE, "clip", billable_frames=10)
        stamped = jobs_routes._stamp_job(job, req, estimated_seconds=99999, frame_count=10)
        assert stamped.org_id is None

        queue = InMemoryJobState()
        queue.submit(job)
        claimed = queue.claim_job("local")
        monkeypatch.setattr(worker, "_execute_gpu_job", lambda *a, **k: 10)
        monkeypatch.setattr(worker, "_chain_next_pipeline_step", lambda *a, **k: None)
        worker._run_job_inner(MagicMock(), claimed, queue, "/tmp")
        assert claimed.status == JobStatus.COMPLETED

    def test_finish_verification_completes_when_credit_fails(self, monkeypatch, caplog):
        import logging

        from fastapi import BackgroundTasks

        from backend.job_queue import GPUJob, JobStatus, JobType
        from web.api.nodes import NodeInfo
        from web.api.routes import nodes as nodes_routes
        from web.api.state import InMemoryJobState

        queue = InMemoryJobState()
        job = GPUJob(JobType.INFERENCE, "shot", id="verif1", org_id="job-org", billable_frames=10)
        queue.submit(job)
        claimed = queue.claim_job("n1")
        node = NodeInfo(node_id="n1", name="n1", host="h", org_id="node-org", visibility="shared")

        events: list[str] = []
        monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
        monkeypatch.setattr(
            nodes_routes,
            "get_node_state",
            lambda: SimpleNamespace(set_idle=lambda nid: events.append(f"idle:{nid}")),
        )
        monkeypatch.setattr(
            nodes_routes,
            "_get_claim_info",
            lambda _j: SimpleNamespace(own_gpu=False, node_org="node-org", frames=None),
        )
        monkeypatch.setattr(nodes_routes, "_count_uploaded_frames", lambda *a, **k: 10)
        monkeypatch.setattr(nodes_routes, "_enabled_output_passes", lambda _j: [])
        monkeypatch.setattr(nodes_routes, "clear_uploaded_frames", lambda _j: events.append("cleared"))
        monkeypatch.setattr(nodes_routes.verification, "public_job_type", lambda _j: "inference")
        monkeypatch.setattr(nodes_routes.verification, "finish", lambda *a: events.append("finish"))
        monkeypatch.setattr(
            "web.api.node_reputation.record_job_completed",
            lambda *a, **k: events.append("reputation"),
        )
        monkeypatch.setattr(
            "web.api.gpu_credits.settle",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("CorridorKey needs Postgres for GPU credits")),
        )

        bg = BackgroundTasks()
        req = nodes_routes.JobResultRequest(job_id=claimed.id, status="completed")
        with caplog.at_level(logging.ERROR, logger="web.api.credit_guard"):
            result = nodes_routes._finish_verification("n1", node, claimed, req, 1.0, bg)

        assert result == {"status": "ok"}
        assert claimed.status == JobStatus.COMPLETED
        assert len(queue.pending_settlements()) == 1
        assert events == ["reputation", "cleared", "idle:n1"]
        assert any(task.func is nodes_routes.verification.finish for task in bg.tasks)
        text = "\n".join(r.message for r in caplog.records)
        assert "verif1" in text and "15.0" in text
