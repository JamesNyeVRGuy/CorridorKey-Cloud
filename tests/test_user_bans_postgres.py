"""Real PostgreSQL coverage for the one-shot auth v2 migration."""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import psycopg2
import pytest

from web.api import database
from web.api.users import UserStore


@pytest.fixture(scope="module")
def postgres_dsn():
    configured = os.environ.get("CK_TEST_PG_DSN")
    if configured:
        yield configured
        return
    if not shutil.which("docker"):
        pytest.skip("set CK_TEST_PG_DSN or install Docker for the PostgreSQL migration test")

    container_id = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "-e",
            "POSTGRES_PASSWORD=ck-test-password",
            "-p",
            "127.0.0.1::5432",
            "postgres:17",
        ],
        text=True,
    ).strip()
    try:
        mapping = subprocess.check_output(["docker", "port", container_id, "5432/tcp"], text=True).strip()
        port = mapping.rsplit(":", 1)[1]
        dsn = f"postgresql://postgres:ck-test-password@127.0.0.1:{port}/postgres"
        deadline = time.monotonic() + 45
        while True:
            try:
                conn = psycopg2.connect(dsn)
                conn.close()
                break
            except psycopg2.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        yield dsn
    finally:
        subprocess.run(["docker", "rm", "-f", container_id], check=False, capture_output=True)


def test_ensure_migrated_commits_and_releases_user_locks(postgres_dsn, monkeypatch):
    app_conn = psycopg2.connect(postgres_dsn, application_name="ck-auth-regression")
    app_conn.autocommit = True
    with app_conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS ck CASCADE; DROP SCHEMA IF EXISTS auth CASCADE")
        cur.execute("CREATE SCHEMA ck; CREATE SCHEMA auth")
        cur.execute(
            """CREATE TABLE auth.users (
                id uuid PRIMARY KEY, email text, raw_app_meta_data jsonb,
                raw_user_meta_data jsonb, created_at timestamptz DEFAULT now()
            )"""
        )
        cur.execute("CREATE TABLE ck.settings (key text PRIMARY KEY, value jsonb)")
        cur.execute(
            """CREATE TABLE ck.users (
                user_id text PRIMARY KEY, email text NOT NULL, tier text NOT NULL DEFAULT 'pending',
                name text NOT NULL DEFAULT '', company text NOT NULL DEFAULT '', role text NOT NULL DEFAULT '',
                use_case text NOT NULL DEFAULT '', signed_up_at double precision NOT NULL DEFAULT 0,
                approved_at double precision NOT NULL DEFAULT 0, approved_by text NOT NULL DEFAULT '',
                banned_at double precision, banned_by text, ban_reason text
            )"""
        )
        cur.execute(
            """CREATE TABLE ck.legacy_user_approvals (
                user_id text PRIMARY KEY, email text, legacy_tier text, signed_up_at double precision,
                approved_at double precision, approved_by text, migrated_at double precision
            )"""
        )
        user_id = str(uuid.uuid4())
        cur.execute(
            "INSERT INTO auth.users(id, email, raw_app_meta_data) VALUES (%s, %s, %s::jsonb)",
            (user_id, "existing@example.test", '{"tier":"member"}'),
        )
        cur.execute(
            """INSERT INTO ck.users(user_id, email, tier, approved_at, approved_by)
               VALUES (%s, %s, 'member', 1, 'admin')""",
            (user_id, "existing@example.test"),
        )

    @contextmanager
    def get_test_pg_conn():
        yield app_conn

    monkeypatch.setattr(database, "get_pg_conn", get_test_pg_conn)
    store = UserStore()
    store._use_pg = True
    try:
        store._ensure_migrated()
        assert store._migrated
        assert app_conn.autocommit is True
        app_conn.autocommit = False
        with app_conn.cursor() as cur:
            cur.execute("SHOW transaction_isolation")
            assert cur.fetchone() == ("read committed",)
        app_conn.rollback()
        app_conn.autocommit = True

        with psycopg2.connect(postgres_dsn) as observer:
            with observer.cursor() as cur:
                cur.execute("SELECT 1 FROM ck.settings WHERE key = 'auth_v2_migrated'")
                assert cur.fetchone() == (1,)
                cur.execute("SET lock_timeout = '2s'")
                cur.execute("UPDATE ck.users SET banned_at = 1 WHERE user_id = %s", (user_id,))
                cur.execute(
                    """SELECT count(*) FROM pg_stat_activity
                       WHERE application_name = 'ck-auth-regression' AND state = 'idle in transaction'"""
                )
                assert cur.fetchone() == (0,)
    finally:
        app_conn.close()


