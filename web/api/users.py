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

When Postgres is not available (JSONBackend, no-auth local mode) the
store falls back to the legacy blob layout — single-process, no race.
"""

from __future__ import annotations

import json
import logging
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
        }


_COLS = "user_id, email, tier, name, company, role, use_case, signed_up_at, approved_at, approved_by"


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
    )


class UserStore:
    """Manages user records. Prefers ck.users when Postgres is available."""

    def __init__(self):
        from .database import PostgresBackend, get_storage

        self._storage = get_storage()
        self._use_pg = isinstance(self._storage, PostgresBackend)
        self._migrated = False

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

                # Ensure the table exists. init-db.sql only runs on first
                # Postgres boot, so databases initialized before this fix
                # need the table created at runtime.
                cur.execute("""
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
                        approved_by TEXT NOT NULL DEFAULT ''
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_ck_users_email ON ck.users (email)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_ck_users_tier ON ck.users (tier)")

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
                for uuid, email, app_meta, user_meta, created_at in cur.fetchall():
                    app_meta = app_meta or {}
                    user_meta = user_meta or {}
                    rec = blob.get(uuid) or blob_by_email.get(email) or {}
                    tier = rec.get("tier") or app_meta.get("tier") or "pending"
                    name = rec.get("name") or user_meta.get("name") or ""
                    signed_up_ts = float(rec.get("signed_up_at") or 0)
                    if signed_up_ts == 0 and created_at is not None:
                        signed_up_ts = created_at.timestamp()
                    cur.execute(
                        f"""INSERT INTO ck.users ({_COLS})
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

                cur.close()
            self._migrated = True
            logger.info("ck.users migration/backfill complete")
        except Exception as e:
            logger.warning(f"ck.users migration failed: {e}", exc_info=True)

    # ------------------------------------------------------------------
    # Blob fallback (JSONBackend / no-Postgres mode)
    # ------------------------------------------------------------------

    def _blob_load(self) -> dict[str, dict]:
        return self._storage.get_setting("users", {})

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
                        f"""INSERT INTO ck.users ({_COLS})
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
            return UserRecord(**users[user_id])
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
        return UserRecord(**data) if data else None

    def get_user_by_email(self, email: str) -> UserRecord | None:
        self._ensure_migrated()
        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(f"SELECT {_COLS} FROM ck.users WHERE email = %s LIMIT 1", (email,))
                    row = cur.fetchone()
                    cur.close()
                    return _row_to_record(row) if row else None
        for data in self._blob_load().values():
            if data.get("email") == email:
                return UserRecord(**data)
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
            return UserRecord(**users[real_uuid])
        email_record = users.get(email)
        if not email_record:
            return None
        del users[email]
        email_record["user_id"] = real_uuid
        users[real_uuid] = email_record
        self._blob_save(users)
        return UserRecord(**email_record)

    def list_users(
        self,
        tier_filter: str | None = None,
        *,
        q: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[UserRecord]:
        """List users with optional tier filter, text search, and pagination.

        ``q`` is a case-insensitive substring match against email, name, and
        company. ``limit`` and ``offset`` control pagination and are pushed
        into the SQL query on the Postgres path. Pass ``limit=None`` for
        "no limit" (retained so existing internal callers that want every
        row don't break).
        """
        self._ensure_migrated()
        where, params = self._build_where(tier_filter, q)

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

        records = [UserRecord(**v) for v in self._blob_load().values()]
        records = [r for r in records if self._matches(r, tier_filter, q)]
        records.sort(key=lambda r: r.signed_up_at, reverse=True)
        if limit is not None:
            records = records[offset : offset + int(limit)]
        return records

    def count_users(self, tier_filter: str | None = None, *, q: str | None = None) -> int:
        """Count users matching the given tier/search filter."""
        self._ensure_migrated()
        where, params = self._build_where(tier_filter, q)

        if self._use_pg:
            from .database import get_pg_conn

            with get_pg_conn() as conn:
                if conn is not None:
                    cur = conn.cursor()
                    cur.execute(f"SELECT COUNT(*) FROM ck.users{where}", params)
                    row = cur.fetchone()
                    cur.close()
                    return int(row[0] or 0)

        return sum(1 for v in self._blob_load().values() if self._matches(UserRecord(**v), tier_filter, q))

    @staticmethod
    def _build_where(tier_filter: str | None, q: str | None) -> tuple[str, tuple]:
        clauses: list[str] = []
        params: list[Any] = []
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
    def _matches(r: UserRecord, tier_filter: str | None, q: str | None) -> bool:
        if tier_filter and r.tier != tier_filter:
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
                        cur.execute(
                            f"""UPDATE ck.users
                                SET tier = %s, approved_at = %s, approved_by = %s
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
                    users[user_id]["approved_at"] = time.time()
                    users[user_id]["approved_by"] = approved_by
                self._blob_save(users)
                result = UserRecord(**users[user_id])

        _update_supabase_tier(user_id, tier)
        return result

    def activate(self, user_id: str, activated_by: str = "") -> UserRecord | None:
        """Move a user to tier 'member' without disturbing legacy approval data.

        approved_at / approved_by are only filled in when they are still empty;
        an existing value is never overwritten.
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
                            WHERE user_id = %s
                            RETURNING {_COLS}""",
                        (time.time(), activated_by, user_id),
                    )
                    row = cur.fetchone()
                    cur.close()
                    result = _row_to_record(row) if row else None
        else:
            users = self._blob_load()
            if user_id in users:
                users[user_id]["tier"] = "member"
                if not users[user_id].get("approved_at"):
                    users[user_id]["approved_at"] = time.time()
                if not users[user_id].get("approved_by"):
                    users[user_id]["approved_by"] = activated_by
                self._blob_save(users)
                result = UserRecord(**users[user_id])

        _update_supabase_tier(user_id, "member")
        return result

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
        return UserRecord(**users[user_id])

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
    user = store.get_user(user_id)
    if user is None or user.tier != "pending":
        return user
    updated = store.activate(user_id, activated_by=actor or "system") or user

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
                add_contributed(personal_org.org_id, STARTER_CREDITS)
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
