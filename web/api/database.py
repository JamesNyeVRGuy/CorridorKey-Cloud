"""Database abstraction layer for CorridorKey cloud platform (CRKY-64).

Provides a unified interface for persisting state. Postgres is required:
CK_DATABASE_URL must be set, whether or not authentication is enabled.
CK_AUTH_ENABLED only controls login, not storage.

Schema (Postgres, in 'ck' schema):
- ck.settings: key-value store for server settings
- ck.invite_tokens: invite tokens for signup
- ck.job_history: completed job records
- ck.gpu_credits: per-user GPU time tracking

Tables are created by deploy/init-db.sql on first container start.
The app falls back to creating the ck schema at runtime if needed.
Note: auth.users is managed by Supabase GoTrue, not by us.
"""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from typing import Any, Generator
from urllib.parse import quote, quote_plus, unquote, urlsplit

logger = logging.getLogger(__name__)

_PG_URL = os.environ.get("CK_DATABASE_URL", "").strip()

# Connection pool parameters
_POOL_MIN = int(os.environ.get("CK_DB_POOL_MIN", "2").strip())
_POOL_MAX = int(os.environ.get("CK_DB_POOL_MAX", "10").strip())

# Docker Swarm silently drops connections idle for 15 minutes. Keepalives stop
# that, and the pool tests a connection that sat idle before handing it out.
_KEEPALIVE = {
    "keepalives": 1,
    "keepalives_idle": 60,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 10_000,  # ms; a send into a dead connection fails instead of hanging
}
_CHECK_AFTER_IDLE = 5.0  # seconds

_PG_REQUIRED = "CorridorKey needs Postgres: set CK_DATABASE_URL"


