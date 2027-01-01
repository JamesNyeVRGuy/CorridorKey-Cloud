"""One account can't multiply free hours, credits or storage with extra orgs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tests.test_legacy_state_import_postgres import _rows, backend  # noqa: F401  (fixture)
from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import credit_guard, database, gpu_credits, org_isolation, storage_quota, usage_log
from web.api import orgs as orgs_mod
from web.api.auth import UserContext
from web.api.gpu_credits import add_consumed, add_contributed, get_org_credits
from web.api.migrate import run_migrations
from web.api.orgs import OrgLimitReached, OrgStore
from web.api.routes import orgs as org_routes

HOUR = 3600


@pytest.fixture(params=["json", "postgres"])
def store(request, monkeypatch):
    """An org store on both storage backends, with credit limits on."""
    if request.param == "postgres":
        request.getfixturevalue("backend")
    monkeypatch.setattr(orgs_mod, "_org_store", None)
    for module in (credit_guard, org_isolation, org_routes, storage_quota):
        monkeypatch.setattr(module, "AUTH_ENABLED", True)
    monkeypatch.setattr(credit_guard, "CREDIT_RATIO", 2.0)
    monkeypatch.setattr(credit_guard, "CREDIT_GRACE", HOUR)
    yield orgs_mod.get_org_store()
    orgs_mod._org_store = None


def _request(org_id: str = "", user_id: str = "u1", tier: str = "member"):
    return SimpleNamespace(
        headers={"X-Org-Id": org_id},
        query_params={},
        state=SimpleNamespace(user=UserContext(user_id=user_id, tier=tier)),
    )


def _create(tier: str, name: str = "Team"):
    return org_routes.create_org(org_routes.CreateOrgRequest(name=name), _request(tier=tier))


class TestTeamOrgLimit:
    @pytest.mark.parametrize(("tier", "limit"), [("member", 1), ("contributor", 2), ("org_admin", 3)])
    def test_limit_per_tier(self, store, tier, limit):
        store.ensure_personal_org("u1", "a@example.test")  # does not count
        for _ in range(limit):
            _create(tier)
        with pytest.raises(HTTPException) as exc:
            _create(tier)
        assert exc.value.status_code == 403
        listed = org_routes.list_my_orgs(_request(tier=tier))
        assert (listed["team_orgs_owned"], listed["team_orgs_limit"]) == (limit, limit)

    def test_platform_admin_has_no_limit(self, store):
        assert len({_create("platform_admin")["org_id"] for _ in range(5)}) == 5

    def test_other_peoples_orgs_do_not_count(self, store):
        other = store.create_org("Theirs", "u2")
        store.add_member(other.org_id, "u1", role="admin")
        _create("member")

    def test_deleting_frees_the_slot(self, store):
        org = _create("member")
        org_routes.delete_org(org["org_id"], _request())
        _create("member")

    def test_parallel_requests_cannot_pass_the_limit(self, backend):  # noqa: F811
        def create(_):
            try:
                return OrgStore().create_team_org("Team", "u1", 2)
            except OrgLimitReached:
                return None

        with ThreadPoolExecutor(8) as pool:
            created = [org for org in pool.map(create, range(8)) if org]
        assert len(created) == 2
        assert _rows("SELECT COUNT(*) FROM ck.orgs") == [(2,)]


class TestSharedFreeHours:
    def _allowed(self, org, seconds) -> bool:
        try:
            credit_guard.check_credit_balance(_request(org.org_id), seconds)
        except HTTPException as e:
            assert e.status_code == 402
            return False
        return True

    def test_grace_hour_is_shared(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")
        add_consumed(home.org_id, HOUR)
        assert not self._allowed(team, 60)
        with pytest.raises(ValueError, match="left"):
            credit_guard.check_credit_balance_by_org(team.org_id, 60)

    def test_monthly_hours_work_in_every_org_but_only_once(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")
        add_contributed(home.org_id, HOUR, kind="monthly")
        assert self._allowed(team, 2 * HOUR)
        assert credit_guard.get_budget(team.org_id).available() == 2 * HOUR
        add_consumed(team.org_id, 1.5 * HOUR)
        assert self._allowed(home, 0.5 * HOUR)
        assert not self._allowed(home, 0.6 * HOUR)

    def test_earned_hours_stay_with_their_org(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")
        add_consumed(home.org_id, 5 * HOUR)  # far over the free hours
        add_contributed(team.org_id, HOUR)
        assert self._allowed(team, 2 * HOUR)
        assert not self._allowed(team, 2.1 * HOUR)
        assert not self._allowed(home, 60)

    def test_admin_grant_belongs_to_the_org(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")
        add_consumed(home.org_id, HOUR)
        add_contributed(team.org_id, HOUR, kind="admin")
        assert self._allowed(team, 2 * HOUR)
        assert not self._allowed(home, 60)

    def test_deleting_an_org_does_not_reset_use(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = _create("member")
        add_contributed(team["org_id"], HOUR)
        add_consumed(team["org_id"], 3 * HOUR)  # 2 h earned budget + the free hour
        org_routes.delete_org(team["org_id"], _request())
        assert get_org_credits(home.org_id).consumed_seconds == HOUR
        again = store.get_org(_create("member")["org_id"])
        assert not self._allowed(again, 60)

    def test_single_org_keeps_its_old_limit(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        add_contributed(home.org_id, HOUR, kind="starter")
        add_contributed(home.org_id, HOUR)
        add_consumed(home.org_id, 3 * HOUR)
        assert self._allowed(home, HOUR)
        assert not self._allowed(home, HOUR + 1)

    def test_credits_route_reports_what_is_left(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        add_consumed(home.org_id, HOUR / 2)
        assert org_routes.get_credits(home.org_id, _request())["available_seconds"] == HOUR / 2


class TestSharedStorage:
    @pytest.fixture
    def usage(self, monkeypatch):
        used: dict[str, int] = {}
        monkeypatch.setattr(storage_quota, "get_org_disk_usage", lambda oid: used.get(oid, 0))
        monkeypatch.setattr(storage_quota, "DEFAULT_TEAM_QUOTA", 200 * storage_quota._GB)
        return used

    def _upload(self, org):
        request = _request(org.org_id)
        storage_quota.check_storage_quota(request, storage_quota._GB)
        storage_quota.finish_upload(request)

    def test_teams_share_one_quota(self, store, usage):
        home = store.ensure_personal_org("u1", "a@example.test")
        first, second = store.create_org("A", "u1"), store.create_org("B", "u1")
        usage[first.org_id] = 199 * storage_quota._GB
        self._upload(second)
        usage[second.org_id] = storage_quota._GB
        with pytest.raises(HTTPException) as exc:
            self._upload(second)
        assert exc.value.status_code == 413
        self._upload(home)
        info = storage_quota.get_org_storage_info(second.org_id)
        assert (info["used_gb"], info["shared_used_gb"], info["shared_with"], info["percent_used"]) == (1, 200, 1, 100)

    def test_checks_the_org_the_upload_goes_to(self, store, usage):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")
        usage[home.org_id] = 50 * storage_quota._GB
        self._upload(team)
        with pytest.raises(HTTPException):
            self._upload(home)

    def test_own_quota_is_counted_alone(self, store, usage):
        from web.api.database import get_storage

        first, second = store.create_org("A", "u1"), store.create_org("B", "u1")
        get_storage().set_setting("storage_quotas", {first.org_id: 500})
        usage[first.org_id] = 400 * storage_quota._GB
        self._upload(first)
        self._upload(second)


class TestUsageLog:
    def test_hours_by_kind(self, store):
        add_contributed("o1", HOUR, kind="monthly")
        add_contributed("o1", 2 * HOUR, kind="admin")
        add_contributed("o1", 3 * HOUR)
        add_consumed("o1", HOUR)
        add_consumed("o2", HOUR)
        usage_log.record_failed_job("o1", HOUR / 2)
        for by in ("day", "month"):
            *before, now = usage_log.usage_series(by, 3)
            assert all(b["granted"] == b["used"] == 0 for b in before) and len(before) == 2
            assert {k: now[k] for k in ("monthly", "admin", "granted", "node", "used", "failed")} == {
                "monthly": 1,
                "admin": 2,
                "granted": 3,
                "node": 3,
                "used": 2,
                "failed": 0.5,
            }
            assert (now["jobs"], now["failed_jobs"], now["active_orgs"]) == (2, 1, 2)
        assert usage_log.totals()["used"] == 2 * HOUR

    def test_month_buckets_cross_the_year(self, store):
        series = usage_log.usage_series("month", 3, datetime(2027, 1, 15, tzinfo=timezone.utc))
        assert [b["start"] for b in series] == ["2026-11-01", "2026-12-01", "2027-01-01"]

    def test_admin_can_take_back_no_more_than_there_is(self, store):
        add_contributed("o1", HOUR, kind="admin")
        add_contributed("o1", -5 * HOUR, kind="admin")
        assert get_org_credits("o1").contributed_seconds == 0
        assert usage_log.usage_series("day", 1)[0]["admin"] == 0

    def test_admin_route(self, store, monkeypatch):
        from web.api.routes import admin

        users = [SimpleNamespace(signed_up_at=datetime.now(timezone.utc).timestamp()), SimpleNamespace(signed_up_at=0)]
        monkeypatch.setattr(admin, "get_user_store", lambda: SimpleNamespace(list_users=lambda: users))
        monkeypatch.setattr(gpu_credits, "monthly_grant_orgs", lambda: (["a", "b"], 1))
        monkeypatch.setattr(gpu_credits, "MONTHLY_CREDITS", HOUR / 2)
        add_contributed("a", HOUR, kind="monthly")
        result = admin.get_usage(by="day", count=7)
        assert len(result["series"]) == 7 and result["series"][-1]["signups"] == 1
        assert result["this_month"]["granted"] == 1
        assert result["monthly_grant"] == {"accounts": 2, "hours_each": 0.5, "hours_total": 1}


def test_migration_marks_and_dates_earlier_grants(backend, postgres_dsn):  # noqa: F811
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            DROP TABLE ck.usage_daily; ALTER TABLE ck.gpu_credits DROP COLUMN free_seconds;
            INSERT INTO ck.gpu_credits (org_id, contributed_seconds) VALUES ('o1', 9000), ('o2', 100);
            INSERT INTO ck.credit_grants (org_id, grant_type, period, granted_at, seconds)
            VALUES ('o1', 'monthly', '2026-11', '2026-11-01T05:00Z', 3600),
                   ('o1', 'monthly', '2026-12', '2026-12-01T05:00Z', 3600);
            UPDATE ck.alembic_version SET version_num = '016'""")
    assert run_migrations()
    assert get_org_credits("o1").free_seconds == 7200 and get_org_credits("o2").free_seconds == 0
    assert _rows("SELECT day::text, kind, seconds FROM ck.usage_daily ORDER BY day") == [
        ("2026-11-01", "monthly", 3600),
        ("2026-12-01", "monthly", 3600),
    ]
