"""Real PostgreSQL coverage for the legacy state import's table copies."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import psycopg2
import pytest

from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import database
from web.api.legacy_state_import import (
    IMPORTED_MARKER,
    STATE_FILE,
    LegacyStateAlreadyImported,
    MigrationConflict,
    import_legacy_state,
    main,
)
from web.api.migrate import run_migrations
from web.api.node_tokens import hash_token


@pytest.fixture
def backend(postgres_dsn, monkeypatch):  # noqa: F811
    """A migrated ck schema behind a real PostgresBackend."""
    conn = psycopg2.connect(postgres_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS ck CASCADE; DROP SCHEMA IF EXISTS auth CASCADE")
        cur.execute("CREATE SCHEMA ck")  # deploy/scripts/db/init-db.sql does this in production
    conn.close()
    monkeypatch.setenv("CK_MIGRATION_URL", postgres_dsn)
    assert run_migrations()
    pg = database.PostgresBackend(postgres_dsn)
    monkeypatch.setattr(database, "_backend", pg)
    yield pg
    pg._pool.closeall()


def downgrade_to(revision: str) -> None:
    """Take the test database back to an older schema, through the real migrations."""
    from alembic import command
    from alembic.config import Config

    command.downgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision)


def _rows(sql: str) -> list[tuple]:
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def _tokens() -> list[str]:
    """Stored token hashes, in order."""
    return [row[0] for row in _rows("SELECT token_hash FROM ck.node_tokens ORDER BY token_hash")]


def _hashes(*tokens: str) -> list[str]:
    return sorted(hash_token(t) for t in tokens)


def _run_import(tmp_path, backend, state, *, age: float = -60) -> list[str]:
    path = tmp_path / STATE_FILE
    path.write_text(json.dumps(state), encoding="utf-8")
    mtime = time.time() - age
    os.utime(path, (mtime, mtime))
    return import_legacy_state(str(tmp_path), backend)


def test_imported_grants_are_marked_free_and_dated(tmp_path, backend):
    grant = {"org_id": "o1", "grant_type": "monthly", "period": "2026-11", "seconds": 3600}
    _run_import(
        tmp_path,
        backend,
        {
            "gpu_credits": {"o1": {"contributed_seconds": 9000, "consumed_seconds": 5}},
            "credit_grants": {"o1:monthly:2026-11": grant, "x": {**grant, "org_id": "o2"}},
        },
    )
    # Pre-019 exports mark free credits at 1x; importing multiplies free_seconds
    # (and its share of contributed_seconds) by CK_CREDIT_RATIO (default 2.0).
    assert _rows("SELECT org_id, contributed_seconds, free_seconds FROM ck.gpu_credits") == [("o1", 12600, 7200)]
    assert _rows("SELECT day::text, org_id FROM ck.usage_daily ORDER BY org_id") == [
        ("2026-11-01", "o1"),
        ("2026-11-01", "o2"),
    ]


def test_every_table_copy_runs(tmp_path, backend):
    state = {
        "users": {"u1": {"email": "a@example.test", "tier": "member", "banned_at": 5}},
        "users_legacy_approvals": {"u1": {"legacy_tier": "member"}},
        "orgs": {"o1": {"name": "A", "owner_id": "u1", "created_at": 1}},
        "org_members": [{"org_id": "o1", "user_id": "u1", "role": "owner"}],
        "node_tokens": {"t1": {"org_id": "o1"}},
        "verification_jobs": {"j1": {"status": "passed"}},
        "node_reputations": {"n1": {"completed_jobs": 3}},
        "webhooks": {"w1": {"org_id": "o1", "url": "https://hooks.invalid", "events": ["job_completed"]}},
        "ip_allowlists": {"o1": ["10.0.0.0/8"]},
        "org_preferences": {"o1": {"a": 1}},
        "node_configs": {"n1": {"paused": True}},
        "clip_retention_policy": {"enabled": True},
        "gpu_credits": {"o1": {"contributed_seconds": 10}},
        "credit_grants": {"g": {"org_id": "o1", "grant_type": "monthly", "period": "2026-12", "seconds": 10}},
        "invite_tokens": {"i1": {"used": False}},
        "job_history": [{"id": "h1", "job_type": "inference", "clip_name": "c", "status": "completed"}],
    }

    assert sorted(_run_import(tmp_path, backend, state)) == sorted(state)

    for table in (
        "users legacy_user_approvals orgs org_members node_tokens verification_jobs node_reputations webhooks "
        "ip_allowlist org_preferences node_configs clip_retention_policy gpu_credits credit_grants "
        "invite_tokens job_history"
    ).split():
        assert _rows(f"SELECT count(*) FROM ck.{table}") == [(1,)], table


def test_existing_setting_still_merges_missing_rows(tmp_path, backend):
    backend.set_setting("node_tokens", {"kept": {"label": "old blob"}})
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ck.node_tokens (token_hash, org_id, label) VALUES (%s, 'o1', 'current')", (hash_token("kept"),)
        )

    state = {"node_tokens": {"kept": {"org_id": "o2", "label": "file"}, "added": {"org_id": "o1", "label": "file"}}}
    assert _run_import(tmp_path, backend, state) == ["node_tokens"]

    assert _rows("SELECT token_preview, org_id, label FROM ck.node_tokens ORDER BY label") == [
        ("", "o1", "current"),
        ("added", "o1", "file"),
    ]
    assert backend.get_setting("node_tokens") == {"kept": {"label": "old blob"}}


def test_rejected_values_do_not_stop_the_import(tmp_path, backend):
    state = {
        "node_reputations": {"n1": {"completed_jobs": "many"}},
        "presets": {"name": "nul \u0000 byte"},
        "vram_limit_gb": 12,
    }

    assert _run_import(tmp_path, backend, state) == ["vram_limit_gb"]

    assert _rows("SELECT count(*) FROM ck.node_reputations") == [(0,)]
    assert backend.get_setting("vram_limit_gb") == 12


def test_stale_file_does_not_restore_a_deleted_node_token(tmp_path, backend):
    assert backend.last_settings_write() is None
    backend.set_setting("node_tokens", {"revoked": {"org_id": "o1"}})
    assert abs(backend.last_settings_write() - time.time()) < 60
    # The migration's copy of the token has since been deleted from the table.
    assert _rows("SELECT count(*) FROM ck.node_tokens") == [(0,)]

    state = {"node_tokens": {"revoked": {"org_id": "o1"}}, "node_configs": {"n1": {"paused": True}}}
    assert _run_import(tmp_path, backend, state, age=3600) == ["node_configs"]

    assert _rows("SELECT count(*) FROM ck.node_tokens") == [(0,)]
    assert _rows("SELECT node_id FROM ck.node_configs") == [("n1",)]
    assert (tmp_path / f"{STATE_FILE}.imported").exists()


def test_stale_file_does_not_restore_a_token_when_no_settings_blob_exists(tmp_path, backend):
    # A deployment that has only ever run on Postgres: rows, but no node_tokens blob.
    backend.set_setting("vram_limit_gb", 12)
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO ck.node_tokens (token_hash, org_id) VALUES (%s, 'o1')", (hash_token("current"),))
        cur.execute("INSERT INTO ck.invite_tokens (token, data) VALUES ('current', '{}')")

    state = {
        "node_tokens": {"current": {"org_id": "o1"}, "deleted": {"org_id": "o1"}},
        "invite_tokens": {"deleted": {"used": False}},
        "node_configs": {"n1": {"paused": True}},
    }
    assert _run_import(tmp_path, backend, state, age=3600) == ["node_configs"]

    assert _tokens() == _hashes("current")
    assert _rows("SELECT token FROM ck.invite_tokens") == [("current",)]
    assert not backend.has_setting("node_tokens")


def test_cli_stops_on_a_personal_org_conflict_and_keeps_the_file(tmp_path, backend, caplog):
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO ck.orgs (org_id, name, owner_id, personal) VALUES ('auto', 'auto', 'u1', TRUE)")
    state = {
        "users": {"u1": {"email": "secret@example.test"}},
        "orgs": {"mine": {"name": "Secret name", "owner_id": "u1", "personal": True}},
        "org_members": [{"org_id": "mine", "user_id": "u1", "role": "owner"}],
        "vram_limit_gb": 12,
    }
    path = tmp_path / STATE_FILE
    path.write_text(json.dumps(state), encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="web.api.legacy_state_import"):
        assert main(["--clips-dir", str(tmp_path)]) == 1

    assert [p.name for p in tmp_path.glob(f"{STATE_FILE}*")] == [STATE_FILE]
    assert _rows("SELECT org_id FROM ck.orgs") == [("auto",)]
    assert _rows("SELECT count(*) FROM ck.org_members") == [(0,)]
    assert not backend.has_setting("orgs") and not backend.has_setting("vram_limit_gb")
    assert not backend.has_setting(IMPORTED_MARKER)
    assert "users -> ck.users: 1 in file, 1 inserted, 0 already existed" in caplog.text
    assert "'orgs' conflicts with table ck.orgs, constraint orgs_one_personal_per_owner" in caplog.text
    for value in ("secret@example.test", "Secret name", "u1"):
        assert value not in caplog.text

    # Once the operator removes the clashing org, the rerun completes.
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM ck.orgs WHERE org_id = 'auto'")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="web.api.legacy_state_import"):
        assert main(["--clips-dir", str(tmp_path)]) == 0

    assert "users -> ck.users: 1 in file, 0 inserted, 1 already existed" in caplog.text
    assert "orgs -> ck.orgs: 1 in file, 1 inserted, 0 already existed" in caplog.text
    assert "org_members -> ck.org_members: 1 in file, 1 inserted, 0 already existed" in caplog.text
    assert _rows("SELECT org_id, user_id FROM ck.org_members") == [("mine", "u1")]
    assert backend.has_setting(IMPORTED_MARKER)


def test_missing_required_value_stops_the_import(tmp_path, backend):
    with pytest.raises(MigrationConflict, match="table ck.credit_grants, constraint not-null on org_id"):
        _run_import(tmp_path, backend, {"credit_grants": {"g": {"seconds": 1}}})
    assert [p.name for p in tmp_path.glob(f"{STATE_FILE}*")] == [STATE_FILE]
    assert not backend.has_setting(IMPORTED_MARKER)


def test_counts_orphaned_memberships_and_allowlist_entries(tmp_path, backend, caplog):
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO ck.ip_allowlist (org_id, cidr) VALUES ('o1', '10.0.0.0/8')")
    state = {
        "ip_allowlists": {"o1": ["10.0.0.0/8", "192.168.0.0/16"]},
        "org_members": [{"org_id": "gone", "user_id": "u1"}],
    }
    with caplog.at_level(logging.INFO, logger="web.api.legacy_state_import"):
        _run_import(tmp_path, backend, state)

    assert "ip_allowlists -> ck.ip_allowlist: 2 in file, 1 inserted, 1 already existed" in caplog.text
    assert "org_members -> ck.org_members: 1 in file, 0 inserted, 0 already existed" in caplog.text
    assert "1 not inserted because their org does not exist" in caplog.text


def test_cli_summarizes_held_keys_and_a_touched_file_merges(tmp_path, backend, caplog):
    backend.set_setting("vram_limit_gb", 24)
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO ck.node_tokens (token_hash, org_id) VALUES (%s, 'o1')", (hash_token("current"),))
    path = tmp_path / STATE_FILE
    path.write_text(json.dumps({"node_tokens": {"older": {"org_id": "o1"}}, "vram_limit_gb": 12}), encoding="utf-8")
    os.utime(path, (time.time() - 3600,) * 2)

    with caplog.at_level(logging.INFO, logger="web.api.legacy_state_import"):
        assert main(["--clips-dir", str(tmp_path)]) == 0

    summary = caplog.records[-1].getMessage()
    assert "NOT imported" in summary and "node_tokens, vram_limit_gb" in summary
    assert (
        f"{STATE_FILE}.imported back to {STATE_FILE}, `touch` it "
        "and run `python -m web.api.legacy_state_import --force`"
    ) in summary
    assert _tokens() == _hashes("current")
    assert backend.has_setting(IMPORTED_MARKER)

    # Without --force, rerunning is refused even after touching the file.
    (tmp_path / f"{STATE_FILE}.imported").rename(path)
    os.utime(path, (time.time() + 60,) * 2)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="web.api.legacy_state_import"):
        assert main(["--clips-dir", str(tmp_path)]) == 1
    assert "--force" in caplog.text
    assert _tokens() == _hashes("current")

    # Following the instructions with --force treats the file as live.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="web.api.legacy_state_import"):
        assert main(["--clips-dir", str(tmp_path), "--force"]) == 0

    assert "NOT imported" not in caplog.text
    assert _tokens() == _hashes("current", "older")
    assert backend.get_setting("vram_limit_gb") == 24


def test_marker_prevents_restoring_deleted_rows_unless_forced(tmp_path, backend):
    state = {"users": {"u1": {"email": "a@example.test", "tier": "member"}}}
    assert _run_import(tmp_path, backend, state) == ["users"]
    marker = backend.get_setting(IMPORTED_MARKER)
    assert marker is not None

    # Delete the user row (leaving ck.users empty) and drop its settings blob.
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM ck.users")
        cur.execute("DELETE FROM ck.settings WHERE key = 'users'")
    assert _rows("SELECT count(*) FROM ck.users") == [(0,)]

    # A stale copy with a fresh mtime is still refused while the marker exists.
    with pytest.raises(LegacyStateAlreadyImported):
        _run_import(tmp_path, backend, state, age=-60)
    assert _rows("SELECT count(*) FROM ck.users") == [(0,)]

    # Forced recovery runs and leaves the original marker intact.
    assert import_legacy_state(str(tmp_path), backend, force=True) == ["users"]
    assert _rows("SELECT user_id FROM ck.users") == [("u1",)]
    assert backend.get_setting(IMPORTED_MARKER) == marker


_GRANT = {"org_id": "o1", "grant_type": "monthly", "period": "2026-11", "seconds": 3600}
_GRANTS = {"o1:monthly:2026-11": _GRANT}


def _file_credits(contributed: float = 7200, **extra) -> dict:
    return {"o1": {"contributed_seconds": contributed, "consumed_seconds": 0, **extra}}


def _db_credits(contributed: float, free: float) -> None:
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ck.gpu_credits (org_id, contributed_seconds, free_seconds) VALUES ('o1', %s, %s)",
            (contributed, free),
        )


def _balances() -> list[tuple]:
    return _rows("SELECT contributed_seconds, consumed_seconds, free_seconds FROM ck.gpu_credits")


def test_recorded_free_seconds_are_not_counted_twice(tmp_path, backend):
    _run_import(tmp_path, backend, {"gpu_credits": _file_credits(free_seconds=3600), "credit_grants": _GRANTS})
    assert _balances() == [(7200, 0, 3600)]


def test_recorded_free_seconds_survive_without_grants(tmp_path, backend):
    _run_import(tmp_path, backend, {"gpu_credits": _file_credits(free_seconds=3600)})
    assert _balances() == [(7200, 0, 3600)]


def test_new_grant_leaves_an_existing_balance_alone(tmp_path, backend):
    _db_credits(7200, 3600)
    _run_import(tmp_path, backend, {"gpu_credits": _file_credits(free_seconds=3600), "credit_grants": _GRANTS})
    assert _balances() == [(7200, 0, 3600)]
    assert _rows("SELECT org_id, seconds FROM ck.credit_grants") == [("o1", 3600)]


def test_known_grant_leaves_an_existing_balance_alone(tmp_path, backend):
    _db_credits(7200, 3600)
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ck.credit_grants (org_id, grant_type, period, seconds)"
            " VALUES ('o1', 'monthly', '2026-11', 3600)"
        )
    _run_import(tmp_path, backend, {"gpu_credits": _file_credits(free_seconds=3600), "credit_grants": _GRANTS})
    assert _balances() == [(7200, 0, 3600)]


@pytest.mark.parametrize("recorded", [{"free_seconds": 3600}, {}], ids=["current", "legacy"])
def test_earned_hours_in_the_database_stay_earned(tmp_path, backend, recorded):
    _db_credits(3600, 0)
    _run_import(tmp_path, backend, {"gpu_credits": _file_credits(**recorded), "credit_grants": _GRANTS})
    assert _balances() == [(3600, 0, 0)]


@pytest.mark.parametrize("free, expected", [(9000, 7200), (-5, 0)])
def test_imported_free_seconds_are_clamped(tmp_path, backend, free, expected):
    _run_import(tmp_path, backend, {"gpu_credits": _file_credits(free_seconds=free)})
    assert _balances() == [(7200, 0, expected)]


def test_rerun_after_a_rejected_grant_still_marks_free_hours(tmp_path, backend):
    credits = _file_credits(9000)
    with pytest.raises(MigrationConflict):
        _run_import(tmp_path, backend, {"gpu_credits": credits, "credit_grants": {"g": {"seconds": 1}}})
    _run_import(tmp_path, backend, {"gpu_credits": credits, "credit_grants": _GRANTS})
    assert _balances() == [(12600, 0, 7200)]


def test_unreadable_grants_do_not_drop_the_balances(tmp_path, backend):
    state = {"gpu_credits": _file_credits(), "credit_grants": {"g": {**_GRANT, "seconds": "many"}}}
    assert _run_import(tmp_path, backend, state) == ["gpu_credits"]
    assert _balances() == [(7200, 0, 0)]
