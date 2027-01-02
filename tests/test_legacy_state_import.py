"""One-time import of the old JSON state file."""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager

import psycopg2
import pytest

from web.api import legacy_state_import as legacy
from web.api.legacy_state_import import (
    IMPORTED_MARKER,
    STATE_FILE,
    LegacyStateAlreadyImported,
    import_legacy_state,
)
from web.api.node_tokens import hash_token


def _write(tmp_path, state, *, age: float = -60) -> None:
    """Write the state file, by default newer than any setting (a live file)."""
    path = tmp_path / STATE_FILE
    path.write_text(state if isinstance(state, str) else json.dumps(state), encoding="utf-8")
    mtime = time.time() - age
    os.utime(path, (mtime, mtime))


def _hashed(token: str) -> dict:
    """How an empty node-token entry reaches the table copy."""
    return {hash_token(token): {"token_preview": token[:8]}}


def _job(job_id: str) -> dict:
    return {"id": job_id, "job_type": "inference", "clip_name": "c", "status": "completed"}


def _fake_tables(monkeypatch, rowcount: int = 1, error: Exception | None = None, filled: tuple = ()) -> list:
    """Replace the Postgres connection; returns the (table, value) statements run."""
    executed: list = []

    class Cursor:
        def execute(self, sql, params=None):
            if sql.startswith("SELECT count(*)"):
                self.row = (0,)
                return
            if sql.startswith("SELECT 1 FROM"):
                self.row = (1,) if sql.split()[3] in filled else None
                return
            if error:
                raise error
            executed.append((sql.split()[2], json.loads(params[0])))
            self.rowcount = rowcount

        def fetchone(self):
            return self.row

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

    @contextmanager
    def fake_conn():
        yield Connection()

    monkeypatch.setattr(legacy, "get_pg_conn", fake_conn)
    return executed


def _names(tmp_path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(STATE_FILE))


def test_no_file_is_a_noop(tmp_path, memory_storage):
    assert import_legacy_state(str(tmp_path), memory_storage) == []
    assert memory_storage.settings == {}


def test_imports_missing_keys_and_renames(tmp_path, memory_storage):
    _write(
        tmp_path,
        {
            "vram_limit_gb": 12,
            "local_gpu_enabled": False,
            "invite_tokens": {"tok1": {"used": False}},
            "job_history": [_job("j1")],
        },
    )

    imported = import_legacy_state(str(tmp_path), memory_storage)

    assert sorted(imported) == ["invite_tokens", "job_history", "local_gpu_enabled", "vram_limit_gb"]
    assert memory_storage.has_setting(IMPORTED_MARKER)
    assert {k: v for k, v in memory_storage.settings.items() if k != IMPORTED_MARKER} == {
        "vram_limit_gb": 12,
        "local_gpu_enabled": False,
    }
    assert memory_storage.invite_tokens == {"tok1": {"used": False}}
    assert memory_storage.job_history == [_job("j1")]
    assert not (tmp_path / STATE_FILE).exists()
    assert (tmp_path / f"{STATE_FILE}.imported").exists()


def test_never_overwrites_existing_data(tmp_path, memory_storage):
    memory_storage.set_setting("vram_limit_gb", 24)
    memory_storage.save_invite_token("tok1", {"used": True})
    memory_storage.save_job_history([_job("current")])
    _write(
        tmp_path,
        {
            "vram_limit_gb": 12,
            "invite_tokens": {"tok1": {"used": False}, "tok2": {"used": False}},
            "job_history": [_job("old")],
        },
    )

    assert import_legacy_state(str(tmp_path), memory_storage) == ["invite_tokens"]
    assert memory_storage.has_setting(IMPORTED_MARKER)
    assert {k: v for k, v in memory_storage.settings.items() if k != IMPORTED_MARKER} == {"vram_limit_gb": 24}
    assert memory_storage.invite_tokens == {"tok1": {"used": True}, "tok2": {"used": False}}
    assert memory_storage.job_history == [_job("current")]


