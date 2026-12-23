"""Tests for the database abstraction layer (CRKY-9)."""

from urllib.parse import quote, quote_plus

import pytest

from web.api import database
from web.api.database import StorageBackend, get_pg_conn


class TestStorageBackendInterface:
    """Verify the abstract interface raises NotImplementedError."""

    def test_get_setting_raises(self):
        with pytest.raises(NotImplementedError):
            StorageBackend().get_setting("key")

    def test_set_setting_raises(self):
        with pytest.raises(NotImplementedError):
            StorageBackend().set_setting("key", "value")

    def test_get_all_settings_raises(self):
        with pytest.raises(NotImplementedError):
            StorageBackend().get_all_settings()

    def test_get_invite_tokens_raises(self):
        with pytest.raises(NotImplementedError):
            StorageBackend().get_invite_tokens()

    def test_save_invite_token_raises(self):
        with pytest.raises(NotImplementedError):
            StorageBackend().save_invite_token("tok", {})

    def test_save_job_history_raises(self):
        with pytest.raises(NotImplementedError):
            StorageBackend().save_job_history([])

    def test_load_job_history_raises(self):
        with pytest.raises(NotImplementedError):
            StorageBackend().load_job_history()


class TestGetStorage:
    """The factory always uses Postgres and never falls back."""

    @pytest.fixture(autouse=True)
    def no_backend(self, monkeypatch, memory_storage):
        monkeypatch.setattr(database, "_backend", None)

    def test_missing_database_url_raises(self, monkeypatch):
        monkeypatch.setattr(database, "_PG_URL", "")
        with pytest.raises(RuntimeError, match="CorridorKey needs Postgres: set CK_DATABASE_URL"):
            database.get_storage()
        assert database._backend is None

    def test_unreachable_database_raises(self, monkeypatch):
        def fail(url):
            raise OSError("connection refused")

        monkeypatch.setattr(database, "_PG_URL", "postgresql://db.invalid/ck")
        monkeypatch.setattr(database, "PostgresBackend", fail)
        with pytest.raises(RuntimeError, match="CorridorKey needs Postgres"):
            database.get_storage()
        assert database._backend is None

    @pytest.mark.parametrize(
        ("url", "leak"),
        [
            ("postgresql://ck:s3cr%40t@db.invalid:6543/ck", "s3cr@t"),
            ("postgresql://ck:s3cr%40t@db.invalid:6543/ck", "s3cr%40t"),
            ("postgresql://ck:pa@ss@db.invalid/ck", "ss@db.invalid"),
            ("postgresql://ck:12/34@db.invalid/ck", "34"),
            ("host=db.invalid password=s3cret", "s3cret"),
        ],
    )
    def test_connection_error_never_shows_password(self, monkeypatch, url, leak):
        def fail(dsn):
            raise OSError(f"could not connect: {leak}")

        monkeypatch.setattr(database, "_PG_URL", url)
        monkeypatch.setattr(database, "PostgresBackend", fail)
        with pytest.raises(RuntimeError, match="CorridorKey needs Postgres") as caught:
            database.get_storage()
        assert leak not in str(caught.value)
        assert caught.value.__suppress_context__

    def test_connection_error_redacts_every_password_form(self, monkeypatch):
        password = "p@s:w/r%d x"
        forms = [password, quote(password, safe=""), quote_plus(password)]
        url = f"postgresql://ck:{quote(password, safe='')}@db.invalid/ck"

        def fail(dsn):
            raise OSError(" | ".join(forms))

        monkeypatch.setattr(database, "_PG_URL", url)
        monkeypatch.setattr(database, "PostgresBackend", fail)
        with pytest.raises(RuntimeError) as caught:
            database.get_storage()
        message = str(caught.value)
        assert "host=db.invalid" in message
        for form in (password, quote(password, safe=""), quote_plus(password), url):
            assert form not in message

    def test_connection_error_names_user_host_and_cause(self, monkeypatch):
        def fail(dsn):
            raise OSError('password authentication failed for user "postgres"')

        monkeypatch.setattr(database, "_PG_URL", "postgresql://postgres:hunter2@supabase-db:5432/ck")
        monkeypatch.setattr(database, "PostgresBackend", fail)
        with pytest.raises(RuntimeError) as caught:
            database.get_storage()
        message = str(caught.value)
        assert "user=postgres host=supabase-db port=5432" in message
        assert "password authentication failed" in message
        assert "hunter2" not in message

    @pytest.mark.parametrize("auth_enabled", ["false", "true"])
    def test_uses_postgres_regardless_of_auth(self, monkeypatch, auth_enabled):
        created = []

        class FakeBackend:
            def __init__(self, url):
                created.append(url)

        monkeypatch.setenv("CK_AUTH_ENABLED", auth_enabled)
        monkeypatch.setattr(database, "_PG_URL", "postgresql://db.invalid/ck")
        monkeypatch.setattr(database, "PostgresBackend", FakeBackend)

        first = database.get_storage()
        assert isinstance(first, FakeBackend)
        assert database.get_storage() is first
        assert created == ["postgresql://db.invalid/ck"]

    def test_api_startup_fails_without_database(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient

        from web.api import app as app_mod

        monkeypatch.setattr(database, "_PG_URL", "")
        monkeypatch.setattr(app_mod, "CLIPS_DIR", str(tmp_path))
        monkeypatch.delenv("CK_DATABASE_URL", raising=False)
        monkeypatch.delenv("CK_MIGRATION_URL", raising=False)
        with pytest.raises(RuntimeError, match="CorridorKey needs Postgres"):
            with TestClient(app_mod.create_app()):
                pass


def test_get_pg_conn_rolls_back_before_returning_failed_connection(monkeypatch):
    events = []

    class Connection:
        autocommit = False

        def rollback(self):
            events.append(("rollback", self.autocommit))

    connection = Connection()

    class Pool:
        def getconn(self):
            return connection

        def putconn(self, conn, close=False):
            events.append(("putconn", conn is connection, close, conn.autocommit))

    backend = object.__new__(database.PostgresBackend)
    backend._pool = Pool()
    monkeypatch.setattr(database, "get_storage", lambda: backend)

    with pytest.raises(RuntimeError, match="migration failed"):
        with get_pg_conn() as conn:
            assert conn.autocommit is True
            raise RuntimeError("migration failed")

    assert events == [("rollback", True), ("putconn", True, False, True)]
