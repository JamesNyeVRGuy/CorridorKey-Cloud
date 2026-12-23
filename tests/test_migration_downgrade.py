"""Safety checks for irreversible authentication migration downgrades."""

import importlib.util
from pathlib import Path


def test_downgrade_guards_preserved_data_before_dropping(monkeypatch):
    path = Path(__file__).parents[1] / "web/api/migrations/versions/015_user_bans_legacy_approvals.py"
    spec = importlib.util.spec_from_file_location("auth_migration_015", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    statements = []
    monkeypatch.setattr(migration.op, "execute", statements.append)

    migration.downgrade()

    assert "has_legacy_rows" in statements[0]
    assert "has_active_bans" in statements[0]
    assert "RAISE EXCEPTION" in statements[0]
    assert statements.index(next(sql for sql in statements if "DROP TABLE" in sql)) > 0