def test_concurrent_ensure_migrated_serializes_before_repeatable_read(postgres_dsn):
    import threading

    setup = psycopg2.connect(postgres_dsn)
    setup.autocommit = True
    with setup.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS ck CASCADE; DROP SCHEMA IF EXISTS auth CASCADE")
        cur.execute("CREATE SCHEMA ck; CREATE SCHEMA auth")
        cur.execute(
            "CREATE TABLE auth.users (id uuid PRIMARY KEY, email text, raw_app_meta_data jsonb, "
            "raw_user_meta_data jsonb, created_at timestamptz DEFAULT now())"
        )
        cur.execute("CREATE TABLE ck.settings (key text PRIMARY KEY, value jsonb)")
        cur.execute(
            """CREATE TABLE ck.users (
                user_id text PRIMARY KEY, email text NOT NULL, tier text NOT NULL DEFAULT 'pending',
                name text NOT NULL DEFAULT '', company text NOT NULL DEFAULT '', role text NOT NULL DEFAULT '',
                use_case text NOT NULL DEFAULT '', signed_up_at double precision NOT NULL DEFAULT 0,
                approved_at double precision NOT NULL DEFAULT 0, approved_by text NOT NULL DEFAULT '',
                banned_at double precision, banned_by text, ban_reason text
            )"""
        )
        cur.execute(
            """CREATE TABLE ck.legacy_user_approvals (
                user_id text PRIMARY KEY, email text, legacy_tier text, signed_up_at double precision,
                approved_at double precision, approved_by text, migrated_at double precision
            )"""
        )
        cur.execute(
            "INSERT INTO auth.users(id, email, raw_app_meta_data) VALUES (%s, %s, %s::jsonb)",
            (str(uuid.uuid4()), "concurrent@example.test", '{"tier":"member"}'),
        )
    setup.close()

    barrier = threading.Barrier(2)
    errors = []
    local = threading.local()

    @contextmanager
    def get_thread_conn():
        yield local.conn

    original_get_pg_conn = database.get_pg_conn
    database.get_pg_conn = get_thread_conn

    def run_migration():
        conn = psycopg2.connect(postgres_dsn)
        conn.autocommit = True
        local.conn = conn
        store = UserStore()
        store._use_pg = True
        try:
            barrier.wait(timeout=10)
            store._ensure_migrated()
            if not store._migrated:
                errors.append("migration did not complete")
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            conn.close()

    threads = [threading.Thread(target=run_migration) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
    finally:
        database.get_pg_conn = original_get_pg_conn

    with psycopg2.connect(postgres_dsn) as observer:
        with observer.cursor() as cur:
            cur.execute("SELECT count(*) FROM ck.users")
            assert cur.fetchone() == (1,)
            cur.execute("SELECT count(*) FROM ck.settings WHERE key = 'auth_v2_migrated'")
            assert cur.fetchone() == (1,)


def _fresh_schema(conn, *, gotrue_ban_column: bool) -> str:
    banned_until = ", banned_until timestamptz" if gotrue_ban_column else ""
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS ck CASCADE; DROP SCHEMA IF EXISTS auth CASCADE")
        cur.execute("CREATE SCHEMA ck; CREATE SCHEMA auth")
        cur.execute(f"CREATE TABLE auth.users (id uuid PRIMARY KEY, email text, raw_app_meta_data jsonb{banned_until})")
        cur.execute(
            """CREATE TABLE ck.users (
                user_id text PRIMARY KEY, email text NOT NULL, tier text NOT NULL DEFAULT 'pending',
                name text NOT NULL DEFAULT '', company text NOT NULL DEFAULT '', role text NOT NULL DEFAULT '',
                use_case text NOT NULL DEFAULT '', signed_up_at double precision NOT NULL DEFAULT 0,
                approved_at double precision NOT NULL DEFAULT 0, approved_by text NOT NULL DEFAULT '',
                banned_at double precision, banned_by text, ban_reason text
            )"""
        )
        user_id = str(uuid.uuid4())
        cur.execute("INSERT INTO auth.users(id, email) VALUES (%s, 'ban@example.test')", (user_id,))
        cur.execute("INSERT INTO ck.users(user_id, email, tier) VALUES (%s, 'ban@example.test', 'member')", (user_id,))
        _token_cutoff_migration(cur, "upgrade")
    return user_id


def _token_cutoff_migration(cur, direction: str) -> None:
    migration = importlib.import_module("web.api.migrations.versions.020_user_token_cutoff")
    with patch.object(migration, "op", SimpleNamespace(execute=cur.execute)):
        getattr(migration, direction)()


def _pg_store(conn, monkeypatch) -> UserStore:
    @contextmanager
    def get_test_pg_conn():
        yield conn

    monkeypatch.setattr(database, "get_pg_conn", get_test_pg_conn)
    store = UserStore()
    store._use_pg = True
    store._migrated = True
    return store


def test_ban_and_unban_mirror_gotrue_banned_until(postgres_dsn, monkeypatch):
    conn = psycopg2.connect(postgres_dsn)
    conn.autocommit = True
    try:
        user_id = _fresh_schema(conn, gotrue_ban_column=True)
        store = _pg_store(conn, monkeypatch)

        banned = store.ban_user(user_id, "admin-1", "spam")
        assert banned is not None and banned.banned and banned.ban_reason == "spam"
        with conn.cursor() as cur:
            cur.execute("SELECT banned_until > now() + interval '99 years' FROM auth.users WHERE id = %s", (user_id,))
            assert cur.fetchone() == (True,)

        unbanned = store.unban_user(user_id)
        assert unbanned is not None and not unbanned.banned
        with conn.cursor() as cur:
            cur.execute("SELECT banned_until FROM auth.users WHERE id = %s", (user_id,))
            assert cur.fetchone() == (None,)

        assert store.ban_user(str(uuid.uuid4()), "admin-1") is None
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM auth.users WHERE banned_until IS NOT NULL")
            assert cur.fetchone() == (0,)
    finally:
        conn.close()


def test_ban_without_gotrue_column_still_bans_locally(postgres_dsn, monkeypatch):
    conn = psycopg2.connect(postgres_dsn)
    conn.autocommit = True
    try:
        user_id = _fresh_schema(conn, gotrue_ban_column=False)
        store = _pg_store(conn, monkeypatch)
        banned = store.ban_user(user_id, "admin-1", "spam")
        assert banned is not None and banned.banned
    finally:
        conn.close()


def test_mirror_gotrue_ban_used_by_legacy_migration(postgres_dsn):
    from web.api.users import _mirror_gotrue_ban

    conn = psycopg2.connect(postgres_dsn)
    conn.autocommit = True
    try:
        user_id = _fresh_schema(conn, gotrue_ban_column=True)
        with conn.cursor() as cur:
            assert _mirror_gotrue_ban(cur, [user_id], True) == 1
            cur.execute("SELECT banned_until IS NOT NULL FROM auth.users WHERE id = %s", (user_id,))
            assert cur.fetchone() == (True,)
        user_id = _fresh_schema(conn, gotrue_ban_column=False)
        with conn.cursor() as cur:
            assert _mirror_gotrue_ban(cur, [user_id], True) == 0
    finally:
        conn.close()


def test_revoke_tokens_sets_the_cutoff_and_kept_session(postgres_dsn, monkeypatch):
    conn = psycopg2.connect(postgres_dsn)
    conn.autocommit = True
    try:
        user_id = _fresh_schema(conn, gotrue_ban_column=False)
        store = _pg_store(conn, monkeypatch)
        before = store.get_user(user_id)
        assert (before.tokens_valid_after, before.kept_session_id) == (0.0, "")

        start = int(time.time())
        with monkeypatch.context() as slow:  # the API host's clock is behind; the database's counts
            slow.setattr("web.api.users.time.time", lambda: start - 500)
            assert store.revoke_tokens(user_id, "sess-a")
        after = store.get_user(user_id)
        assert start <= after.tokens_valid_after <= time.time() and after.kept_session_id == "sess-a"
        assert "tokens_valid_after" not in after.to_dict()

        with conn.cursor() as cur:  # set by a host whose clock is ahead
            cur.execute("UPDATE ck.users SET tokens_valid_after = %s WHERE user_id = %s", (start + 500, user_id))
        assert store.revoke_tokens(user_id)
        later = store.get_user(user_id)
        assert (later.tokens_valid_after, later.kept_session_id) == (start + 500, "")
        assert not store.revoke_tokens(str(uuid.uuid4()))

        with conn.cursor() as cur:
            _token_cutoff_migration(cur, "downgrade")
            cur.execute(
                """SELECT count(*) FROM information_schema.columns WHERE table_schema = 'ck'
                   AND table_name = 'users' AND column_name IN ('tokens_valid_after', 'kept_session_id')"""
            )
            assert cur.fetchone() == (0,)
    finally:
        conn.close()
