"""Migrate the old JSON state file into Postgres (manual, one-time).

Releases that could run without a database kept server state in
``<clips_dir>/corridorkey_server_state.json``. The API no longer reads it and
refuses to start while it is present (see ``check_no_legacy_state``). Run this
module once to copy it into Postgres; the file is then renamed to
``*.imported``:

    CK_DATABASE_URL=... python -m web.api.legacy_state_import [--clips-dir DIR] [--force]

Data already in Postgres always wins, and a file older than the database's last
settings write only fills keys that have neither a setting nor any rows in
their table. Only key names are logged: values include tokens and webhook URLs.

Alembic revisions 004-012 copied the matching ``ck.settings`` blobs into their
own tables, but only once, when each revision ran. A file imported later needs
the same copy here or the application would never see that data.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import time
import uuid

import psycopg2

from backend.job_queue import LEGACY_JOB_TYPES, JobStatus, JobType

from .database import StorageBackend, get_pg_conn
from .node_tokens import PREVIEW_LENGTH, hash_token

logger = logging.getLogger(__name__)

STATE_FILE = "corridorkey_server_state.json"
IMPORTED_MARKER = "legacy_state_imported"
_MALFORMED = object()

# Settings key -> statement copying its blob (passed as JSON text) into the
# table the application reads. Order matters: orgs before org_members.
_TABLE_COPIES: dict[str, str] = {
    "users": """
        INSERT INTO ck.users (user_id, email, tier, name, company, role, use_case,
                              signed_up_at, approved_at, approved_by, banned_at, banned_by, ban_reason)
        SELECT key, COALESCE(value->>'email', ''), COALESCE(value->>'tier', 'pending'),
               COALESCE(value->>'name', ''), COALESCE(value->>'company', ''),
               COALESCE(value->>'role', ''), COALESCE(value->>'use_case', ''),
               COALESCE((value->>'signed_up_at')::float8, 0), COALESCE((value->>'approved_at')::float8, 0),
               COALESCE(value->>'approved_by', ''), NULLIF((value->>'banned_at')::float8, 0),
               value->>'banned_by', value->>'ban_reason'
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (user_id) DO NOTHING""",
    "users_legacy_approvals": """
        INSERT INTO ck.legacy_user_approvals
            (user_id, email, legacy_tier, signed_up_at, approved_at, approved_by, migrated_at)
        SELECT key, value->>'email', value->>'legacy_tier', (value->>'signed_up_at')::float8,
               (value->>'approved_at')::float8, value->>'approved_by', (value->>'migrated_at')::float8
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (user_id) DO NOTHING""",
    "orgs": """
        INSERT INTO ck.orgs (org_id, name, owner_id, personal, created_at, deleted_at)
        SELECT key, COALESCE(value->>'name', ''), COALESCE(value->>'owner_id', ''),
               COALESCE((value->>'personal')::boolean, FALSE), COALESCE((value->>'created_at')::float8, 0),
               NULLIF((value->>'deleted_at')::float8, 0)
        FROM jsonb_each(%s::jsonb)
        ORDER BY COALESCE((value->>'created_at')::float8, 0)
        ON CONFLICT (org_id) DO NOTHING""",
    "org_members": """
        INSERT INTO ck.org_members (org_id, user_id, role, joined_at)
        SELECT m->>'org_id', m->>'user_id', COALESCE(m->>'role', 'member'),
               COALESCE((m->>'joined_at')::float8, 0)
        FROM jsonb_array_elements(%s::jsonb) AS m
        WHERE EXISTS (SELECT 1 FROM ck.orgs o WHERE o.org_id = m->>'org_id')
        ON CONFLICT (org_id, user_id) DO NOTHING""",
    "node_tokens": """
        INSERT INTO ck.node_tokens
            (token_hash, token_preview, org_id, label, created_by, created_at, last_used_at, node_id, revoked)
        SELECT key, COALESCE(value->>'token_preview', ''),
               COALESCE(value->>'org_id', ''), COALESCE(value->>'label', ''),
               COALESCE(value->>'created_by', ''), COALESCE((value->>'created_at')::float8, 0),
               COALESCE((value->>'last_used_at')::float8, 0), NULLIF(value->>'node_id', ''),
               COALESCE((value->>'revoked')::boolean, FALSE)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (token_hash) DO NOTHING""",
    "verification_jobs": """
        INSERT INTO ck.verification_jobs (original_job_id, verification_job_id, status, org_id, details)
        SELECT key, NULLIF(value->>'verification_job_id', ''), COALESCE(value->>'status', 'pending'),
               NULLIF(value->>'org_id', ''), COALESCE(value->'details', '{}'::jsonb)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (original_job_id) DO NOTHING""",
    "node_reputations": """
        INSERT INTO ck.node_reputations
            (node_id, completed_jobs, failed_jobs, total_frames, total_processing_seconds,
             missed_heartbeats, total_heartbeats, security_warnings, last_updated)
        SELECT key, COALESCE((value->>'completed_jobs')::bigint, 0),
               COALESCE((value->>'failed_jobs')::bigint, 0), COALESCE((value->>'total_frames')::bigint, 0),
               COALESCE((value->>'total_processing_seconds')::float8, 0),
               COALESCE((value->>'missed_heartbeats')::bigint, 0),
               COALESCE((value->>'total_heartbeats')::bigint, 0),
               COALESCE((value->>'security_warnings')::integer, 0),
               COALESCE((value->>'last_updated')::float8, 0)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (node_id) DO NOTHING""",
    "webhooks": """
        INSERT INTO ck.webhooks (id, org_id, url, events, format, active, created_by, created_at)
        SELECT key, COALESCE(value->>'org_id', ''), COALESCE(value->>'url', ''),
               COALESCE(value->'events', '[]'::jsonb), COALESCE(value->>'format', 'json'),
               COALESCE((value->>'active')::boolean, TRUE), COALESCE(value->>'created_by', ''),
               COALESCE((value->>'created_at')::float8, 0)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (id) DO NOTHING""",
    "ip_allowlists": """
        INSERT INTO ck.ip_allowlist (org_id, cidr)
        SELECT key, jsonb_array_elements_text(value)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (org_id, cidr) DO NOTHING""",
    "org_preferences": """
        INSERT INTO ck.org_preferences (org_id, preferences)
        SELECT key, value FROM jsonb_each(%s::jsonb)
        ON CONFLICT (org_id) DO NOTHING""",
    "node_configs": """
        INSERT INTO ck.node_configs (node_id, config)
        SELECT key, value FROM jsonb_each(%s::jsonb)
        ON CONFLICT (node_id) DO NOTHING""",
    "clip_retention_policy": """
        INSERT INTO ck.clip_retention_policy (id, policy)
        VALUES ('default', %s::jsonb)
        ON CONFLICT (id) DO NOTHING""",
    "gpu_credits": """
        INSERT INTO ck.gpu_credits (org_id, contributed_seconds, consumed_seconds, free_seconds, granted_seconds)
        SELECT key, COALESCE((value->>'contributed_seconds')::float8, 0),
               COALESCE((value->>'consumed_seconds')::float8, 0),
               LEAST(GREATEST(0, COALESCE((value->>'contributed_seconds')::float8, 0)),
                     GREATEST(0, COALESCE((value->>'free_seconds')::float8, 0))),
               COALESCE((value->>'granted_seconds')::float8, 0)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (org_id) DO NOTHING
        RETURNING org_id""",
    # Imported after gpu_credits, so the free part of each balance can be marked.
    "credit_grants": """
        WITH added AS (
            INSERT INTO ck.credit_grants (org_id, grant_type, period, seconds)
            SELECT value->>'org_id', value->>'grant_type', value->>'period',
                   COALESCE((value->>'seconds')::float8, 0)
            FROM jsonb_each(%s::jsonb)
            ON CONFLICT (org_id, grant_type, period) DO NOTHING
            RETURNING org_id, grant_type, period, seconds),
        marked AS (
            UPDATE ck.gpu_credits c
            SET contributed_seconds = c.contributed_seconds
                    + LEAST(a.seconds, GREATEST(0, c.contributed_seconds - c.free_seconds)) * (__RATIO__ - 1),
                free_seconds = c.free_seconds
                    + LEAST(a.seconds, GREATEST(0, c.contributed_seconds - c.free_seconds)) * __RATIO__
            FROM (SELECT org_id, SUM(seconds) AS seconds FROM added GROUP BY org_id) a
            WHERE a.org_id = c.org_id AND c.org_id = ANY(%s)),
        dated AS (
            INSERT INTO ck.usage_daily (day, kind, org_id, seconds, events)
            SELECT to_date(period, 'YYYY-MM'), 'monthly', org_id, seconds, 1
            FROM added WHERE grant_type = 'monthly' AND period ~ '^\\d{4}-\\d{2}$'
            ON CONFLICT (day, kind, org_id) DO NOTHING)
        SELECT 1 FROM added""",
}


class MigrationConflict(RuntimeError):
    """Rows in the file clash with a database constraint. Carries names only, never row values."""

    def __init__(self, key: str, error: psycopg2.IntegrityError):
        diag = error.diag
        table = f"ck.{diag.table_name}" if diag.table_name else "unknown"
        constraint = diag.constraint_name or (f"not-null on {diag.column_name}" if diag.column_name else "unknown")
        super().__init__(f"Legacy key {key!r} conflicts with table {table}, constraint {constraint}")


def _log_counts(key: str, table: str, total: int, inserted: int, orphaned: int = 0) -> None:
    logger.info(
        f"{key} -> {table}: {total} in file, {inserted} inserted, {total - inserted - orphaned} already existed"
    )
    if orphaned:
        logger.warning(f"{key} -> {table}: {orphaned} not inserted because their org does not exist")


# Memberships the org_members copy leaves out.
_ORPHAN_COUNT = """SELECT count(*) FROM jsonb_array_elements(%s::jsonb) AS m
    WHERE NOT EXISTS (SELECT 1 FROM ck.orgs o WHERE o.org_id = m->>'org_id')"""


# Format detection: pre-019 JSON exports never wrote "granted_seconds" or
# "free_seconds" into gpu_credits rows. If any row already carries either key,
# treat the export as post-019 (new format) and do not multiply free credits.
_import_credit_is_legacy = True


def _detect_credit_format(credits_blob: object) -> bool:
    if not isinstance(credits_blob, dict):
        return True
    for row in credits_blob.values():
        if isinstance(row, dict) and ("granted_seconds" in row or "free_seconds" in row):
            return False
    return True


def _credit_import_ratio() -> float:
    import math

    if not _import_credit_is_legacy:
        return 1.0
    raw = os.environ.get("CK_CREDIT_RATIO", "2.0").strip()
    try:
        value = float(raw) if raw else 2.0
    except ValueError:
        value = 2.0
    if not math.isfinite(value) or value <= 0:
        return 1.0
    return value


# Balances the last gpu_credits copy added without their free part. Only these
# are marked from grants: other rows already say how much is free.
_unmarked_orgs: list[str] = []


def _copy_into_table(key: str, value: object, cur=None) -> bool:
    """Merge a blob into its table. Returns True if rows were inserted.

    The single statement is atomic: a constraint violation inserts nothing.
    """
    global _import_credit_is_legacy
    if cur is None:
        with get_pg_conn() as conn:
            if conn is None:  # in-memory test storage has no tables
                return False
            return _copy_into_table(key, value, conn.cursor())
    if key == "gpu_credits":
        _unmarked_orgs.clear()
        _import_credit_is_legacy = _detect_credit_format(value)
    payload = json.dumps(value)
    orphaned = 0
    if key == "org_members":
        cur.execute(_ORPHAN_COUNT, (payload,))
        (orphaned,) = cur.fetchone()
    if key == "credit_grants":
        ratio = _credit_import_ratio()
        sql = _TABLE_COPIES[key].replace("__RATIO__", str(ratio))
        cur.execute(sql, (payload, _unmarked_orgs))
    else:
        cur.execute(_TABLE_COPIES[key], (payload,))
    inserted = cur.rowcount
    if key == "gpu_credits":
        _unmarked_orgs.extend(org_id for (org_id,) in cur.fetchall() if "free_seconds" not in value[org_id])
    if key == "clip_retention_policy":
        total = 1
    elif key == "ip_allowlists":
        total = sum(len(cidrs) for cidrs in value.values())
    else:
        total = len(value)
    _log_counts(key, re.search(r"INSERT INTO (\S+)", _TABLE_COPIES[key]).group(1), total, inserted, orphaned)
    return inserted > 0


def _is_job_record(entry: object) -> bool:
    """Whether startup can restore this job history entry."""
    return (
        isinstance(entry, dict)
        and all(isinstance(entry.get(field), str) for field in ("id", "clip_name"))
        and entry.get("job_type") in ({t.value for t in JobType} | LEGACY_JOB_TYPES)
        and entry.get("status") in [s.value for s in JobStatus]
    )


def _clean(key: str, value: object) -> object:
    """Drop data the application cannot read.

    Returns _MALFORMED if the whole value has the wrong shape. Keys without a
    known shape are returned unchanged.
    """
    if key in ("org_members", "job_history"):
        expected: type = list
    elif key == "invite_tokens" or key in _TABLE_COPIES:
        expected = dict
    else:
        return value
    if not isinstance(value, expected):
        logger.warning(f"Skipping malformed legacy key {key!r}: expected {expected.__name__}")
        return _MALFORMED

    if key == "job_history":
        cleaned: object = [entry for entry in value if _is_job_record(entry)]
    elif key == "org_members":
        cleaned = [entry for entry in value if isinstance(entry, dict)]
    elif key == "clip_retention_policy":  # one record, not a mapping of records
        cleaned = value
    else:
        entry_type = list if key == "ip_allowlists" else dict
        cleaned = {name: entry for name, entry in value.items() if isinstance(entry, entry_type)}
    if len(cleaned) != len(value):
        logger.warning(f"Skipping {len(value) - len(cleaned)} malformed entries in legacy key {key!r}")
    if key == "node_tokens":
        return _hash_node_tokens(cleaned)
    return cleaned


def _hash_node_tokens(value: dict) -> dict:
    """Re-key node tokens by hash so no raw token reaches the database."""
    return {
        hash_token(token): {**{k: v for k, v in entry.items() if k != "token"}, "token_preview": token[:PREVIEW_LENGTH]}
        for token, entry in value.items()
    }


def _table_has_rows(table: str) -> bool:
    with get_pg_conn() as conn:
        if conn is None:  # in-memory test storage has no tables
            return False
        cur = conn.cursor()
        cur.execute(f"SELECT 1 FROM {table} LIMIT 1")  # table names are constants here
        found = cur.fetchone() is not None
        cur.close()
        return found


def _has_data(storage: StorageBackend, key: str) -> bool:
    """Whether Postgres already holds anything for a key, as a setting or as rows."""
    if storage.has_setting(key):
        return True
    if key in _TABLE_COPIES:
        return _table_has_rows(_TABLE_COPIES[key].split()[2])
    return key in ("invite_tokens", "job_history") and _table_has_rows(f"ck.{key}")


def _merge_tables(values: dict) -> tuple[set[str], set[str]]:
    """Copy blobs into their tables. Returns (keys that added rows, keys Postgres rejected)."""
    merged: set[str] = set()
    rejected: set[str] = set()
    pending = [key for key, value in values.items() if key in _TABLE_COPIES and value]
    _unmarked_orgs.clear()
    # Balances and grants commit together: a rerun cannot tell which balances
    # still need their free part marked.
    together = "gpu_credits" in pending and "credit_grants" in pending
    with get_pg_conn() as conn:
        if conn is None:  # in-memory test storage has no tables
            return merged, rejected
        cur = conn.cursor()
        open_transaction = False
        for key in pending:
            if together and key == "gpu_credits":
                conn.autocommit = False
                open_transaction = True
            if open_transaction:
                cur.execute("SAVEPOINT table_copy")
            try:
                if _copy_into_table(key, values[key], cur):
                    merged.add(key)
            except psycopg2.IntegrityError as e:
                # "from None": the database message quotes row values.
                raise MigrationConflict(key, e) from None
            except psycopg2.DataError as e:
                if open_transaction:
                    cur.execute("ROLLBACK TO SAVEPOINT table_copy")
                _log_rejected(key, e)
                rejected.add(key)
        if open_transaction:
            conn.commit()
        cur.close()
    return merged, rejected


def _store(storage: StorageBackend, key: str, value: object) -> bool:
    """Add one key where Postgres has nothing for it. Returns True if stored."""
    if key == "invite_tokens":
        inserted = sum(storage.add_invite_token(token, data) for token, data in value.items())
        _log_counts(key, "ck.invite_tokens", len(value), inserted)
        return inserted > 0
    if key == "job_history":
        added = bool(value) and storage.add_job_history(value)
        _log_counts(key, "ck.job_history", len(value), len(value) if added else 0)
        return added
    return storage.add_setting(key, value)


def _log_rejected(key: str, error: Exception) -> None:
    # Bad values in the file. The message can quote them, so log the type only.
    logger.warning(f"Skipping legacy key {key!r}, Postgres rejected its data: {type(error).__name__}")


def _finish(claimed: str, path: str) -> str:
    """Keep the imported file as ``*.imported`` without replacing earlier ones."""
    target = f"{path}.imported"
    number = 1
    while os.path.exists(target):
        number += 1
        target = f"{path}.imported.{number}"
    os.rename(claimed, target)
    return target


def _release(claimed: str, path: str) -> None:
    """Give a claimed file its original name back so a later start retries it."""
    if not os.path.exists(path):
        os.rename(claimed, path)


def _import_file(claimed: str, path: str, storage: StorageBackend, report: dict) -> list[str]:
    try:
        with open(claimed, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError) as e:
        logger.error(f"Cannot read legacy state file {path}, leaving it in place: {type(e).__name__}")
        _release(claimed, path)
        return []

    # A file older than the database's last settings write is a leftover from a
    # deployment that has since run on Postgres. Read this before writing anything.
    last_write = storage.last_settings_write()
    stale = last_write is not None and os.path.getmtime(claimed) <= last_write

    order = list(_TABLE_COPIES)
    keys = sorted(state, key=lambda k: order.index(k) if k in order else len(order))
    values = {key: value for key in keys if (value := _clean(key, state[key])) is not _MALFORMED}
    if stale:
        # Merging would bring back rows deleted since, such as revoked node
        # tokens. Decided for every key before anything is written.
        held = [key for key in values if _has_data(storage, key)]
        if held:
            logger.warning(
                f"Legacy state file is older than the database's last write; not importing keys with data: {held}"
            )
            values = {key: value for key, value in values.items() if key not in held}
            report["held"] = held

    # All table copies come before any setting is written. A setting write makes
    # the file look stale to a retry, which must not lose a pending merge.
    merged, rejected = _merge_tables(values)
    imported: list[str] = []
    for key, value in values.items():
        if key in rejected:
            continue
        try:
            if _store(storage, key, value) or key in merged:
                imported.append(key)
        except psycopg2.IntegrityError as e:
            raise MigrationConflict(key, e) from None
        except psycopg2.DataError as e:
            _log_rejected(key, e)
    skipped = [key for key in keys if key not in imported]

    storage.add_setting(IMPORTED_MARKER, {"at": time.time()})
    report["backup"] = _finish(claimed, path)
    logger.info(f"Imported legacy state file into Postgres: imported={imported}, not imported={skipped}")
    return imported


class LegacyStateAlreadyImported(RuntimeError):
    """The legacy state import has already completed."""


def import_legacy_state(
    clips_dir: str,
    storage: StorageBackend,
    report: dict | None = None,
    *,
    force: bool = False,
) -> list[str]:
    """Import the legacy state file, if present. Returns the key names imported.

    The file is renamed before it is read so two concurrent runs cannot both
    import it. A completed import records ``IMPORTED_MARKER`` in ``ck.settings``;
    later runs raise ``LegacyStateAlreadyImported`` before touching the file
    unless ``force=True``, which skips that check and leaves any existing marker
    unchanged. A database error propagates and restores the name for a retry.
    An unreadable file also keeps its name. ``report``, if given, receives the
    renamed file (``backup``) and the keys a stale file left alone (``held``).
    """
    path = os.path.join(clips_dir, STATE_FILE)
    if not force and os.path.isfile(path) and storage.has_setting(IMPORTED_MARKER):
        raise LegacyStateAlreadyImported(
            f"Legacy state import already completed (setting {IMPORTED_MARKER!r} is set); "
            f"refusing to import {path}. Pass --force only if you intend to import again."
        )
    claimed = f"{path}.importing.{uuid.uuid4().hex}"
    try:
        os.rename(path, claimed)
    except FileNotFoundError:
        for orphan in glob.glob(f"{glob.escape(path)}.importing.*"):
            logger.warning(f"{orphan} is being imported, or an import was interrupted; see deploy/DEPLOY.md")
        return []
    try:
        return _import_file(claimed, path, storage, {} if report is None else report)
    except BaseException:
        _release(claimed, path)
        raise


class LegacyStateFound(RuntimeError):
    """The JSON state file has not been migrated into Postgres yet."""


MIGRATE_COMMAND = "python -m web.api.legacy_state_import"


def check_no_legacy_state(clips_dir: str) -> None:
    """Refuse to start while unmigrated (or half-migrated) JSON state exists."""
    path = os.path.join(clips_dir, STATE_FILE)
    leftovers = [path] if os.path.isfile(path) else []
    leftovers += sorted(glob.glob(f"{glob.escape(path)}.importing.*"))
    if leftovers:
        raise LegacyStateFound(
            "CorridorKey no longer supports the JSON storage backend and found "
            f"{', '.join(leftovers)}. Migrate it into Postgres before starting the API: "
            f"run `{MIGRATE_COMMAND}` (see 'Breaking change: Postgres-only storage' in deploy/DEPLOY.md)."
        )


def main(argv: list[str] | None = None) -> int:
    import argparse

    from .database import get_storage
    from .migrate import run_migrations

    parser = argparse.ArgumentParser(description="Migrate corridorkey_server_state.json into Postgres.")
    parser.add_argument("--clips-dir", default=os.environ.get("CK_CLIPS_DIR", ""), help="default: $CK_CLIPS_DIR")
    parser.add_argument(
        "--force",
        action="store_true",
        help=f"run even if the {IMPORTED_MARKER} marker is already set in Postgres",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    if not args.clips_dir:
        parser.error("--clips-dir or CK_CLIPS_DIR is required")
    path = os.path.join(args.clips_dir, STATE_FILE)
    orphans = glob.glob(f"{glob.escape(path)}.importing.*")
    if not os.path.isfile(path):
        if orphans:
            logger.error(f"Interrupted import left {', '.join(orphans)}; rename it back to {STATE_FILE} and rerun")
            return 1
        logger.info(f"No {STATE_FILE} in {args.clips_dir}; nothing to migrate")
        return 0
    if not run_migrations():
        logger.error("Database migrations failed; fix CK_MIGRATION_URL / CK_DATABASE_URL and rerun")
        return 1
    report: dict = {}
    try:
        imported = import_legacy_state(args.clips_dir, get_storage(), report, force=args.force)
    except LegacyStateAlreadyImported as e:
        logger.error(str(e))
        return 1
    except MigrationConflict as e:
        logger.error(
            f"{e}. Nothing from that key was imported and {path} is unchanged. Resolve the conflict and run "
            f"`{MIGRATE_COMMAND}` again (see 'Breaking change: Postgres-only storage' in deploy/DEPLOY.md)."
        )
        return 1
    if os.path.isfile(path):
        logger.error(f"{path} could not be read; it was left in place")
        return 1
    logger.info(f"Done: {len(imported)} key(s) imported. Delete the .imported file once you have checked the data.")
    if held := report.get("held"):
        logger.warning(
            f"NOT imported, because the file is older than the database's last write and Postgres already has "
            f"data for them: {', '.join(held)}. The database's version was kept. Only if you know the file is "
            f"newer: rename {report['backup']} back to {STATE_FILE}, `touch` it and run `{MIGRATE_COMMAND} --force` "
            "again. That also restores entries deleted from Postgres since the file was written."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
