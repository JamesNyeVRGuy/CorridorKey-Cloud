"""Real PostgreSQL coverage for the legacy state import's table copies."""

from __future__ import annotations

import json
import os
import time

import psycopg2
import pytest

from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import database
from web.api.legacy_state_import import STATE_FILE, import_legacy_state
from web.api.migrate import run_migrations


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


def _rows(sql: str) -> list[tuple]:
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def _run_import(tmp_path, backend, state, *, age: float = -60) -> list[str]:
    path = tmp_path / STATE_FILE
    path.write_text(json.dumps(state), encoding="utf-8")
    mtime = time.time() - age
    os.utime(path, (mtime, mtime))
    return import_legacy_state(str(tmp_path), backend)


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
        cur.execute("INSERT INTO ck.node_tokens (token, org_id, label) VALUES ('kept', 'o1', 'current')")

    state = {"node_tokens": {"kept": {"org_id": "o2", "label": "file"}, "added": {"org_id": "o1", "label": "file"}}}
    assert _run_import(tmp_path, backend, state) == ["node_tokens"]

    assert _rows("SELECT token, org_id, label FROM ck.node_tokens ORDER BY token") == [
        ("added", "o1", "file"),
        ("kept", "o1", "current"),
    ]
    assert backend.get_setting("node_tokens") == {"kept": {"label": "old blob"}}


def test_rejected_values_do_not_stop_the_import(tmp_path, backend):
    state = {
        "node_reputations": {"n1": {"completed_jobs": "many"}},
        "credit_grants": {"g": {"seconds": 1}},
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
        cur.execute("INSERT INTO ck.node_tokens (token, org_id) VALUES ('current', 'o1')")
        cur.execute("INSERT INTO ck.invite_tokens (token, data) VALUES ('current', '{}')")

    state = {
        "node_tokens": {"current": {"org_id": "o1"}, "deleted": {"org_id": "o1"}},
        "invite_tokens": {"deleted": {"used": False}},
        "node_configs": {"n1": {"paused": True}},
    }
    assert _run_import(tmp_path, backend, state, age=3600) == ["node_configs"]

    assert _rows("SELECT token FROM ck.node_tokens") == [("current",)]
    assert _rows("SELECT token FROM ck.invite_tokens") == [("current",)]
    assert not backend.has_setting("node_tokens")