def test_is_idempotent_and_keeps_earlier_backups(tmp_path, memory_storage):
    _write(tmp_path, {"a": 1})
    assert import_legacy_state(str(tmp_path), memory_storage) == ["a"]
    marker = memory_storage.get_setting(IMPORTED_MARKER)
    assert import_legacy_state(str(tmp_path), memory_storage) == []

    _write(tmp_path, {"a": 2})
    with pytest.raises(LegacyStateAlreadyImported):
        import_legacy_state(str(tmp_path), memory_storage)
    assert _names(tmp_path) == [STATE_FILE, f"{STATE_FILE}.imported"]

    assert import_legacy_state(str(tmp_path), memory_storage, force=True) == []
    assert memory_storage.get_setting(IMPORTED_MARKER) == marker
    assert {k: v for k, v in memory_storage.settings.items() if k != IMPORTED_MARKER} == {"a": 1}
    assert json.loads((tmp_path / f"{STATE_FILE}.imported").read_text()) == {"a": 1}
    assert json.loads((tmp_path / f"{STATE_FILE}.imported.2").read_text()) == {"a": 2}


def test_logs_key_names_only(tmp_path, memory_storage, caplog):
    _write(tmp_path, {"webhooks": {"w1": {"url": "https://hooks.invalid/secret-value"}}})
    with caplog.at_level(logging.INFO, logger=legacy.__name__):
        import_legacy_state(str(tmp_path), memory_storage)
    assert "webhooks" in caplog.text
    assert "secret-value" not in caplog.text


@pytest.mark.parametrize("content", ["{not json", "[1, 2]"])
def test_unreadable_file_is_left_in_place(tmp_path, memory_storage, content):
    _write(tmp_path, content)
    assert import_legacy_state(str(tmp_path), memory_storage) == []
    assert (tmp_path / STATE_FILE).exists()
    assert not memory_storage.has_setting(IMPORTED_MARKER)


def test_database_error_restores_the_file_for_retry(tmp_path, memory_storage, monkeypatch):
    def fail(key, value):
        raise OSError("database went away")

    monkeypatch.setattr(memory_storage, "add_setting", fail)
    _write(tmp_path, {"a": 1})
    with pytest.raises(OSError):
        import_legacy_state(str(tmp_path), memory_storage)
    assert _names(tmp_path) == [STATE_FILE]
    assert not memory_storage.has_setting(IMPORTED_MARKER)


def test_marker_write_error_restores_the_file_and_allows_retry(tmp_path, memory_storage, monkeypatch):
    add_setting = memory_storage.add_setting

    def fail_on_marker(key, value):
        if key == IMPORTED_MARKER:
            raise OSError("database went away")
        return add_setting(key, value)

    monkeypatch.setattr(memory_storage, "add_setting", fail_on_marker)
    _write(tmp_path, {"a": 1})
    with pytest.raises(OSError):
        import_legacy_state(str(tmp_path), memory_storage)
    assert _names(tmp_path) == [STATE_FILE]
    assert not memory_storage.has_setting(IMPORTED_MARKER)

    # Once the database recovers, retrying completes and records the marker.
    monkeypatch.setattr(memory_storage, "add_setting", add_setting)
    assert import_legacy_state(str(tmp_path), memory_storage) == []
    assert memory_storage.get_setting("a") == 1
    assert memory_storage.has_setting(IMPORTED_MARKER)
    assert _names(tmp_path) == [f"{STATE_FILE}.imported"]


def test_marker_check_error_propagates_and_leaves_file(tmp_path, memory_storage, monkeypatch):
    def fail(key):
        raise OSError("database went away")

    monkeypatch.setattr(memory_storage, "has_setting", fail)
    _write(tmp_path, {"a": 1})
    with pytest.raises(OSError):
        import_legacy_state(str(tmp_path), memory_storage)
    assert _names(tmp_path) == [STATE_FILE]


def test_marker_blocks_stale_copied_and_empty_table_reimports(tmp_path, memory_storage, monkeypatch):
    executed = _fake_tables(monkeypatch)
    _write(tmp_path, {"users": {"u1": {"email": "old@example.test"}}})
    assert import_legacy_state(str(tmp_path), memory_storage) == ["users"]
    assert memory_storage.has_setting(IMPORTED_MARKER)
    executed.clear()

    # Simulate all rows deleted and settings timestamp absent (so a stale file
    # would otherwise look current), plus a copied file with a fresh mtime.
    memory_storage.last_write = None
    _write(tmp_path, {"users": {"u1": {"email": "old@example.test"}}}, age=-60)
    with pytest.raises(LegacyStateAlreadyImported):
        import_legacy_state(str(tmp_path), memory_storage)
    assert executed == []
    assert _names(tmp_path) == [STATE_FILE, f"{STATE_FILE}.imported"]

    # Same refusal for a file with an old mtime.
    _write(tmp_path, {"users": {"u1": {"email": "old@example.test"}}}, age=3600)
    with pytest.raises(LegacyStateAlreadyImported):
        import_legacy_state(str(tmp_path), memory_storage)
    assert executed == []
    assert _names(tmp_path) == [STATE_FILE, f"{STATE_FILE}.imported"]