def _describe_failure(url: str, error: Exception) -> str:
    """Explain a connection failure without ever including the password.

    A malformed URL can make libpq quote fragments of the password as a host or
    port, so error text is only repeated when the URL splits unambiguously.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
        stray_at = parts.netloc.count("@") > 1 or "@" in parts.path + parts.fragment
        if parts.scheme not in ("postgresql", "postgres") or parts.query or stray_at:
            raise ValueError
    except ValueError:
        return "CK_DATABASE_URL is not a plain postgresql://user:password@host/db URL; details withheld"
    detail = str(error).strip()
    if parts.password:
        password = unquote(parts.password)
        forms = {parts.password, password, quote(password, safe=""), quote_plus(password)}
        # Longest first, so a shorter form cannot leave part of a longer one.
        for secret in sorted(forms, key=len, reverse=True):
            detail = detail.replace(secret, "***")
    where = f"user={parts.username or '-'} host={parts.hostname or '-'} port={port or 5432}"
    return f"could not connect or initialize as {where}: {detail}"


class StorageBackend:
    """Abstract storage interface."""

    def get_setting(self, key: str, default: Any = None, *, strict: bool = False) -> Any:
        """Return a setting. *strict* raises when storage fails, instead of returning *default*."""
        raise NotImplementedError

    def set_setting(self, key: str, value: Any) -> None:
        raise NotImplementedError

    def get_all_settings(self) -> dict[str, Any]:
        raise NotImplementedError

    def get_invite_tokens(self) -> dict[str, dict]:
        raise NotImplementedError

    def save_invite_token(self, token: str, data: dict) -> None:
        raise NotImplementedError

    def save_job_history(self, history: list[dict]) -> None:
        raise NotImplementedError

    def load_job_history(self) -> list[dict]:
        raise NotImplementedError

    # Used by the one-time legacy state import. Unlike the methods above these
    # raise on database errors, so a failed import is never mistaken for done.

    def has_setting(self, key: str) -> bool:
        raise NotImplementedError

    def last_settings_write(self) -> float | None:
        """Epoch seconds of the newest settings write, or None if there are none."""
        raise NotImplementedError

    def add_setting(self, key: str, value: Any) -> bool:
        """Store a setting only if the key is unset. Returns True if stored."""
        raise NotImplementedError

    def add_invite_token(self, token: str, data: dict) -> bool:
        """Store an invite token only if it is unknown. Returns True if stored."""
        raise NotImplementedError

    def add_job_history(self, history: list[dict]) -> bool:
        """Store job history only if none is stored. Returns True if stored."""
        raise NotImplementedError


def _create_pool(url: str):
    """Connection pool that replaces connections which died while idle."""
    import psycopg2
    import psycopg2.pool

    class CheckedPool(psycopg2.pool.ThreadedConnectionPool):
        def __init__(self, *args, **kwargs):
            self._returned_at: dict[int, float] = {}
            super().__init__(*args, **kwargs)

        def getconn(self, key=None):
            while True:
                conn = super().getconn(key)
                # A connection made just now has no entry and needs no check.
                returned_at = self._returned_at.pop(id(conn), None)
                if returned_at is None or time.monotonic() - returned_at < _CHECK_AFTER_IDLE:
                    return conn
                try:
                    conn.autocommit = True
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                    return conn
                except psycopg2.Error:
                    logger.info("Replacing a Postgres connection that died while idle")
                    super().putconn(conn, close=True)

        def putconn(self, conn, key=None, close=False):
            if not close and not conn.closed:
                self._returned_at[id(conn)] = time.monotonic()
            super().putconn(conn, key, close)

    return CheckedPool(minconn=_POOL_MIN, maxconn=_POOL_MAX, dsn=url, options="-c search_path=ck,public", **_KEEPALIVE)


class PostgresBackend(StorageBackend):
    """PostgreSQL storage via Supabase Postgres with connection pooling.

    Uses psycopg2.pool.ThreadedConnectionPool for thread-safe concurrent
    access from FastAPI's async request handlers and background workers.
    """

    def __init__(self, database_url: str):
        self._url = database_url
        self._pool = None
        self._init_pool()
        self._init_tables()

    def _init_pool(self):
        """Create the thread-safe connection pool."""
        self._pool = _create_pool(self._url)
        logger.info(f"Postgres connection pool created (min={_POOL_MIN}, max={_POOL_MAX})")

    @contextmanager
    def _conn(self) -> Generator:
        """Acquire a connection from the pool, release on exit.

        Usage:
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute(...)
                cur.close()
        """
        conn = self._pool.getconn()
        conn.autocommit = True
        try:
            yield conn
        finally:
            self._pool.putconn(conn)

    def _init_tables(self):
        """Verify the ck schema and tables exist."""
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                cur.execute("SELECT schema_name FROM information_schema.schemata WHERE schema_name = 'ck'")
                if cur.fetchone():
                    logger.info("Using Postgres ck schema")
                else:
                    logger.info("ck schema not found — attempting to create")
                    try:
                        cur.execute("CREATE SCHEMA IF NOT EXISTS ck")
                        cur.execute("""
                            CREATE TABLE IF NOT EXISTS ck.settings (
                                key TEXT PRIMARY KEY, value JSONB NOT NULL,
                                updated_at TIMESTAMPTZ DEFAULT NOW());
                            CREATE TABLE IF NOT EXISTS ck.invite_tokens (
                                token TEXT PRIMARY KEY, data JSONB NOT NULL,
                                created_at TIMESTAMPTZ DEFAULT NOW());
                            CREATE TABLE IF NOT EXISTS ck.job_history (
                                id SERIAL PRIMARY KEY, data JSONB NOT NULL,
                                created_at TIMESTAMPTZ DEFAULT NOW());
                            CREATE TABLE IF NOT EXISTS ck.gpu_credits (
                                user_id TEXT PRIMARY KEY,
                                contributed_seconds FLOAT DEFAULT 0,
                                consumed_seconds FLOAT DEFAULT 0,
                                updated_at TIMESTAMPTZ DEFAULT NOW());
                            CREATE TABLE IF NOT EXISTS ck.users (
                                user_id TEXT PRIMARY KEY,
                                email TEXT NOT NULL,
                                tier TEXT NOT NULL DEFAULT 'pending',
                                name TEXT NOT NULL DEFAULT '',
                                company TEXT NOT NULL DEFAULT '',
                                role TEXT NOT NULL DEFAULT '',
                                use_case TEXT NOT NULL DEFAULT '',
                                signed_up_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                                approved_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                                approved_by TEXT NOT NULL DEFAULT '');
                            CREATE INDEX IF NOT EXISTS idx_ck_users_email ON ck.users (email);
                            CREATE INDEX IF NOT EXISTS idx_ck_users_tier ON ck.users (tier);
                            CREATE TABLE IF NOT EXISTS ck.node_tokens (
                                token TEXT PRIMARY KEY,
                                org_id TEXT NOT NULL,
                                label TEXT NOT NULL DEFAULT '',
                                created_by TEXT NOT NULL DEFAULT '',
                                created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                                last_used_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                                node_id TEXT,
                                revoked BOOLEAN NOT NULL DEFAULT FALSE);
                            CREATE INDEX IF NOT EXISTS idx_ck_node_tokens_org ON ck.node_tokens (org_id);
                            CREATE TABLE IF NOT EXISTS ck.verification_jobs (
                                original_job_id TEXT PRIMARY KEY,
                                verification_job_id TEXT,
                                status TEXT NOT NULL DEFAULT 'pending',
                                org_id TEXT,
                                details JSONB NOT NULL DEFAULT '{}'::jsonb,
                                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                                completed_at TIMESTAMPTZ);
                            CREATE INDEX IF NOT EXISTS idx_ck_verification_jobs_status ON ck.verification_jobs (status);
                            CREATE TABLE IF NOT EXISTS ck.orgs (
                                org_id TEXT PRIMARY KEY,
                                name TEXT NOT NULL DEFAULT '',
                                owner_id TEXT NOT NULL,
                                personal BOOLEAN NOT NULL DEFAULT FALSE,
                                created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                                deleted_at DOUBLE PRECISION);
                            CREATE INDEX IF NOT EXISTS idx_ck_orgs_owner ON ck.orgs (owner_id);
                            CREATE INDEX IF NOT EXISTS idx_ck_orgs_deleted_at
                                ON ck.orgs (deleted_at) WHERE deleted_at IS NOT NULL;
                            CREATE UNIQUE INDEX IF NOT EXISTS orgs_one_personal_per_owner
                                ON ck.orgs (owner_id) WHERE personal = TRUE;
                            CREATE TABLE IF NOT EXISTS ck.org_members (
                                org_id TEXT NOT NULL REFERENCES ck.orgs(org_id) ON DELETE CASCADE,
                                user_id TEXT NOT NULL,
                                role TEXT NOT NULL DEFAULT 'member',
                                joined_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                                PRIMARY KEY (org_id, user_id));
                            CREATE INDEX IF NOT EXISTS idx_ck_org_members_user ON ck.org_members (user_id);
                            CREATE TABLE IF NOT EXISTS ck.node_reputations (
                                node_id TEXT PRIMARY KEY,
                                completed_jobs BIGINT NOT NULL DEFAULT 0,
                                failed_jobs BIGINT NOT NULL DEFAULT 0,
                                total_frames BIGINT NOT NULL DEFAULT 0,
                                total_processing_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
                                missed_heartbeats BIGINT NOT NULL DEFAULT 0,
                                total_heartbeats BIGINT NOT NULL DEFAULT 0,
                                security_warnings INTEGER NOT NULL DEFAULT 0,
                                last_updated DOUBLE PRECISION NOT NULL DEFAULT 0);
                            CREATE TABLE IF NOT EXISTS ck.webhooks (
                                id TEXT PRIMARY KEY,
                                org_id TEXT NOT NULL,
                                url TEXT NOT NULL,
                                events JSONB NOT NULL DEFAULT '[]'::jsonb,
                                format TEXT NOT NULL DEFAULT 'json',
                                active BOOLEAN NOT NULL DEFAULT TRUE,
                                created_by TEXT NOT NULL DEFAULT '',
                                created_at DOUBLE PRECISION NOT NULL DEFAULT 0);
                            CREATE INDEX IF NOT EXISTS idx_ck_webhooks_org ON ck.webhooks (org_id);
                            CREATE TABLE IF NOT EXISTS ck.ip_allowlist (
                                org_id TEXT NOT NULL,
                                cidr TEXT NOT NULL,
                                PRIMARY KEY (org_id, cidr));
                            CREATE TABLE IF NOT EXISTS ck.org_preferences (
                                org_id TEXT PRIMARY KEY,
                                preferences JSONB NOT NULL DEFAULT '{}'::jsonb,
                                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
                            CREATE TABLE IF NOT EXISTS ck.node_configs (
                                node_id TEXT PRIMARY KEY,
                                config JSONB NOT NULL DEFAULT '{}'::jsonb,
                                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
                            CREATE TABLE IF NOT EXISTS ck.clip_retention_policy (
                                id TEXT PRIMARY KEY,
                                policy JSONB NOT NULL DEFAULT '{}'::jsonb,
                                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
                            CREATE TABLE IF NOT EXISTS ck.cache_runs (
                                id TEXT PRIMARY KEY,
                                job TEXT NOT NULL,
                                started_at DOUBLE PRECISION NOT NULL,
                                record JSONB NOT NULL);
                            CREATE INDEX IF NOT EXISTS idx_ck_cache_runs_job
                                ON ck.cache_runs (job, started_at DESC);
                            CREATE TABLE IF NOT EXISTS ck.credit_grants (
                                org_id TEXT NOT NULL,
                                grant_type TEXT NOT NULL,
                                period TEXT NOT NULL,
                                granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                                seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
                                PRIMARY KEY (org_id, grant_type, period));
                            CREATE INDEX IF NOT EXISTS idx_ck_credit_grants_period
                                ON ck.credit_grants (grant_type, period);
                        """)
                        logger.info("Created ck schema and tables")
                    except Exception as schema_err:
                        raise RuntimeError(
                            f"Cannot create ck schema ({schema_err}). Run deploy/init-db.sql as supabase_admin."
                        ) from schema_err
                cur.close()
            except RuntimeError:
                cur.close()
                raise
            except Exception as e:
                cur.close()
                raise RuntimeError(f"Postgres initialization failed: {e}") from e

    def get_setting(self, key: str, default: Any = None, *, strict: bool = False) -> Any:
        try:
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
                row = cur.fetchone()
                cur.close()
                return row[0] if row else default
        except Exception:
            if strict:
                raise
            return default

    def set_setting(self, key: str, value: Any) -> None:
        try:
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute(
                    """INSERT INTO settings (key, value, updated_at) VALUES (%s, %s, NOW())
                       ON CONFLICT (key) DO UPDATE SET value = %s, updated_at = NOW()""",
                    (key, json.dumps(value), json.dumps(value)),
                )
                cur.close()
        except Exception as e:
            logger.error(f"Failed to save setting {key}: {e}")

    def get_all_settings(self) -> dict[str, Any]:
        try:
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT key, value FROM settings")
                result = {row[0]: row[1] for row in cur.fetchall()}
                cur.close()
                return result
        except Exception:
            return {}

    def get_invite_tokens(self) -> dict[str, dict]:
        try:
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT token, data FROM invite_tokens")
                result = {row[0]: row[1] for row in cur.fetchall()}
                cur.close()
                return result
        except Exception:
            return {}

    def save_invite_token(self, token: str, data: dict) -> None:
        try:
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute(
                    """INSERT INTO invite_tokens (token, data) VALUES (%s, %s)
                       ON CONFLICT (token) DO UPDATE SET data = %s""",
                    (token, json.dumps(data), json.dumps(data)),
                )
                cur.close()
        except Exception as e:
            logger.error(f"Failed to save invite token: {e}")

    def save_job_history(self, history: list[dict]) -> None:
        try:
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute("DELETE FROM job_history")
                if history:
                    cur.execute(
                        "INSERT INTO job_history (data) VALUES (%s)",
                        (json.dumps(history[-200:]),),
                    )
                cur.close()
        except Exception as e:
            logger.error(f"Failed to save job history: {e}")

    def load_job_history(self) -> list[dict]:
        try:
            with self._conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT data FROM job_history ORDER BY id DESC LIMIT 1")
                row = cur.fetchone()
                cur.close()
                return row[0] if row else []
        except Exception:
            return []

    def _execute(self, sql: str, params: tuple) -> int:
        """Run one statement and return the affected row count."""
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                return cur.rowcount
            finally:
                cur.close()

    def has_setting(self, key: str) -> bool:
        return self._execute("SELECT 1 FROM settings WHERE key = %s", (key,)) > 0

    def last_settings_write(self) -> float | None:
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                cur.execute("SELECT EXTRACT(EPOCH FROM max(updated_at)) FROM settings")
                (newest,) = cur.fetchone()
            finally:
                cur.close()
        return None if newest is None else float(newest)

    def add_setting(self, key: str, value: Any) -> bool:
        sql = "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING"
        return self._execute(sql, (key, json.dumps(value))) > 0

    def add_invite_token(self, token: str, data: dict) -> bool:
        sql = "INSERT INTO invite_tokens (token, data) VALUES (%s, %s) ON CONFLICT (token) DO NOTHING"
        return self._execute(sql, (token, json.dumps(data))) > 0

    def add_job_history(self, history: list[dict]) -> bool:
        sql = "INSERT INTO job_history (data) SELECT %s::jsonb WHERE NOT EXISTS (SELECT 1 FROM job_history)"
        return self._execute(sql, (json.dumps(history[-200:]),)) > 0

    @property
    def pool_stats(self) -> dict:
        """Return pool usage stats for health checks."""
        if not self._pool:
            return {"available": False}
        return {
            "available": True,
            "min": _POOL_MIN,
            "max": _POOL_MAX,
        }


# Singleton backend instance
_backend: StorageBackend | None = None


def get_storage() -> StorageBackend:
    """Get the storage backend (singleton). Raises RuntimeError without Postgres."""
    global _backend
    if _backend is None:
        if not _PG_URL:
            raise RuntimeError(_PG_REQUIRED)
        try:
            _backend = PostgresBackend(_PG_URL)
        except Exception as e:
            # "from None": the chained traceback would repeat the unredacted text.
            raise RuntimeError(f"{_PG_REQUIRED} ({_describe_failure(_PG_URL, e)})") from None
        logger.info("Using PostgreSQL storage backend")
    return _backend


@contextmanager
def get_pg_conn() -> Generator:
    """Get a Postgres connection from the pool for direct queries.

    Use this for queries outside the StorageBackend interface, such as
    updating Supabase auth.users. Returns None-yielding context if
    Postgres is not available.

    Usage:
        with get_pg_conn() as conn:
            if conn is None:
                return  # Postgres not available
            cur = conn.cursor()
            cur.execute(...)
            cur.close()
    """
    backend = get_storage()
    if isinstance(backend, PostgresBackend) and backend._pool:
        conn = backend._pool.getconn()
        conn.autocommit = True
        try:
            yield conn
        except BaseException:
            # Explicit transactions (for example UserStore's one-shot
            # migration) can be left aborted by an exception even though this
            # connection normally runs in autocommit mode. Clean it before it
            # returns to the pool.
            try:
                conn.rollback()
            except Exception:
                logger.exception("Could not roll back pooled Postgres connection; discarding it")
                backend._pool.putconn(conn, close=True)
                conn = None
            raise
        finally:
            if conn is not None:
                # psycopg2's rollback() is a no-op while autocommit is enabled.
                # A caller may have left an explicit transaction open, so end
                # it with SQL before returning the connection to the pool.
                try:
                    status = getattr(getattr(conn, "info", None), "transaction_status", 0)
                    if status != 0:  # TRANSACTION_STATUS_IDLE
                        with conn.cursor() as cur:
                            cur.execute("ROLLBACK")
                    conn.autocommit = True
                except Exception:
                    logger.exception("Could not clean pooled Postgres connection; discarding it")
                    backend._pool.putconn(conn, close=True)
                    conn = None
                if conn is not None:
                    backend._pool.putconn(conn)
    else:
        yield None
