"""One-time import of the old JSON state file into Postgres.

Releases that could run without a database kept server state in
``<clips_dir>/corridorkey_server_state.json``. On startup that file is copied
into Postgres and renamed to ``*.imported``. Data already in Postgres always
wins. Only key names are logged: values include tokens and webhook URLs.

Alembic revisions 004-012 copied the matching ``ck.settings`` blobs into their
own tables, but only once, when each revision ran. A file imported later needs
the same copy here or the application would never see that data.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import uuid

import psycopg2

from backend.job_queue import JobStatus, JobType

from .database import StorageBackend, get_pg_conn

logger = logging.getLogger(__name__)

STATE_FILE = "corridorkey_server_state.json"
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
        INSERT INTO ck.orgs (org_id, name, owner_id, personal, created_at)
        SELECT key, COALESCE(value->>'name', ''), COALESCE(value->>'owner_id', ''),
               COALESCE((value->>'personal')::boolean, FALSE), COALESCE((value->>'created_at')::float8, 0)
        FROM jsonb_each(%s::jsonb)
        ORDER BY COALESCE((value->>'created_at')::float8, 0)
        ON CONFLICT DO NOTHING""",
    "org_members": """
        INSERT INTO ck.org_members (org_id, user_id, role, joined_at)
        SELECT m->>'org_id', m->>'user_id', COALESCE(m->>'role', 'member'),
               COALESCE((m->>'joined_at')::float8, 0)
        FROM jsonb_array_elements(%s::jsonb) AS m
        WHERE EXISTS (SELECT 1 FROM ck.orgs o WHERE o.org_id = m->>'org_id')
        ON CONFLICT DO NOTHING""",
    "node_tokens": """
        INSERT INTO ck.node_tokens
            (token, org_id, label, created_by, created_at, last_used_at, node_id, revoked)
        SELECT key, COALESCE(value->>'org_id', ''), COALESCE(value->>'label', ''),
               COALESCE(value->>'created_by', ''), COALESCE((value->>'created_at')::float8, 0),
               COALESCE((value->>'last_used_at')::float8, 0), NULLIF(value->>'node_id', ''),
               COALESCE((value->>'revoked')::boolean, FALSE)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (token) DO NOTHING""",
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
        ON CONFLICT DO NOTHING""",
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
        INSERT INTO ck.gpu_credits (org_id, contributed_seconds, consumed_seconds)
        SELECT key, COALESCE((value->>'contributed_seconds')::float8, 0),
               COALESCE((value->>'consumed_seconds')::float8, 0)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT (org_id) DO NOTHING""",
    "credit_grants": """
        INSERT INTO ck.credit_grants (org_id, grant_type, period, seconds)
        SELECT value->>'org_id', value->>'grant_type', value->>'period',
               COALESCE((value->>'seconds')::float8, 0)
        FROM jsonb_each(%s::jsonb)
        ON CONFLICT DO NOTHING""",
}


def _copy_into_table(key: str, value: object) -> bool:
    """Merge a blob into its table. Returns True if rows were inserted."""
    with get_pg_conn() as conn:
        if conn is None:  # in-memory test storage has no tables
            return False
        cur = conn.cursor()
        cur.execute(_TABLE_COPIES[key], (json.dumps(value),))
        inserted = cur.rowcount > 0
        cur.close()
        return inserted


def _is_job_record(entry: object) -> bool:
    """Whether startup can restore this job history entry."""
    return (
        isinstance(entry, dict)
        and all(isinstance(entry.get(field), str) for field in ("id", "clip_name"))
        and entry.get("job_type") in [t.value for t in JobType]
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
    return cleaned


def _import_key(storage: StorageBackend, key: str, value: object) -> bool:
    """Import one top-level key. Returns True if anything new was stored."""
    if key == "invite_tokens":
        return any([storage.add_invite_token(token, data) for token, data in value.items()])
    if key == "job_history":
        return bool(value) and storage.add_job_history(value)
    # The table merge runs even when the setting exists: the table may have been
    # filled from an older copy of the blob. Existing rows are never changed.
    # It runs first so an interrupted import is completed on the next start.
    copied = key in _TABLE_COPIES and bool(value) and _copy_into_table(key, value)
    added = storage.add_setting(key, value)
    return copied or added


def _finish(claimed: str, path: str) -> None:
    """Keep the imported file as ``*.imported`` without replacing earlier ones."""
    target = f"{path}.imported"
    number = 1
    while os.path.exists(target):
        number += 1
        target = f"{path}.imported.{number}"
    os.rename(claimed, target)


def _release(claimed: str, path: str) -> None:
    """Give a claimed file its original name back so a later start retries it."""
    if not os.path.exists(path):
        os.rename(claimed, path)


def _import_file(claimed: str, path: str, storage: StorageBackend) -> list[str]:
    try:
        with open(claimed, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError) as e:
        logger.error(f"Cannot read legacy state file {path}, leaving it in place: {type(e).__name__}")
        _release(claimed, path)
        return []

    order = list(_TABLE_COPIES)
    keys = sorted(state, key=lambda k: order.index(k) if k in order else len(order))
    imported: list[str] = []
    skipped: list[str] = []
    for key in keys:
        value = _clean(key, state[key])
        if value is _MALFORMED:
            skipped.append(key)
            continue
        try:
            (imported if _import_key(storage, key, value) else skipped).append(key)
        except (psycopg2.DataError, psycopg2.IntegrityError) as e:
            # Bad values in the file. The message can quote them, so log the type only.
            logger.warning(f"Skipping legacy key {key!r}, Postgres rejected its data: {type(e).__name__}")
            skipped.append(key)

    _finish(claimed, path)
    logger.info(f"Imported legacy state file into Postgres: imported={imported}, not imported={skipped}")
    return imported


def import_legacy_state(clips_dir: str, storage: StorageBackend) -> list[str]:
    """Import the legacy state file, if present. Returns the key names imported.

    The file is renamed before it is read so only one API instance imports it.
    A database error propagates and restores the name for the next start. An
    unreadable file also keeps its name, but does not stop startup.
    """
    path = os.path.join(clips_dir, STATE_FILE)
    claimed = f"{path}.importing.{uuid.uuid4().hex}"
    try:
        os.rename(path, claimed)
    except FileNotFoundError:
        for orphan in glob.glob(f"{glob.escape(path)}.importing.*"):
            logger.warning(f"{orphan} is being imported, or an import was interrupted; see deploy/DEPLOY.md")
        return []
    try:
        return _import_file(claimed, path, storage)
    except BaseException:
        _release(claimed, path)
        raise
