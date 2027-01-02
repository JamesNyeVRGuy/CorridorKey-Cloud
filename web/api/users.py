"""User management and approval workflow (CRKY-2).

Tracks users and provides tier management. When a user signs up via the
invite flow they're recorded with tier=pending. Admins approve (promoting
to member) or reject users through the API.

Tier updates are written to both:
1. ck.users (per-row table) — for listing/querying from the admin UI
2. Supabase auth.users.raw_app_meta_data — so the JWT reflects the new tier

Historical note: records used to live as a single JSON blob in
ck.settings['users']. Multiple web containers doing read-modify-write on
that one row raced and clobbered each other, silently losing signups
(CRKY fix 2026-04). The per-row table makes every mutation a single
atomic statement, eliminating the race. On first use, `_ensure_migrated`
copies any legacy blob into ck.users and backfills missing users from
auth.users so nothing is lost.

A storage backend other than Postgres (the in-memory one used by tests)
gets the single-process blob layout instead.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class UserRecord:
    """Local user record for tracking and approval."""

    user_id: str
    email: str
    tier: str = "pending"
    name: str = ""
    company: str = ""
    role: str = ""
    use_case: str = ""
    signed_up_at: float = 0.0
    approved_at: float = 0.0
    approved_by: str = ""
    banned_at: float = 0.0
    banned_by: str = ""
    ban_reason: str = ""
    # Access tokens issued at or before this are refused, except kept_session_id's.
    tokens_valid_after: float = 0.0
    kept_session_id: str = ""

    @property
    def banned(self) -> bool:
        return bool(self.banned_at and self.banned_at > 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "email": self.email,
            "tier": self.tier,
            "name": self.name,
            "company": self.company,
            "role": self.role,
            "use_case": self.use_case,
            "signed_up_at": self.signed_up_at,
            "approved_at": self.approved_at,
            "approved_by": self.approved_by,
            "banned": self.banned,
            "banned_at": self.banned_at,
            "banned_by": self.banned_by,
            "ban_reason": self.ban_reason,
        }


_BASE_COLS = "user_id, email, tier, name, company, role, use_case, signed_up_at, approved_at, approved_by"
_COLS = _BASE_COLS + ", banned_at, banned_by, ban_reason, tokens_valid_after, kept_session_id"

_STATUSES = ("all", "pending", "active", "banned")
_BANNED_SQL = "(banned_at IS NOT NULL AND banned_at > 0)"
LEGACY_REJECTED_REASON = "Rejected in legacy approval queue"

# GoTrue has no "forever" ban; its own ban_duration API takes a duration too.
# 100 years matches what Supabase Studio's "ban forever" writes.
_GOTRUE_BAN_INTERVAL = "100 years"
_GOTRUE_BAN_SET = f"CASE WHEN %s THEN now() + interval '{_GOTRUE_BAN_INTERVAL}' ELSE NULL END"


def _gotrue_has_banned_until(cur) -> bool:
    """True when auth.users exists and has GoTrue's banned_until column."""
    cur.execute(
        """SELECT 1 FROM information_schema.columns
           WHERE table_schema = 'auth' AND table_name = 'users' AND column_name = 'banned_until'"""
    )
    return cur.fetchone() is not None


def _mirror_gotrue_ban(cur, user_ids: list[str], banned: bool) -> int:
    """Set (or clear) auth.users.banned_until so GoTrue refuses sign-in and token refresh.

    Skipped when the database has no GoTrue schema. Returns the rows updated.
    """
    if not user_ids or not _gotrue_has_banned_until(cur):
        return 0
    cur.execute(
        f"UPDATE auth.users SET banned_until = {_GOTRUE_BAN_SET} WHERE id::text = ANY(%s)",
        (banned, list(user_ids)),
    )
    return cur.rowcount


LEGACY_BLOB_KEY = "users_legacy_approvals"
MIGRATION_MARKER_KEY = "auth_v2_migrated"


def _record_from_dict(data: dict[str, Any]) -> UserRecord:
    """Build a record from a blob dict, ignoring derived/unknown keys such as ``banned``."""
    known = UserRecord.__dataclass_fields__
    return UserRecord(**{k: v for k, v in data.items() if k in known})


def _row_to_record(row: tuple) -> UserRecord:
    return UserRecord(
        user_id=row[0],
        email=row[1],
        tier=row[2],
        name=row[3] or "",
        company=row[4] or "",
        role=row[5] or "",
        use_case=row[6] or "",
        signed_up_at=float(row[7] or 0),
        approved_at=float(row[8] or 0),
        approved_by=row[9] or "",
        banned_at=float(row[10] or 0),
        banned_by=row[11] or "",
        ban_reason=row[12] or "",
        tokens_valid_after=float(row[13] or 0),
        kept_session_id=row[14] or "",
    )