def test_force_skips_marker_and_keeps_existing_marker_and_staleness_checks(tmp_path, memory_storage, monkeypatch):
    executed = _fake_tables(monkeypatch)
    memory_storage.set_setting(IMPORTED_MARKER, {"at": 123.0})
    memory_storage.set_setting("node_tokens", {"kept": {}})

    # Stale file with --force still honors the existing timestamp/data guard.
    _write(tmp_path, {"node_tokens": {"old": {}}, "webhooks": {"w": {}}}, age=3600)
    assert import_legacy_state(str(tmp_path), memory_storage, force=True) == ["webhooks"]
    assert executed == [("ck.webhooks", {"w": {}})]
    assert memory_storage.get_setting(IMPORTED_MARKER) == {"at": 123.0}

    # Fresh mtime with --force merges missing table rows and keeps the marker.
    executed.clear()
    _write(tmp_path, {"node_tokens": {"new": {}}}, age=-60)
    assert import_legacy_state(str(tmp_path), memory_storage, force=True) == ["node_tokens"]
    assert executed == [("ck.node_tokens", _hashed("new"))]
    assert memory_storage.get_setting(IMPORTED_MARKER) == {"at": 123.0}


def test_file_is_claimed_before_it_is_read(tmp_path, memory_storage, monkeypatch):
    seen = []

    calls = []

    def add(key, value):
        calls.append(key)
        # What a second instance finds while the first one is importing.
        seen.append((_names(tmp_path), import_legacy_state(str(tmp_path), memory_storage)))
        return True

    monkeypatch.setattr(memory_storage, "add_setting", add)
    _write(tmp_path, {"a": 1})

    assert import_legacy_state(str(tmp_path), memory_storage) == ["a"]

    assert calls == ["a", IMPORTED_MARKER]
    for names, second in seen:
        assert second == []
        assert len(names) == 1 and names[0].startswith(f"{STATE_FILE}.importing.")
    assert _names(tmp_path) == [f"{STATE_FILE}.imported"]


def test_copies_blobs_into_their_tables_orgs_first(tmp_path, memory_storage, monkeypatch):
    executed = _fake_tables(monkeypatch)
    members = [{"org_id": "o1", "user_id": "u1"}]
    _write(tmp_path, {"org_members": members, "orgs": {"o1": {"name": "A"}}, "other": 1})

    import_legacy_state(str(tmp_path), memory_storage)

    assert executed == [("ck.orgs", {"o1": {"name": "A"}}), ("ck.org_members", members)]


@pytest.mark.parametrize(("rowcount", "expected"), [(1, ["node_tokens"]), (0, [])])
def test_table_is_merged_even_when_setting_exists(tmp_path, memory_storage, monkeypatch, rowcount, expected):
    executed = _fake_tables(monkeypatch, rowcount=rowcount)
    memory_storage.set_setting("node_tokens", {"old": {}})
    _write(tmp_path, {"node_tokens": {"new": {}}})

    assert import_legacy_state(str(tmp_path), memory_storage) == expected

    assert executed == [("ck.node_tokens", _hashed("new"))]
    assert {k: v for k, v in memory_storage.settings.items() if k != IMPORTED_MARKER} == {"node_tokens": {"old": {}}}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("invite_tokens", ["tok"]),
        ("job_history", {"id": "j"}),
        ("orgs", ["o1"]),
        ("org_members", {"o1": {}}),
        ("node_tokens", "t"),
        ("gpu_credits", None),
        ("invite_tokens", None),
    ],
)
def test_malformed_key_is_skipped(tmp_path, memory_storage, monkeypatch, caplog, key, value):
    executed = _fake_tables(monkeypatch)
    _write(tmp_path, {key: value, "other": 1})

    imported = import_legacy_state(str(tmp_path), memory_storage)

    assert imported == ["other"]
    assert executed == []
    assert key in caplog.text
    assert _names(tmp_path) == [f"{STATE_FILE}.imported"]


