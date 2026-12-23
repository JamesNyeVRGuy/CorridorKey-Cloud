"""Real PostgreSQL coverage for the token hashing migration and the address update."""

from __future__ import annotations

import os
import threading
import time

import psycopg2
import pytest
from alembic import command
from alembic.config import Config

from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import database, node_tokens

OLD_TOKEN = "fake-old-token-0123456789abcdefghijklmnop"
REVOKED_TOKEN = "fake-gone-token-0123456789abcdefghijklmn"
DELETED_ORG_TOKEN = "fake-trash-token-0123456789abcdefghijklm"


@pytest.fixture
def upgraded(postgres_dsn, monkeypatch):  # noqa: F811
    """Plaintext rows written at revision 020, then migrated to head."""
    conn = psycopg2.connect(postgres_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS ck CASCADE; DROP SCHEMA IF EXISTS auth CASCADE")
        cur.execute("CREATE SCHEMA ck")
    monkeypatch.setenv("CK_MIGRATION_URL", postgres_dsn)
    config = Config(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "alembic.ini"))
    command.upgrade(config, "020")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ck.orgs (org_id, name, owner_id, deleted_at) VALUES ('o1', 'Live', 'u1', NULL), "
            "('gone', 'Deleted', 'u1', 1234.5)"
        )
        cur.execute("INSERT INTO ck.node_tokens (token, org_id) VALUES (%s, 'gone')", (DELETED_ORG_TOKEN,))
        cur.execute(
            "INSERT INTO ck.node_tokens (token, org_id, node_id, revoked) VALUES (%s, 'o1', 'n1', FALSE), "
            "(%s, 'o1', NULL, TRUE)",
            (OLD_TOKEN, REVOKED_TOKEN),
        )
        cur.execute(
            "INSERT INTO ck.settings (key, value) VALUES ('node_tokens', jsonb_build_object(%s::text, '{}'::jsonb))",
            (OLD_TOKEN,),
        )
        cur.execute("SELECT pg_relation_filenode('ck.node_tokens')")
        filenode_before = cur.fetchone()[0]
    command.upgrade(config, "head")
    pg = database.PostgresBackend(postgres_dsn)
    monkeypatch.setattr(database, "_backend", pg)
    with conn.cursor() as cur:
        cur.execute("SELECT pg_relation_filenode('ck.node_tokens')")
        assert cur.fetchone()[0] != filenode_before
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
            for raw in (OLD_TOKEN, REVOKED_TOKEN, DELETED_ORG_TOKEN):
                assert raw not in content, table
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


def test_deleted_org_token_is_migrated_but_refused_until_restore(upgraded):
    store = node_tokens.NodeTokenStore()
    assert store.validate(DELETED_ORG_TOKEN) is None
    assert store.list_for_org("gone") == []
    with upgraded.cursor() as cur:
        cur.execute("UPDATE ck.orgs SET deleted_at = NULL WHERE org_id = 'gone'")
    assert store.validate(DELETED_ORG_TOKEN).org_id == "gone"


def test_downgrade_is_refused_with_tokens_and_works_without(upgraded):
    config = Config(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "alembic.ini"))
    with pytest.raises(Exception, match="Cannot downgrade"):
        command.downgrade(config, "020")
    with upgraded.cursor() as cur:
        cur.execute("DELETE FROM ck.node_tokens")
    command.downgrade(config, "020")
    with upgraded.cursor() as cur:
        cur.execute("INSERT INTO ck.node_tokens (token, org_id) VALUES (%s, 'o1')", (OLD_TOKEN,))
    command.upgrade(config, "head")
    assert node_tokens.NodeTokenStore().validate(OLD_TOKEN).org_id == "o1"


