"""One-time import of the old JSON state file."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager

import pytest

from web.api import legacy_state_import as legacy
from web.api.legacy_state_import import STATE_FILE, import_legacy_state


def _write(tmp_path, state) -> None:
    (tmp_path / STATE_FILE).write_text(state if isinstance(state, str) else json.dumps(state), encoding="utf-8")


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
            "job_history": [{"id": "j1"}],
        },
    )

    imported = import_legacy_state(str(tmp_path), memory_storage)

    assert sorted(imported) == ["invite_tokens", "job_history", "local_gpu_enabled", "vram_limit_gb"]
    assert memory_storage.settings == {"vram_limit_gb": 12, "local_gpu_enabled": False}
    assert memory_storage.invite_tokens == {"tok1": {"used": False}}
    assert memory_storage.job_history == [{"id": "j1"}]
    assert not (tmp_path / STATE_FILE).exists()
    assert (tmp_path / f"{STATE_FILE}.imported").exists()


def test_never_overwrites_existing_data(tmp_path, memory_storage):
    memory_storage.set_setting("vram_limit_gb", 24)
    memory_storage.save_invite_token("tok1", {"used": True})
    memory_storage.save_job_history([{"id": "current"}])
    _write(
        tmp_path,
        {
            "vram_limit_gb": 12,
            "invite_tokens": {"tok1": {"used": False}, "tok2": {"used": False}},
            "job_history": [{"id": "old"}],
        },
    )

    assert import_legacy_state(str(tmp_path), memory_storage) == ["invite_tokens"]
    assert memory_storage.settings == {"vram_limit_gb": 24}
    assert memory_storage.invite_tokens == {"tok1": {"used": True}, "tok2": {"used": False}}
    assert memory_storage.job_history == [{"id": "current"}]


def test_is_idempotent_and_keeps_earlier_backups(tmp_path, memory_storage):
    _write(tmp_path, {"a": 1})
    assert import_legacy_state(str(tmp_path), memory_storage) == ["a"]
    assert import_legacy_state(str(tmp_path), memory_storage) == []

    _write(tmp_path, {"a": 2})
    assert import_legacy_state(str(tmp_path), memory_storage) == []
    assert memory_storage.settings == {"a": 1}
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


def test_database_error_leaves_file_for_retry(tmp_path, memory_storage, monkeypatch):
    def fail(key, value):
        raise OSError("database went away")

    monkeypatch.setattr(memory_storage, "add_setting", fail)
    _write(tmp_path, {"a": 1})
    with pytest.raises(OSError):
        import_legacy_state(str(tmp_path), memory_storage)
    assert (tmp_path / STATE_FILE).exists()


def test_copies_blobs_into_their_tables_orgs_first(tmp_path, memory_storage, monkeypatch):
    executed = []

    class Cursor:
        def execute(self, sql, params):
            executed.append((sql.split()[2], json.loads(params[0])))

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

    @contextmanager
    def fake_conn():
        yield Connection()

    monkeypatch.setattr(legacy, "get_pg_conn", fake_conn)
    memory_storage.set_setting("webhooks", {})
    members = [{"org_id": "o1", "user_id": "u1"}]
    _write(tmp_path, {"org_members": members, "orgs": {"o1": {"name": "A"}}, "webhooks": {"w": {}}, "other": 1})

    import_legacy_state(str(tmp_path), memory_storage)

    # "webhooks" was already set, so its table is left alone.
    assert executed == [("ck.orgs", {"o1": {"name": "A"}}), ("ck.org_members", members)]