def test_malformed_entries_are_dropped(tmp_path, memory_storage, monkeypatch):
    _fake_tables(monkeypatch)
    _write(
        tmp_path,
        {
            "invite_tokens": {"good": {}, "bad": 1},
            "job_history": [_job("good"), "bad", {"id": "no-type"}, {**_job("x"), "status": "nope"}],
            "ip_allowlists": {"o1": ["10.0.0.0/8"], "o2": "bad"},
        },
    )

    import_legacy_state(str(tmp_path), memory_storage)

    assert memory_storage.invite_tokens == {"good": {}}
    assert memory_storage.job_history == [_job("good")]
    assert {k: v for k, v in memory_storage.settings.items() if k != IMPORTED_MARKER} == {
        "ip_allowlists": {"o1": ["10.0.0.0/8"]}
    }


def test_data_rejected_by_postgres_skips_only_that_key(tmp_path, memory_storage, monkeypatch, caplog):
    _fake_tables(monkeypatch, error=psycopg2.DataError("invalid input syntax: 'secret-value'"))
    _write(tmp_path, {"node_reputations": {"n": {"completed_jobs": "secret-value"}}, "other": 1})

    assert import_legacy_state(str(tmp_path), memory_storage) == ["other"]

    assert "node_reputations" not in memory_storage.settings
    assert "secret-value" not in caplog.text


def test_stale_file_does_not_merge_keys_already_set(tmp_path, memory_storage, monkeypatch, caplog):
    executed = _fake_tables(monkeypatch)
    memory_storage.set_setting("node_tokens", {"kept": {}})
    _write(
        tmp_path,
        {"node_tokens": {"revoked-secret": {}}, "webhooks": {"w": {}}, "invite_tokens": {"i": {}}},
        age=3600,
    )

    imported = import_legacy_state(str(tmp_path), memory_storage)

    assert sorted(imported) == ["invite_tokens", "webhooks"]
    assert executed == [("ck.webhooks", {"w": {}})]
    assert {k: v for k, v in memory_storage.settings.items() if k != IMPORTED_MARKER} == {
        "node_tokens": {"kept": {}},
        "webhooks": {"w": {}},
    }
    assert "older than the database's last write" in caplog.text
    assert "node_tokens" in caplog.text
    assert "revoked-secret" not in caplog.text
    assert _names(tmp_path) == [f"{STATE_FILE}.imported"]


def test_old_file_is_live_when_no_setting_was_ever_written(tmp_path, memory_storage, monkeypatch):
    executed = _fake_tables(monkeypatch)
    _write(tmp_path, {"node_tokens": {"t": {}}}, age=3600)

    assert import_legacy_state(str(tmp_path), memory_storage) == ["node_tokens"]
    assert executed == [("ck.node_tokens", _hashed("t"))]


def test_retry_after_partial_import_has_already_merged_every_table(tmp_path, memory_storage, monkeypatch):
    executed = _fake_tables(monkeypatch)
    memory_storage.set_setting("webhooks", {})
    memory_storage.last_write -= 120
    add_setting = memory_storage.add_setting

    def fail_on_webhooks(key, value):
        if key == "webhooks":
            raise OSError("database went away")
        return add_setting(key, value)

    monkeypatch.setattr(memory_storage, "add_setting", fail_on_webhooks)
    _write(tmp_path, {"orgs": {"o": {}}, "webhooks": {"w": {}}}, age=60)

    with pytest.raises(OSError):
        import_legacy_state(str(tmp_path), memory_storage)

    # "orgs" was stored before the failure, so a retry treats the file as stale.
    assert [table for table, _ in executed] == ["ck.orgs", "ck.webhooks"]
    assert not memory_storage.has_setting(IMPORTED_MARKER)


def test_stale_file_does_not_touch_tables_that_have_rows(tmp_path, memory_storage, monkeypatch, caplog):
    executed = _fake_tables(monkeypatch, filled=("ck.node_tokens", "ck.invite_tokens"))
    memory_storage.set_setting("other", 1)
    _write(tmp_path, {"node_tokens": {"t": {}}, "invite_tokens": {"i": {}}, "webhooks": {"w": {}}}, age=3600)

    assert import_legacy_state(str(tmp_path), memory_storage) == ["webhooks"]

    assert executed == [("ck.webhooks", {"w": {}})]
    assert "node_tokens" not in memory_storage.settings
    assert memory_storage.invite_tokens == {}
    assert "node_tokens" in caplog.text and "invite_tokens" in caplog.text


