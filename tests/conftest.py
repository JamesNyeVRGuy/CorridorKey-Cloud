"""Shared pytest configuration and fixtures for CorridorKey tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest
import torch

from tests._memory_storage import MemoryStorage


@pytest.fixture(scope="session")
def _postgres_server():
    """Use the configured server, or start one disposable local Docker server."""
    import psycopg2

    configured = os.environ.get("CK_TEST_PG_DSN")
    if configured:
        # Connect here so a configured but unavailable database fails immediately,
        # including in CI, instead of silently skipping PostgreSQL coverage.
        psycopg2.connect(configured).close()
        yield configured
        return
    if not shutil.which("docker"):
        pytest.skip("set CK_TEST_PG_DSN or install Docker for PostgreSQL tests")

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
                psycopg2.connect(dsn).close()
                break
            except psycopg2.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        yield dsn
    finally:
        subprocess.run(["docker", "rm", "-f", container_id], check=False, capture_output=True)


@pytest.fixture(scope="module")
def postgres_dsn(_postgres_server):
    """Give each PostgreSQL test module its own database on the shared server."""
    import psycopg2

    name = f"ck_test_{uuid.uuid4().hex}"
    conn = psycopg2.connect(_postgres_server)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
    finally:
        conn.close()
    parts = urlsplit(_postgres_server)
    module_dsn = urlunsplit(parts._replace(path=f"/{name}"))
    try:
        yield module_dsn
    finally:
        conn = psycopg2.connect(_postgres_server)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            conn.close()


@pytest.fixture
def migrated_postgres(postgres_dsn, monkeypatch):
    """Return a PostgresBackend connected to a fresh schema migrated to head."""
    import psycopg2

    from web.api import database
    from web.api.migrate import run_migrations

    conn = psycopg2.connect(postgres_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS ck CASCADE; DROP SCHEMA IF EXISTS auth CASCADE")
        cur.execute("CREATE SCHEMA ck")  # deploy/scripts/db/init-db.sql does this in production
    conn.close()
    monkeypatch.setenv("CK_MIGRATION_URL", postgres_dsn)
    assert run_migrations()
    backend = database.PostgresBackend(postgres_dsn)
    monkeypatch.setattr(database, "_backend", backend)
    try:
        yield backend
    finally:
        backend._pool.closeall()


def _has_gpu():
    """Check if any GPU backend (CUDA or MPS) is available."""
    if torch.cuda.is_available():
        return True
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return True

    return False


def pytest_collection_modifyitems(config, items):
    """Auto-skip GPU tests when hardware is unavailable."""
    if not _has_gpu():
        skip_gpu = pytest.mark.skip(reason="No GPU available (neither CUDA nor MPS)")
        for item in items:
            if "gpu" in item.keywords:
                item.add_marker(skip_gpu)


@pytest.fixture(autouse=True)
def memory_storage(monkeypatch):
    """Give every test a fresh in-memory storage backend instead of Postgres."""
    from web.api import database

    storage = MemoryStorage()
    monkeypatch.setattr(database, "_backend", storage)
    return storage


@pytest.fixture(autouse=True)
def not_shutting_down(monkeypatch):
    """Leaving an app's lifespan marks the process as shutting down: keep that out of later tests."""
    monkeypatch.setattr("web.api.shutdown._draining", threading.Event())
