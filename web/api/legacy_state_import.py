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

import json
import logging
import os

from .database import StorageBackend, get_pg_conn

logger = logging.getLogger(__name__)

STATE_FILE = "corridorkey_server_state.json"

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


def _copy_into_table(key: str, value: object) -> None:
    with get_pg_conn() as conn:
        if conn is None:  # in-memory test storage has no tables
            return
        cur = conn.cursor()
        cur.execute(_TABLE_COPIES[key], (json.dumps(value),))
        cur.close()


def _import_key(storage: StorageBackend, key: str, value: object) -> bool:
    """Import one top-level key. Returns True if anything new was stored."""
    if key == "invite_tokens":
        return any([storage.add_invite_token(token, data) for token, data in value.items()])
    if key == "job_history":
        return bool(value) and storage.add_job_history(value)
    if storage.has_setting(key):
        return False
    # Table first: if this is interrupted the key is still unset, so the next
    # start repeats the copy (which skips rows that already exist).
    if key in _TABLE_COPIES and value:
        _copy_into_table(key, value)
    return storage.add_setting(key, value)


def _rename(path: str) -> None:
    target = f"{path}.imported"
    number = 1
    while os.path.exists(target):
        number += 1
        target = f"{path}.imported.{number}"
    try:
        os.rename(path, target)
    except FileNotFoundError:
        pass  # another API instance sharing the clips dir renamed it first


def import_legacy_state(clips_dir: str, storage: StorageBackend) -> list[str]:
    """Import the legacy state file, if present. Returns the key names imported.

    A database error propagates and leaves the file in place for the next
    start. An unreadable file is also left in place, but does not stop startup.
    """
    path = os.path.join(clips_dir, STATE_FILE)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError) as e:
        logger.error(f"Cannot read legacy state file {path}, leaving it in place: {type(e).__name__}")
        return []

    order = list(_TABLE_COPIES)
    keys = sorted(state, key=lambda k: order.index(k) if k in order else len(order))
    imported = [key for key in keys if _import_key(storage, key, state[key])]
    skipped = [key for key in keys if key not in imported]
    _rename(path)
    logger.info(f"Imported legacy state file into Postgres: imported={imported}, already set or empty={skipped}")
    return imported
