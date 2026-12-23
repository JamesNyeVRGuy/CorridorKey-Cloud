"""Real PostgreSQL coverage for the token hashing migration and the address update."""

from __future__ import annotations

import os

import psycopg2
import pytest
from alembic import command
from alembic.config import Config

from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import database, node_tokens

OLD_TOKEN = "fake-old-token-0123456789abcdefghijklmnop"
REVOKED_TOKEN = "fake-gone-token-0123456789abcdefghijklmn"


@pytest.fixture
def upgraded(postgres_dsn, monkeypatch):  # noqa: F811
    """Plaintext rows written at revision 016, then migrated to head."""
    conn = psycopg2.connect(postgres_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS ck CASCADE; DROP SCHEMA IF EXISTS auth CASCADE")
        cur.execute("CREATE SCHEMA ck")
    monkeypatch.setenv("CK_MIGRATION_URL", postgres_dsn)
    config = Config(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "alembic.ini"))
    command.upgrade(config, "016")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ck.node_tokens (token, org_id, node_id, revoked) VALUES (%s, 'o1', 'n1', FALSE), "
            "(%s, 'o1', NULL, TRUE)",
            (OLD_TOKEN, REVOKED_TOKEN),
        )
        cur.execute(
            "INSERT INTO ck.settings (key, value) VALUES ('node_tokens', jsonb_build_object(%s::text, '{}'::jsonb))",
            (OLD_TOKEN,),
        )
    command.upgrade(config, "head")
    pg = database.PostgresBackend(postgres_dsn)
    monkeypatch.setattr(database, "_backend", pg)
    yield conn
    pg._pool.closeall()
    conn.close()


def test_migrated_tokens_still_validate_and_raw_values_are_gone(upgraded):
    store = node_tokens.NodeTokenStore()
    record = store.validate(OLD_TOKEN)
    assert (record.org_id, record.node_id, record.token_preview) == ("o1", "n1", OLD_TOKEN[:8])
    assert store.validate(REVOKED_TOKEN) is None

    with upgraded.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'ck'")
        for (table,) in cur.fetchall():
            cur.execute(f"SELECT COALESCE(string_agg(t::text, ' '), '') FROM ck.{table} t")
            content = cur.fetchone()[0]
            assert OLD_TOKEN not in content and REVOKED_TOKEN not in content, table
        cur.execute("SELECT value FROM ck.settings WHERE key = 'node_tokens'")
        assert cur.fetchone() == ({},)


def test_generate_bind_and_revoke(upgraded):
    store = node_tokens.NodeTokenStore()
    record = store.generate("o1", "box", "u1")
    store.mark_used_by_node(record.token_hash, "n2")
    assert store.validate(record.token).node_id == "n2"
    assert {t.token_hash for t in store.list_for_org("o1")} >= {record.token_hash}
    assert store.revoke(record.token_hash)
    assert store.validate(record.token) is None
    assert store.delete(record.token_hash)


def test_address_change_is_reported_once(upgraded, monkeypatch):
    events = []
    monkeypatch.setattr("web.api.audit.audit_log", lambda action, **kw: events.append(kw["details"]))
    store = node_tokens.NodeTokenStore()

    assert store.validate(OLD_TOKEN, client_ip="198.51.100.1").last_ip_changed_at == 0
    changed = store.validate(OLD_TOKEN, client_ip="203.0.113.9")
    assert changed.last_ip == "203.0.113.9" and changed.last_ip_changed_at > 0
    again = store.validate(OLD_TOKEN, client_ip="203.0.113.9")
    assert again.last_ip_changed_at == changed.last_ip_changed_at
    assert store.validate(OLD_TOKEN).last_ip == "203.0.113.9"
    assert [(e["old_ip"], e["new_ip"]) for e in events] == [("198.51.100.1", "203.0.113.9")]
