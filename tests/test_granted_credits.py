"""Tests for 1:1 admin/starter/monthly credits while earned credits keep CK_CREDIT_RATIO."""

from __future__ import annotations

import pytest

from tests.test_legacy_state_import_postgres import backend  # noqa: F401
from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401
from web.api import clip_retention, credit_guard, database, gpu_credits
from web.api import orgs as orgs_mod
from web.api.gpu_credits import add_consumed, add_contributed, get_org_credits
from web.api.migrate import run_migrations

HOUR = 3600.0


@pytest.fixture(params=["json", "postgres"])
def store(request, monkeypatch):
    if request.param == "postgres":
        request.getfixturevalue("backend")
    monkeypatch.setattr(orgs_mod, "_org_store", None)
    monkeypatch.setattr(credit_guard, "CREDIT_RATIO", 2.0)
    monkeypatch.setattr(credit_guard, "CREDIT_GRACE", HOUR)
    yield orgs_mod.get_org_store()
    orgs_mod._org_store = None


def test_default_grant_constants_keep_two_hour_promise():
    assert gpu_credits.MONTHLY_CREDITS == 7200.0
    assert gpu_credits.STARTER_CREDITS == 7200.0


class TestOneToOneGrants:
    def test_grant_is_one_to_one_and_node_earnings_are_ratio_scaled(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        add_consumed(home.org_id, HOUR)  # exhaust grace hour

        add_contributed(home.org_id, HOUR, kind="admin")
        assert credit_guard.get_budget(home.org_id).available() == 0.0

        add_contributed(home.org_id, HOUR, kind="node")
        assert credit_guard.get_budget(home.org_id).available() == 2 * HOUR

        # Granting 2 h adds exactly 7200 s once grace doesn't dominate.
        add_contributed(home.org_id, 2 * HOUR, kind="admin")
        assert credit_guard.get_budget(home.org_id).available() == 4 * HOUR

    def test_monthly_and_starter_are_one_to_one_and_shared_once(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")

        add_contributed(home.org_id, 2 * HOUR, kind="starter")
        add_contributed(home.org_id, 2 * HOUR, kind="monthly")

        assert credit_guard.get_budget(home.org_id).available() == 4 * HOUR
        assert credit_guard.get_budget(team.org_id).available() == 4 * HOUR

        add_consumed(team.org_id, 3 * HOUR)
        assert credit_guard.get_budget(home.org_id).available() == HOUR
        assert credit_guard.get_budget(team.org_id).available() == HOUR

    def test_revoke_removes_exact_allowance_floored_at_zero_without_touching_free(self, store):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")
        add_contributed(home.org_id, 2 * HOUR, kind="monthly")  # free shared 2h
        add_contributed(home.org_id, HOUR, kind="admin")  # own 1h
        add_contributed(home.org_id, 2 * HOUR, kind="node")  # own 4h (2h * 2)

        assert credit_guard.get_budget(home.org_id).available() == 7 * HOUR
        assert credit_guard.get_budget(team.org_id).available() == 2 * HOUR

        # Revoke 2 h: takes 1 h from granted (1:1) and 0.5 h from earned (1 h allowance).
        add_contributed(home.org_id, -2 * HOUR, kind="admin")
        after = get_org_credits(home.org_id)
        assert after.granted == 0.0
        assert after.earned == 1.5 * HOUR
        assert after.free == 2 * HOUR
        assert credit_guard.get_budget(home.org_id).available() == 5 * HOUR
        assert credit_guard.get_budget(team.org_id).available() == 2 * HOUR

        # Revoke far beyond own allowance: floors own at 0 and leaves free untouched.
        add_contributed(home.org_id, -10 * HOUR, kind="admin")
        floored = get_org_credits(home.org_id)
        assert floored.granted == 0.0
        assert floored.earned == 0.0
        assert floored.free == 2 * HOUR
        assert credit_guard.get_budget(home.org_id).available() == 2 * HOUR
        assert credit_guard.get_budget(team.org_id).available() == 2 * HOUR

    def test_delete_and_purge_settles_granted_credits_correctly(self, store, tmp_path):
        home = store.ensure_personal_org("u1", "a@example.test")
        team = store.create_org("Team", "u1")

        # Team has 2 h granted (1:1) + 1 h earned (2 h) = 4 h own allowance.
        add_contributed(team.org_id, 2 * HOUR, kind="admin")
        add_contributed(team.org_id, HOUR, kind="node")
        # Consumes 4.5 h -> 4 h covered by team's own allowance, 0.5 h spills onto owner's free.
        add_consumed(team.org_id, 4.5 * HOUR)

        # A missing org folder is only purged from a marked clips root.
        clip_retention.ensure_clips_root_id(str(tmp_path))
        store.delete_org(team.org_id)
        deleted = store.get_org(team.org_id, include_deleted=True)
        clip_retention.purge_deleted_orgs(str(tmp_path), now=deleted.deleted_at + 8 * 86400)

        owner_credits = get_org_credits(home.org_id)
        assert owner_credits.granted_seconds == 0.0
        assert owner_credits.consumed_seconds == 0.5 * HOUR

    def test_json_missing_granted_seconds_defaults_to_zero(self, store):
        if database.get_storage() is None:
            pytest.skip("JSON-only")
        c = gpu_credits._from_blob("legacy", {"contributed_seconds": HOUR, "consumed_seconds": 0, "free_seconds": 0})
        assert c.granted_seconds == 0.0
        assert c.earned == HOUR


def test_migration_019_preserves_available_hours(backend, postgres_dsn):  # noqa: F811
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            DELETE FROM ck.gpu_credits;
            ALTER TABLE ck.gpu_credits DROP COLUMN IF EXISTS granted_seconds;
            INSERT INTO ck.gpu_credits (org_id, contributed_seconds, consumed_seconds, free_seconds)
            VALUES
                ('both', 7200, 5000, 3600),
                ('free_only', 3600, 5000, 3600),
                ('earned_only', 3600, 1000, 0);
            UPDATE ck.alembic_version SET version_num = '018';
        """)

    # Under the pre-019 formula (free * ratio):
    # - both: earned=3600 (*2=7200), free=3600 (*2=7200), consumed=5000 -> 9400
    # - free_only: earned=0, free=3600 (*2=7200), consumed=5000 -> 2200
    # - earned_only: earned=3600 (*2=7200), free=0, consumed=1000 -> 6200
    assert run_migrations()

    for oid, expected_avail in (("both", 9400.0), ("free_only", 2200.0), ("earned_only", 6200.0)):
        c = get_org_credits(oid)
        assert c.granted_seconds == 0.0
        avail = credit_guard.Budget(org=c, others=[]).available()
        assert avail == expected_avail
