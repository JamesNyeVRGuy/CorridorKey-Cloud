"""Real PostgreSQL coverage for migrating a database that init-db.sql never touched."""

from __future__ import annotations

import uuid

import psycopg2
import pytest
from psycopg2.extensions import make_dsn, parse_dsn

from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api.migrate import run_migrations


def _run(dsn: str, *statements: str) -> None:
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
    finally:
        conn.close()


def _version(dsn: str) -> str:
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version_num FROM ck.alembic_version")
            return cur.fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def fresh(postgres_dsn):  # noqa: F811
    """(admin DSN, owner DSN) of an empty database owned by an ordinary role."""
    name = f"ck_fresh_{uuid.uuid4().hex[:8]}"
    _run(postgres_dsn, f"CREATE ROLE {name} LOGIN PASSWORD 'pw'", f"CREATE DATABASE {name} OWNER {name}")
    parts = parse_dsn(postgres_dsn) | {"dbname": name}

    def url(user: str, password: str) -> str:
        return f"postgresql://{user}:{password}@{parts['host']}:{parts.get('port', 5432)}/{name}"

    yield make_dsn(**parts), url(name, "pw")
    _run(postgres_dsn, f"DROP DATABASE {name} WITH (FORCE)", f"DROP ROLE {name}")


def test_empty_database_migrates_with_only_the_database_url(fresh, monkeypatch):
    admin, owner = fresh
    monkeypatch.setenv("CK_DATABASE_URL", owner)
    monkeypatch.setenv("CK_MIGRATION_URL", "")  # what Compose passes for an unset variable

    assert run_migrations()
    assert _version(admin)


def test_existing_schema_needs_no_create_privilege(fresh, monkeypatch):
    admin, owner = fresh
    monkeypatch.setenv("CK_DATABASE_URL", owner)
    monkeypatch.delenv("CK_MIGRATION_URL", raising=False)
    assert run_migrations()

    role = parse_dsn(owner)["user"]
    _run(admin, f"ALTER DATABASE {role} OWNER TO CURRENT_USER", f"REVOKE CREATE ON DATABASE {role} FROM {role}")
    assert run_migrations()