def test_live_file_merges_into_tables_that_have_rows(tmp_path, memory_storage, monkeypatch):
    executed = _fake_tables(monkeypatch, filled=("ck.node_tokens",))
    _write(tmp_path, {"node_tokens": {"t": {}}})

    assert import_legacy_state(str(tmp_path), memory_storage) == ["node_tokens"]
    assert executed == [("ck.node_tokens", _hashed("t"))]


# --- Startup guard and the manual migration command ---


def test_startup_refuses_unmigrated_state(tmp_path):
    legacy.check_no_legacy_state(str(tmp_path))  # nothing there: starts
    _write(tmp_path, {"a": 1})
    with pytest.raises(legacy.LegacyStateFound, match="python -m web.api.legacy_state_import"):
        legacy.check_no_legacy_state(str(tmp_path))


def test_startup_refuses_interrupted_import(tmp_path):
    (tmp_path / f"{STATE_FILE}.importing.abc").write_text("{}")
    with pytest.raises(legacy.LegacyStateFound, match="importing.abc"):
        legacy.check_no_legacy_state(str(tmp_path))


def test_startup_allows_imported_file(tmp_path):
    (tmp_path / f"{STATE_FILE}.imported").write_text("{}")
    legacy.check_no_legacy_state(str(tmp_path))


def test_cli_migrates_then_startup_is_allowed(tmp_path, memory_storage, monkeypatch):
    monkeypatch.setattr("web.api.migrate.run_migrations", lambda: True)
    monkeypatch.setattr("web.api.database.get_storage", lambda: memory_storage)
    _write(tmp_path, {"a": 1})

    assert legacy.main(["--clips-dir", str(tmp_path)]) == 0

    assert memory_storage.get_setting("a") == 1
    assert _names(tmp_path) == [f"{STATE_FILE}.imported"]
    legacy.check_no_legacy_state(str(tmp_path))
    assert legacy.main(["--clips-dir", str(tmp_path)]) == 0  # nothing left to do


def test_cli_fails_on_migration_error_or_unreadable_file(tmp_path, memory_storage, monkeypatch):
    monkeypatch.setattr("web.api.database.get_storage", lambda: memory_storage)
    _write(tmp_path, {"a": 1})
    monkeypatch.setattr("web.api.migrate.run_migrations", lambda: False)
    assert legacy.main(["--clips-dir", str(tmp_path)]) == 1
    assert _names(tmp_path) == [STATE_FILE]

    monkeypatch.setattr("web.api.migrate.run_migrations", lambda: True)
    _write(tmp_path, "not json")
    assert legacy.main(["--clips-dir", str(tmp_path)]) == 1
    assert _names(tmp_path) == [STATE_FILE]


def test_cli_reports_interrupted_import(tmp_path):
    (tmp_path / f"{STATE_FILE}.importing.abc").write_text("{}")
    assert legacy.main(["--clips-dir", str(tmp_path)]) == 1


def test_cli_refuses_repeat_import_until_forced(tmp_path, memory_storage, monkeypatch, caplog):
    monkeypatch.setattr("web.api.migrate.run_migrations", lambda: True)
    monkeypatch.setattr("web.api.database.get_storage", lambda: memory_storage)
    _write(tmp_path, {"a": 1})

    assert legacy.main(["--clips-dir", str(tmp_path)]) == 0
    assert memory_storage.has_setting(IMPORTED_MARKER)
    marker = memory_storage.get_setting(IMPORTED_MARKER)

    _write(tmp_path, {"b": 2})
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=legacy.__name__):
        assert legacy.main(["--clips-dir", str(tmp_path)]) == 1
    assert "--force" in caplog.text
    assert not memory_storage.has_setting("b")
    assert _names(tmp_path) == [STATE_FILE, f"{STATE_FILE}.imported"]

    assert legacy.main(["--clips-dir", str(tmp_path), "--force"]) == 0
    assert memory_storage.get_setting("b") == 2
    assert memory_storage.get_setting(IMPORTED_MARKER) == marker
    assert _names(tmp_path) == [f"{STATE_FILE}.imported", f"{STATE_FILE}.imported.2"]