def test_restoring_an_org_revokes_tokens_whose_node_was_taken(upgraded):
    from web.api.orgs import OrgStore

    store = node_tokens.NodeTokenStore()
    with upgraded.cursor() as cur:
        cur.execute("UPDATE ck.node_tokens SET node_id = 'n1' WHERE org_id = 'gone'")
        cur.execute("UPDATE ck.orgs SET deleted_at = %s WHERE org_id = 'gone'", (time.time(),))
    OrgStore().restore_org("gone", None)
    assert store.validate(DELETED_ORG_TOKEN) is None
    assert store.validate(OLD_TOKEN) is not None


def test_concurrent_new_addresses_give_one_alert_an_hour(upgraded, monkeypatch):
    events = []
    monkeypatch.setattr("web.api.audit.audit_log", lambda action, **kw: events.append(action))
    store = node_tokens.NodeTokenStore()
    store.validate(OLD_TOKEN, client_ip="198.51.100.1")

    def together(addresses):
        ready = threading.Barrier(len(addresses))

        def run(address):
            ready.wait()
            assert store.validate(OLD_TOKEN, client_ip=address)

        threads = [threading.Thread(target=run, args=(a,)) for a in addresses]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    together(["203.0.113.9"] * 6)
    together(["198.51.100.1", "203.0.113.9"] * 3)
    assert events == ["node_token.ip_changed"]

    with upgraded.cursor() as cur:
        cur.execute("UPDATE ck.node_tokens SET ip_reported_at = ip_reported_at - 3601")
    changed = store.validate(OLD_TOKEN, client_ip="192.0.2.7")
    assert changed.last_ip == "192.0.2.7" and len(events) == 2


def test_rotation_reuse_audit_max_age_and_chain_revoke(upgraded, monkeypatch):
    events = []
    monkeypatch.setattr("web.api.audit.audit_log", lambda action, **kw: events.append(action))
    store = node_tokens.NodeTokenStore()

    lost = store.rotate(node_tokens.hash_token(OLD_TOKEN))
    new = store.rotate(node_tokens.hash_token(OLD_TOKEN))  # the first reply never arrived
    assert store.validate(lost.token) is None
    assert store.validate(OLD_TOKEN).expires_at is not None
    assert store.validate(new.token).node_id == "n1"
    assert store.rotate(node_tokens.hash_token(OLD_TOKEN)) is None  # successor is in use

    monkeypatch.setenv("CK_NODE_TOKEN_MAX_AGE_DAYS", "1")
    stale = store.generate("o1", "stale", "u1")
    with upgraded.cursor() as cur:
        cur.execute("UPDATE ck.node_tokens SET created_at = 0 WHERE revoked = FALSE")
    assert store.validate(stale.token) is None
    assert store.validate(new.token) is not None
    monkeypatch.delenv("CK_NODE_TOKEN_MAX_AGE_DAYS")

    with upgraded.cursor() as cur:
        cur.execute("UPDATE ck.node_tokens SET expires_at = 1 WHERE expires_at IS NOT NULL")
    assert store.validate(OLD_TOKEN) is None
    assert store.validate(OLD_TOKEN) is None
    assert events == ["node_token.used_after_rotation"]

    store.revoke_predecessors("n1")  # nothing left in grace
    assert store.revoke(new.token_hash)
    assert store.validate(new.token) is None
    assert store.validate(stale.token) is not None
    with upgraded.cursor() as cur:
        cur.execute("SELECT count(*) FROM ck.node_tokens WHERE revoked = FALSE AND node_id = 'n1'")
        assert cur.fetchone() == (0,)


def test_rotation_migration_down_and_up_with_a_deleted_org(upgraded):
    config = Config(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "alembic.ini"))
    store = node_tokens.NodeTokenStore()
    new = store.rotate(node_tokens.hash_token(OLD_TOKEN))

    command.downgrade(config, "021")
    command.upgrade(config, "head")

    # The replaced token must not come back without its expiry.
    assert store.validate(OLD_TOKEN) is None
    assert store.validate(new.token).node_id == "n1"
    assert store.validate(DELETED_ORG_TOKEN) is None