class UserStore:
    """Manages user records. Prefers ck.users when Postgres is available."""

    def __init__(self):
        from .database import PostgresBackend, get_storage

        self._storage = get_storage()
        self._use_pg = isinstance(self._storage, PostgresBackend)
        self._migrated = False
        self._blob_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Migration
    # ------------------------------------------------------------------

    def _ensure_migrated(self) -> None:
        """Lazily run the one-time blob → table migration and auth.users backfill.

        Idempotent: safe to run on every container start. ON CONFLICT DO
        NOTHING guards against duplicate inserts if multiple containers
        race the first call.
        """
        if self._migrated or not self._use_pg:
            return
        from .database import get_pg_conn

        try:
            with get_pg_conn() as conn:
                if conn is None:
                    return
                cur = conn.cursor()

                # DDL (ck.users, ban columns, ck.legacy_user_approvals) lives in
                # alembic revision 015 and runs as CK_MIGRATION_URL. This
                # method only does DML, so it works with a non-owner role and
                # takes no ACCESS EXCLUSIVE locks.
                cur.execute(
                    """SELECT
                         (SELECT COUNT(*) FROM information_schema.columns
                            WHERE table_schema = 'ck' AND table_name = 'users'
                              AND column_name IN ('banned_at', 'banned_by', 'ban_reason')),
                         (SELECT COUNT(*) FROM information_schema.tables
                            WHERE table_schema = 'ck' AND table_name = 'legacy_user_approvals')"""
                )
                n_cols, n_tables = cur.fetchone() or (0, 0)
                if n_cols < 3 or n_tables < 1:
                    logger.error(
                        "ck.users is missing the auth v2 schema (alembic revision 015). "
                        "Run migrations with CK_MIGRATION_URL; user migration skipped."
                    )
                    cur.close()
                    return

                # One replica at a time. This must be a session lock taken before
                # the transaction: inside REPEATABLE READ, waiting for the lock
                # would already fix the snapshot, so the waiter would still see
                # the old rows and fail with a serialization error.
                lock_key = "ck:user-store-migration:v2"
                cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (lock_key,))

                # Keep the snapshot and completion marker atomic. This pooled
                # connection normally runs in autocommit mode, so switch to a
                # real transaction before selecting the isolation level.
                try:
                    conn.autocommit = False
                    conn.set_session(isolation_level="REPEATABLE READ")
                    # The legacy approval migration (snapshot + rejected -> banned)
                    # runs exactly once, tracked by a marker in ck.settings.
                    cur.execute("SELECT 1 FROM ck.settings WHERE key = %s", (MIGRATION_MARKER_KEY,))
                    legacy_pending = cur.fetchone() is None

                    # Load the legacy blob. Records may be keyed by UUID (post
                    # CRKY-61) or by email (pre CRKY-61, where set_tier could
                    # only write the blob — the auth.users mirror failed
                    # because email can't cast to uuid). We have to check both
                    # when merging, otherwise pre-CRKY-61 approvals show up as
                    # pending and users get locked out.
                    cur.execute("SELECT value FROM ck.settings WHERE key = 'users'")
                    row = cur.fetchone()
                    blob: dict = {}
                    if row and row[0]:
                        blob = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    blob_by_email: dict = {}
                    for rec in blob.values():
                        if isinstance(rec, dict) and rec.get("email"):
                            blob_by_email[rec["email"]] = rec

                    # Single-pass upsert: for every auth.users row, merge any
                    # blob data we have for it (by UUID or email) and write it
                    # into ck.users. ON CONFLICT DO UPDATE promotes rows the
                    # previous migration left stuck at 'pending' to their real
                    # tier from the blob.
                    cur.execute("""
                        SELECT id::text, email, raw_app_meta_data, raw_user_meta_data, created_at
                        FROM auth.users
                        WHERE email IS NOT NULL
                    """)
                    auth_rows = cur.fetchall()

                    # Legacy 'rejected' is never written back to ck.users: it is
                    # read as 'pending' here and handled once (below) as a ban.
                    # Otherwise a stale blob / app_meta tier would undo an admin
                    # unban on every restart.
                    rejected_uids: set[str] = set()
                    new_v2_uids: set[str] = set()
                    for uuid, _email, app_meta, _user_meta, _created in auth_rows:
                        if (app_meta or {}).get("auth_v2_signup") is True:
                            new_v2_uids.add(uuid)
                        rec = blob.get(uuid) or blob_by_email.get(_email) or {}
                        if (rec.get("tier") or (app_meta or {}).get("tier")) == "rejected":
                            rejected_uids.add(uuid)

                    # Step 0: preserve the legacy approval state before anything
                    # below changes a row. First snapshot wins.
                    # Older pre-fix v2 signups lack auth_v2_signup metadata and
                    # cannot be distinguished from legacy pending rows on retry.
                    fresh_rejected: set[str] = set()
                    if legacy_pending:
                        fresh_rejected |= self._snapshot_legacy(cur, rejected_uids, new_v2_uids)

                    for uuid, email, app_meta, user_meta, created_at in auth_rows:
                        app_meta = app_meta or {}
                        user_meta = user_meta or {}
                        rec = blob.get(uuid) or blob_by_email.get(email) or {}
                        tier = rec.get("tier") or app_meta.get("tier") or "pending"
                        if tier == "rejected":
                            tier = "pending"
                        name = rec.get("name") or user_meta.get("name") or ""
                        signed_up_ts = float(rec.get("signed_up_at") or 0)
                        if signed_up_ts == 0 and created_at is not None:
                            signed_up_ts = created_at.timestamp()
                        cur.execute(
                            f"""INSERT INTO ck.users ({_BASE_COLS})
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                ON CONFLICT (user_id) DO UPDATE SET
                                    email = EXCLUDED.email,
                                    tier = CASE
                                        WHEN ck.users.tier = 'pending' AND EXCLUDED.tier != 'pending'
                                            THEN EXCLUDED.tier
                                        ELSE ck.users.tier
                                    END,
                                    name = CASE
                                        WHEN ck.users.name = '' AND EXCLUDED.name != ''
                                            THEN EXCLUDED.name
                                        ELSE ck.users.name
                                    END,
                                    company = CASE
                                        WHEN ck.users.company = '' AND EXCLUDED.company != ''
                                            THEN EXCLUDED.company
                                        ELSE ck.users.company
                                    END,
                                    role = CASE
                                        WHEN ck.users.role = '' AND EXCLUDED.role != ''
                                            THEN EXCLUDED.role
                                        ELSE ck.users.role
                                    END,
                                    use_case = CASE
                                        WHEN ck.users.use_case = '' AND EXCLUDED.use_case != ''
                                            THEN EXCLUDED.use_case
                                        ELSE ck.users.use_case
                                    END,
                                    approved_at = GREATEST(ck.users.approved_at, EXCLUDED.approved_at),
                                    approved_by = CASE
                                        WHEN ck.users.approved_by = '' AND EXCLUDED.approved_by != ''
                                            THEN EXCLUDED.approved_by
                                        ELSE ck.users.approved_by
                                    END
                            """,
                            (
                                uuid,
                                email,
                                tier,
                                name,
                                rec.get("company") or "",
                                rec.get("role") or "",
                                rec.get("use_case") or "",
                                signed_up_ts,
                                float(rec.get("approved_at") or 0),
                                rec.get("approved_by") or "",
                            ),
                        )

                    # Drop orphan rows: any ck.users row whose user_id is not
                    # a live auth.users id is stale. This catches:
                    #   - email-keyed rows from the pre-CRKY-61 migration pass
                    #     (user_id='foo@example.com')
                    #   - rows pointing at a UUID that was deleted and re-issued
                    #     in Supabase (account delete + re-signup, manual
                    #     cleanup, Supabase rebuild), which leaves the old
                    #     UUID row behind with its last-known tier
                    # Both surface the same symptom: the same person appears
                    # twice in the admin users list, once live and once stale,
                    # and approving the stale row 400s with "User is already
                    # member, not pending".
                    #
                    # Guard against running with an empty auth.users (which
                    # would wipe every user). The auth.users query above
                    # returned rows into the migration loop, so auth_count
                    # should be > 0 here, but double-check to stay safe.
                    cur.execute("SELECT COUNT(*) FROM auth.users WHERE email IS NOT NULL")
                    auth_count = (cur.fetchone() or (0,))[0]
                    if auth_count > 0:
                        cur.execute("""
                            DELETE FROM ck.users
                            WHERE user_id NOT IN (
                                SELECT id::text FROM auth.users WHERE email IS NOT NULL
                            )
                        """)
                        if cur.rowcount:
                            logger.info(f"Removed {cur.rowcount} orphan ck.users rows with no matching auth.users id")

                    # Recover users whose tier was lost from both the blob
                    # and auth.users. If they own a personal org, they were
                    # previously approved (ensure_personal_org only runs
                    # during approve_user), so promote them back to 'member'.
                    # This rescues users hit by the combined blob race +
                    # NULL raw_app_meta_data bug in _update_supabase_tier.
                    cur.execute("SELECT value FROM ck.settings WHERE key = 'orgs'")
                    row = cur.fetchone()
                    orgs_blob = {}
                    if row and row[0]:
                        orgs_blob = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    approved_owners: set[str] = {
                        org["owner_id"]
                        for org in orgs_blob.values()
                        if isinstance(org, dict) and org.get("personal") and org.get("owner_id")
                    }
                    if approved_owners:
                        cur.execute(
                            "UPDATE ck.users SET tier = 'member' WHERE tier = 'pending' AND user_id = ANY(%s)",
                            (list(approved_owners),),
                        )
                        if cur.rowcount:
                            logger.info(f"Recovered {cur.rowcount} users from pending via personal-org ownership")

                    if legacy_pending:
                        # Second pass catches users that only existed in the blob /
                        # auth.users (rows created by the upsert above).
                        fresh_rejected |= self._snapshot_legacy(cur, rejected_uids, new_v2_uids)
                        if fresh_rejected:
                            cur.execute(
                                """UPDATE ck.users
                                   SET banned_at = %s, banned_by = 'migration', ban_reason = %s, tier = 'pending'
                                   WHERE user_id = ANY(%s) AND (banned_at IS NULL OR banned_at = 0)
                                   RETURNING user_id""",
                                (time.time(), LEGACY_REJECTED_REASON, list(fresh_rejected)),
                            )
                            banned_ids = [r[0] for r in cur.fetchall()]
                            if banned_ids:
                                _mirror_gotrue_ban(cur, banned_ids, True)
                                logger.info(f"Migrated {len(banned_ids)} rejected users to banned")

                    # A row left at tier 'rejected' (written by an older build)
                    # goes back to pending without a ban: an admin may have
                    # unbanned it already. Never matches after the first boot.
                    cur.execute("UPDATE ck.users SET tier = 'pending' WHERE tier = 'rejected' RETURNING user_id")
                    reset_ids = [r[0] for r in cur.fetchall()]
                    mirror_ids = reset_ids + (list(fresh_rejected) if legacy_pending else [])
                    if mirror_ids:
                        cur.execute(
                            "UPDATE auth.users "
                            "SET raw_app_meta_data = COALESCE(raw_app_meta_data, '{}'::jsonb) "
                            '|| \'{"tier": "pending"}\'::jsonb '
                            "WHERE id::text = ANY(%s) AND raw_app_meta_data->>'tier' = 'rejected'",
                            (mirror_ids,),
                        )

                    if legacy_pending:
                        cur.execute(
                            "INSERT INTO ck.settings (key, value) VALUES (%s, %s::jsonb) ON CONFLICT (key) DO NOTHING",
                            (MIGRATION_MARKER_KEY, json.dumps({"at": time.time()})),
                        )

                    conn.commit()
                finally:
                    try:
                        conn.rollback()
                        conn.set_session(isolation_level="DEFAULT")
                        conn.autocommit = True
                    finally:
                        try:
                            cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (lock_key,))
                        finally:
                            cur.close()
            self._migrated = True
            logger.info("ck.users migration/backfill complete")
        except Exception as e:
            logger.warning(f"ck.users migration failed: {e}", exc_info=True)

    @staticmethod
    def _snapshot_legacy(cur, rejected_uids: set[str], new_v2_uids: set[str] | None = None) -> set[str]:
        """Snapshot legacy approval state into ck.legacy_user_approvals (first wins).

        Returns the user ids inserted by this call whose legacy tier was
        'rejected'. A still-pending row that the blob / app_meta marks
        rejected is recorded as 'rejected'. Never touches ck.users.
        """
        cur.execute(
            """INSERT INTO ck.legacy_user_approvals
                   (user_id, email, legacy_tier, signed_up_at, approved_at, approved_by, migrated_at)
               SELECT user_id, email,
                      CASE WHEN tier = 'pending' AND user_id = ANY(%s) THEN 'rejected' ELSE tier END,
                      signed_up_at, approved_at, approved_by, %s
               FROM ck.users
               WHERE (approved_at > 0 OR approved_by != '' OR tier IN ('pending', 'rejected'))
                 AND NOT (user_id = ANY(%s))
               ON CONFLICT (user_id) DO NOTHING
               RETURNING user_id, legacy_tier""",
            (list(rejected_uids), time.time(), list(new_v2_uids or set())),
        )
        return {uid for uid, legacy_tier in cur.fetchall() if legacy_tier == "rejected"}

    # ------------------------------------------------------------------
    # Blob layout (non-Postgres storage backends, i.e. tests)
    # ------------------------------------------------------------------

    def _blob_snapshot_legacy(self, users: dict[str, dict]) -> None:
        """Blob twin of ck.legacy_user_approvals: first snapshot per user wins."""
        snap = self._storage.get_setting(LEGACY_BLOB_KEY, {}) or {}
        added = False
        for uid, rec in users.items():
            if uid in snap or not isinstance(rec, dict):
                continue
            if rec.get("auth_v2_signup"):
                continue
            if rec.get("approved_at") or rec.get("approved_by") or rec.get("tier") in ("pending", "rejected"):
                snap[uid] = {
                    "user_id": uid,
                    "email": rec.get("email"),
                    "legacy_tier": rec.get("tier"),
                    "signed_up_at": rec.get("signed_up_at") or 0.0,
                    "approved_at": rec.get("approved_at") or 0.0,
                    "approved_by": rec.get("approved_by") or "",
                    "migrated_at": time.time(),
                }
                added = True
        if added:
            self._storage.set_setting(LEGACY_BLOB_KEY, snap)

    def get_legacy_approval(self, user_id: str) -> dict[str, Any] | None:
        """Read-only: the legacy approval snapshot for a user, or None."""
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(
                        """SELECT user_id, email, legacy_tier, signed_up_at, approved_at, approved_by, migrated_at
                           FROM ck.legacy_user_approvals WHERE user_id = %s""",
                        (user_id,),
                    )
                    row = cur.fetchone()
                    cur.close()
                    if row is None:
                        return None
                    keys = (
                        "user_id",
                        "email",
                        "legacy_tier",
                        "signed_up_at",
                        "approved_at",
                        "approved_by",
                        "migrated_at",
                    )
                    return dict(zip(keys, row, strict=True))
        self._blob_load()
        return (self._storage.get_setting(LEGACY_BLOB_KEY, {}) or {}).get(user_id)

    def _blob_load(self) -> dict[str, dict]:
        users = self._storage.get_setting("users", {})
        # Same one-shot legacy migration as the Postgres path: snapshot, then
        # rejected -> banned + pending. Never repeated, so it cannot keep
        # snapshotting new accounts or re-ban an admin-unbanned user.
        if self._storage.get_setting(MIGRATION_MARKER_KEY, None):
            return users
        self._blob_snapshot_legacy(users)
        for rec in users.values():
            if isinstance(rec, dict) and rec.get("tier") == "rejected":
                rec["tier"] = "pending"
                rec["banned_at"] = rec.get("banned_at") or time.time()
                rec["banned_by"] = rec.get("banned_by") or "migration"
                rec["ban_reason"] = rec.get("ban_reason") or LEGACY_REJECTED_REASON
        self._storage.set_setting("users", users)
        self._storage.set_setting(MIGRATION_MARKER_KEY, {"at": time.time()})
        return users

    def _blob_save(self, users: dict[str, dict]) -> None:
        self._storage.set_setting("users", users)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def record_signup(
        self,
        user_id: str,
        email: str,
        name: str = "",
        company: str = "",
        role: str = "",
        use_case: str = "",
    ) -> UserRecord:
        """Record a new user signup. Idempotent: returns existing record if present."""
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(
                        f"""INSERT INTO ck.users ({_BASE_COLS})
                            VALUES (%s, %s, 'pending', %s, %s, %s, %s, %s, 0, '')
                            ON CONFLICT (user_id) DO NOTHING
                            RETURNING {_COLS}""",
                        (user_id, email, name, company, role, use_case, time.time()),
                    )
                    row = cur.fetchone()
                    if row is None:
                        cur.execute(f"SELECT {_COLS} FROM ck.users WHERE user_id = %s", (user_id,))
                        row = cur.fetchone()
                    cur.close()
                    if row is not None:
                        return _row_to_record(row)

        # Blob fallback
        users = self._blob_load()
        if user_id in users:
            return _record_from_dict(users[user_id])
        record = UserRecord(
            user_id=user_id,
            email=email,
            tier="pending",
            name=name,
            company=company,
            role=role,
            use_case=use_case,
            signed_up_at=time.time(),
        )
        users[user_id] = record.to_dict()
        users[user_id]["auth_v2_signup"] = True
        self._blob_save(users)
        return record

    def get_user(self, user_id: str) -> UserRecord | None:
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(f"SELECT {_COLS} FROM ck.users WHERE user_id = %s", (user_id,))
                    row = cur.fetchone()
                    cur.close()
                    return _row_to_record(row) if row else None
        data = self._blob_load().get(user_id)
        return _record_from_dict(data) if data else None

    def get_user_by_email(self, email: str) -> UserRecord | None:
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(f"SELECT {_COLS} FROM ck.users WHERE lower(email) = lower(%s) LIMIT 1", (email,))
                    row = cur.fetchone()
                    cur.close()
                    return _row_to_record(row) if row else None
        for data in self._blob_load().values():
            if str(data.get("email", "")).lower() == email.lower():
                return _record_from_dict(data)
        return None

    def link_uuid(self, email: str, real_uuid: str) -> UserRecord | None:
        """Re-key an email-based signup record to the real Supabase UUID (CRKY-61).

        Called on first authenticated request to fix the signup-time
        mismatch where user_id was set to the email address.
        """
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    # Real UUID already present — nothing to do.
                    cur.execute(f"SELECT {_COLS} FROM ck.users WHERE user_id = %s", (real_uuid,))
                    row = cur.fetchone()
                    if row:
                        cur.close()
                        return _row_to_record(row)
                    # Re-key the email row if it exists.
                    cur.execute(
                        f"""UPDATE ck.users SET user_id = %s
                            WHERE user_id = %s
                            RETURNING {_COLS}""",
                        (real_uuid, email),
                    )
                    row = cur.fetchone()
                    cur.close()
                    return _row_to_record(row) if row else None

        users = self._blob_load()
        if real_uuid in users:
            return _record_from_dict(users[real_uuid])
        email_record = users.get(email)
        if not email_record:
            return None
        del users[email]
        email_record["user_id"] = real_uuid
        users[real_uuid] = email_record
        self._blob_save(users)
        return _record_from_dict(email_record)

    def list_users(
        self,
        tier_filter: str | None = None,
        *,
        q: str | None = None,
        status: str | None = None,
        since: float | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[UserRecord]:
        """List users with optional tier filter, text search, and pagination.

        ``q`` is a case-insensitive substring match against email, name, and
        company. ``status`` is one of all/pending/active/banned (banned users
        are excluded from pending and active; ``pending`` is "email not
        confirmed yet"). ``since`` keeps users who signed up at or after that
        epoch. ``limit`` and ``offset`` control pagination and are pushed
        into the SQL query on the Postgres path. Pass ``limit=None`` for
        "no limit" (retained so existing internal callers that want every
        row don't break).
        """
        self._ensure_migrated()
        where, params = self._build_where(tier_filter, q, status, since)

        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    sql = f"SELECT {_COLS} FROM ck.users{where} ORDER BY signed_up_at DESC"
                    if limit is not None:
                        sql += " LIMIT %s OFFSET %s"
                        params = (*params, int(limit), int(offset))
                    cur.execute(sql, params)
                    rows = cur.fetchall()
                    cur.close()
                    return [_row_to_record(r) for r in rows]

        records = [_record_from_dict(v) for v in self._blob_load().values()]
        records = [r for r in records if self._matches(r, tier_filter, q, status, since)]
        records.sort(key=lambda r: r.signed_up_at, reverse=True)
        if limit is not None:
            records = records[offset : offset + int(limit)]
        return records

    def count_users(
        self,
        tier_filter: str | None = None,
        *,
        q: str | None = None,
        status: str | None = None,
        since: float | None = None,
    ) -> int:
        """Count users matching the given tier/search/status filter."""
        self._ensure_migrated()
        where, params = self._build_where(tier_filter, q, status, since)

        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(f"SELECT COUNT(*) FROM ck.users{where}", params)
                    row = cur.fetchone()
                    cur.close()
                    return int(row[0] or 0)

        return sum(
            1 for v in self._blob_load().values() if self._matches(_record_from_dict(v), tier_filter, q, status, since)
        )

    @staticmethod
    def _build_where(
        tier_filter: str | None, q: str | None, status: str | None = None, since: float | None = None
    ) -> tuple[str, tuple]:
        clauses: list[str] = []
        params: list[Any] = []
        if status == "banned":
            clauses.append(_BANNED_SQL)
        elif status == "pending":
            clauses.append(f"tier = 'pending' AND NOT {_BANNED_SQL}")
        elif status == "active":
            clauses.append(f"tier != 'pending' AND NOT {_BANNED_SQL}")
        if since is not None:
            clauses.append("signed_up_at >= %s")
            params.append(float(since))
        if tier_filter:
            clauses.append("tier = %s")
            params.append(tier_filter)
        if q:
            # ILIKE wildcard escape: % and _ are the only specials
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            clauses.append("(email ILIKE %s OR name ILIKE %s OR company ILIKE %s)")
            params.extend([like, like, like])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, tuple(params)

    @staticmethod
    def _matches(
        r: UserRecord, tier_filter: str | None, q: str | None, status: str | None = None, since: float | None = None
    ) -> bool:
        if tier_filter and r.tier != tier_filter:
            return False
        if status == "banned" and not r.banned:
            return False
        if status == "pending" and (r.tier != "pending" or r.banned):
            return False
        if status == "active" and (r.tier == "pending" or r.banned):
            return False
        if since is not None and r.signed_up_at < since:
            return False
        if q:
            needle = q.lower()
            if (
                needle not in (r.email or "").lower()
                and needle not in (r.name or "").lower()
                and needle not in (r.company or "").lower()
            ):
                return False
        return True

    def set_tier(self, user_id: str, tier: str, approved_by: str = "") -> UserRecord | None:
        """Update a user's tier. Also mirrors to Supabase auth.users."""
        self._ensure_migrated()
        result: UserRecord | None = None
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    if tier == "pending":
                        cur.execute(
                            f"""UPDATE ck.users SET tier = %s
                                WHERE user_id = %s
                                RETURNING {_COLS}""",
                            (tier, user_id),
                        )
                    else:
                        # approved_at / approved_by record the first approval
                        # and are never overwritten or cleared by a later
                        # tier change.
                        cur.execute(
                            f"""UPDATE ck.users
                                SET tier = %s,
                                    approved_at = CASE WHEN COALESCE(approved_at, 0) = 0 THEN %s ELSE approved_at END,
                                    approved_by = CASE WHEN COALESCE(approved_by, '') = '' THEN %s ELSE approved_by END
                                WHERE user_id = %s
                                RETURNING {_COLS}""",
                            (tier, time.time(), approved_by, user_id),
                        )
                    row = cur.fetchone()
                    cur.close()
                    result = _row_to_record(row) if row else None
        else:
            users = self._blob_load()
            if user_id in users:
                users[user_id]["tier"] = tier
                if tier != "pending":
                    if not users[user_id].get("approved_at"):
                        users[user_id]["approved_at"] = time.time()
                    if not users[user_id].get("approved_by"):
                        users[user_id]["approved_by"] = approved_by
                self._blob_save(users)
                result = _record_from_dict(users[user_id])

        _update_supabase_tier(user_id, tier)
        return result

    def activate(self, user_id: str, activated_by: str = "") -> UserRecord | None:
        """Atomically move a pending user to tier 'member'.

        A single conditional UPDATE (``WHERE tier = 'pending'``), so of any
        number of concurrent callers exactly one gets the record back; the
        others get None (already activated, or unknown user). approved_at /
        approved_by are only filled in when still empty.
        """
        self._ensure_migrated()
        result: UserRecord | None = None
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(
                        f"""UPDATE ck.users
                            SET tier = 'member',
                                approved_at = CASE WHEN COALESCE(approved_at, 0) = 0 THEN %s ELSE approved_at END,
                                approved_by = CASE WHEN COALESCE(approved_by, '') = '' THEN %s ELSE approved_by END
                            WHERE user_id = %s AND tier = 'pending'
                            RETURNING {_COLS}""",
                        (time.time(), activated_by, user_id),
                    )
                    row = cur.fetchone()
                    cur.close()
                    result = _row_to_record(row) if row else None
        else:
            with self._blob_lock:
                users = self._blob_load()
                rec = users.get(user_id)
                if rec is not None and rec.get("tier") == "pending":
                    rec["tier"] = "member"
                    if not rec.get("approved_at"):
                        rec["approved_at"] = time.time()
                    if not rec.get("approved_by"):
                        rec["approved_by"] = activated_by
                    self._blob_save(users)
                    result = _record_from_dict(rec)

        if result is not None:
            _update_supabase_tier(user_id, "member")
        return result

    def _set_ban(self, user_id: str, banned_at: float | None, banned_by: str, reason: str) -> UserRecord | None:
        """Write the three ban columns. ``banned_at=None`` clears them. Tier is untouched.

        On Postgres the same statement sets or clears GoTrue's auth.users.banned_until,
        so a banned user is refused at sign-in and token refresh as well as by this API.
        """
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    params = (banned_at, banned_by if banned_at else None, reason if banned_at else None, user_id)
                    update_ck = f"""UPDATE ck.users
                            SET banned_at = %s, banned_by = %s, ban_reason = %s
                            WHERE user_id = %s
                            RETURNING {_COLS}"""
                    if _gotrue_has_banned_until(cur):
                        # One statement, so the two tables cannot disagree.
                        cur.execute(
                            f"""WITH u AS ({update_ck}),
                                g AS (
                                    UPDATE auth.users SET banned_until = {_GOTRUE_BAN_SET}
                                    WHERE id::text IN (SELECT user_id FROM u)
                                )
                                SELECT {_COLS} FROM u""",
                            (*params, banned_at is not None),
                        )
                    else:
                        cur.execute(update_ck, params)
                    row = cur.fetchone()
                    cur.close()
                    return _row_to_record(row) if row else None

        users = self._blob_load()
        if user_id not in users:
            return None
        users[user_id]["banned_at"] = banned_at or 0.0
        users[user_id]["banned_by"] = banned_by if banned_at else ""
        users[user_id]["ban_reason"] = reason if banned_at else ""
        self._blob_save(users)
        return _record_from_dict(users[user_id])

    def ban_user(self, user_id: str, banned_by: str, reason: str = "") -> UserRecord | None:
        """Ban a user without touching their tier. Returns None if the user does not exist."""
        return self._set_ban(user_id, time.time(), banned_by, reason)

    def unban_user(self, user_id: str) -> UserRecord | None:
        """Clear the ban columns. The tier is unchanged, so an unconfirmed user stays pending."""
        return self._set_ban(user_id, None, "", "")

    def update_name(self, user_id: str, name: str) -> UserRecord | None:
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(
                        f"""UPDATE ck.users SET name = %s
                            WHERE user_id = %s
                            RETURNING {_COLS}""",
                        (name, user_id),
                    )
                    row = cur.fetchone()
                    cur.close()
                    return _row_to_record(row) if row else None

        users = self._blob_load()
        if user_id not in users:
            return None
        users[user_id]["name"] = name
        self._blob_save(users)
        return _record_from_dict(users[user_id])

    def revoke_tokens(self, user_id: str, keep_session: str = "") -> bool:
        """Refuse access tokens issued until now. Returns False if there is no such user.

        The time is the database's, so all API hosts agree, and the cut-off never
        moves back. The kept session is always the latest change's.
        """
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(
                        """UPDATE ck.users SET
                               tokens_valid_after = GREATEST(
                                   COALESCE(tokens_valid_after, 0), FLOOR(EXTRACT(EPOCH FROM clock_timestamp()))
                               ),
                               kept_session_id = %s
                           WHERE user_id = %s""",
                        (keep_session, user_id),
                    )
                    changed = cur.rowcount > 0
                    cur.close()
                    return changed

        users = self._blob_load()
        if user_id not in users:
            return False
        users[user_id]["tokens_valid_after"] = max(users[user_id].get("tokens_valid_after") or 0, int(time.time()))
        users[user_id]["kept_session_id"] = keep_session
        self._blob_save(users)
        return True

    def delete_user(self, user_id: str) -> bool:
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute("DELETE FROM ck.users WHERE user_id = %s", (user_id,))
                    deleted = cur.rowcount > 0
                    cur.close()
                    return deleted

        users = self._blob_load()
        if user_id not in users:
            return False
        del users[user_id]
        self._blob_save(users)
        return True


def _update_supabase_tier(user_id: str, tier: str) -> None:
    """Mirror a tier change into Supabase auth.users.raw_app_meta_data.

    Uses the shared connection pool (CRKY-64). Fails silently if Postgres
    is unavailable.
    """
    from .database import get_pg_conn

    try:
        with get_pg_conn() as conn:
            if conn is None:
                logger.debug("No Postgres connection — skipping Supabase tier update")
                return
            cur = conn.cursor()
            meta_patch = json.dumps({"tier": tier})
            cur.execute(
                # COALESCE guards against raw_app_meta_data being NULL:
                # `NULL || jsonb` returns NULL in Postgres, which would
                # silently drop the tier update on users created without
                # initial app metadata.
                "UPDATE auth.users "
                "SET raw_app_meta_data = COALESCE(raw_app_meta_data, '{}'::jsonb) || %s::jsonb "
                "WHERE id = %s::uuid",
                (meta_patch, user_id),
            )
            updated = cur.rowcount
            cur.close()
            if updated:
                logger.info(f"Updated Supabase tier for {user_id} to {tier}")
            else:
                logger.warning(f"No Supabase auth.users row found for {user_id}")
    except Exception as e:
        logger.warning(f"Failed to update Supabase tier for {user_id}: {e}")


def activate_user(user_id: str, *, actor: str = "", warnings: list[str] | None = None) -> UserRecord | None:
    """Promote a pending user to member. Idempotent.

    Side effects (once, on the pending -> member move): personal org, starter
    credits, audit entry ``user.activated``. Returns the current record, or None
    for an unknown user. Users that are not pending are returned untouched.
    Existing approved_at / approved_by values are preserved. Bookkeeping
    failures after the tier change are logged and appended to ``warnings``.
    """
    warnings = warnings if warnings is not None else []
    store = get_user_store()
    # One conditional UPDATE decides who activates; only that caller runs the
    # side effects below, so credits are granted at most once under concurrency.
    updated = store.activate(user_id, activated_by=actor or "system")
    if updated is None:
        return store.get_user(user_id)
    user = updated

    personal_org = None
    try:
        from .orgs import get_org_store

        personal_org = get_org_store().ensure_personal_org(user_id, user.email, display_name=user.name)
    except Exception:
        logger.exception("activate_user: ensure_personal_org failed for %s", user_id)
        warnings.append("personal_org_failed")
    if personal_org is not None:
        try:
            from .gpu_credits import STARTER_CREDITS, add_contributed

            if STARTER_CREDITS > 0:
                add_contributed(personal_org.org_id, STARTER_CREDITS, kind="starter")
        except Exception:
            logger.exception("activate_user: starter credit grant failed for %s", user_id)
            warnings.append("starter_credits_failed")
    try:
        from .audit import audit_log

        audit_log("user.activated", actor=actor, target_type="user", target_id=user_id, details={"email": user.email})
    except Exception:
        logger.exception("activate_user: audit log failed for %s", user_id)
        warnings.append("audit_failed")
    return updated


# Singleton
_user_store: UserStore | None = None


def get_user_store() -> UserStore:
    global _user_store
    if _user_store is None:
        _user_store = UserStore()
    return _user_store
