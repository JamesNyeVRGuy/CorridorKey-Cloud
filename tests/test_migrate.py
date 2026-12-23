"""Tests for database migration startup reporting."""

import logging

from alembic import command

from web.api.migrate import run_migrations


def test_migration_exception_is_logged_at_error_level(monkeypatch, caplog):
    monkeypatch.setenv("CK_DATABASE_URL", "postgresql://invalid/migration-test")
    monkeypatch.delenv("CK_MIGRATION_URL", raising=False)

    def fail_upgrade(config, revision):
        raise RuntimeError("revision 015 failed")

    monkeypatch.setattr(command, "upgrade", fail_upgrade)
    with caplog.at_level(logging.ERROR, logger="web.api.migrate"):
        assert run_migrations() is False

    assert "Database migrations failed: revision 015 failed" in caplog.text
