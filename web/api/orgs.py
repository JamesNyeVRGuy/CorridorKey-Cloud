"""Organization model and storage (CRKY-4, CRKY-172).

Provides the data layer for multi-tenant organizations:
- ck.orgs: org records (id, name, owner, personal flag)
- ck.org_members: membership join table (org_id, user_id, role)

When auth is disabled, orgs are not used — all data lives in a single
flat Projects/ directory. When auth is enabled, every user gets a
personal org on approval, and can create or join additional orgs.

Org member roles: owner, admin, member (distinct from platform trust tiers).

Storage: CRKY-172 moved both tables out of the ck.settings JSON blob
into dedicated Postgres tables. A partial unique index on (owner_id)
WHERE personal = TRUE makes duplicate personal org creation a
database-level conflict, and FK ON DELETE CASCADE from org_members to
orgs makes delete_org a single atomic statement. Postgres is required;
there is no JSON fallback.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_PG_REQUIRED = "CorridorKey needs Postgres for organizations: set CK_DATABASE_URL"


@contextmanager
def _pg_conn():
    """Yield a Postgres connection or fail closed when Postgres is unavailable."""
    from .database import get_pg_conn

    with get_pg_conn() as conn:
        if conn is None:
            raise RuntimeError(_PG_REQUIRED)
        yield conn


class OrgLimitReached(Exception):
    """The owner already has as many team orgs as allowed."""


class OrgNotFound(Exception):
    """The org does not exist."""


class OrgNotDeleted(Exception):
    """The org is not in the deleted state."""


class OrgRestoreExpired(Exception):
    """The org's restore window has passed."""


def get_org_delete_grace_days() -> int:
    """Days a deleted team org stays restorable before purge (default 7, minimum 1)."""
    raw = os.environ.get("CK_ORG_DELETE_GRACE_DAYS", "7").strip()
    try:
        days = int(raw)
    except ValueError:
        logger.warning("Invalid CK_ORG_DELETE_GRACE_DAYS=%r; using default 7", raw)
        days = 7
    return max(1, days)


@dataclass
class Org:
    """Organization record."""

    org_id: str
    name: str
    owner_id: str
    personal: bool = False  # True for auto-created personal orgs
    created_at: float = 0.0
    deleted_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "org_id": self.org_id,
            "name": self.name,
            "owner_id": self.owner_id,
            "personal": self.personal,
            "created_at": self.created_at,
        }
        if self.deleted_at is not None:
            data["deleted_at"] = self.deleted_at
        return data


@dataclass
class OrgMember:
    """Membership record linking a user to an org."""

    user_id: str
    org_id: str
    role: str = "member"  # owner, admin, member
    joined_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "org_id": self.org_id,
            "role": self.role,
            "joined_at": self.joined_at,
        }


def _row_to_org(row: tuple) -> Org:
    return Org(
        org_id=row[0],
        name=row[1],
        owner_id=row[2],
        personal=bool(row[3]),
        created_at=float(row[4] or 0),
        deleted_at=float(row[5]) if row[5] is not None else None,
    )


def _row_to_member(row: tuple) -> OrgMember:
    return OrgMember(
        org_id=row[0],
        user_id=row[1],
        role=row[2],
        joined_at=float(row[3] or 0),
    )


_ORG_COLS = "org_id, name, owner_id, personal, created_at, deleted_at"
_MEMBER_COLS = "org_id, user_id, role, joined_at"


class OrgStore:
    """Org store backed by ck.orgs / ck.org_members. Postgres is required."""

    # -- Public API ------------------------------------------------------------

    def create_org(self, name: str, owner_id: str, personal: bool = False) -> Org:
        """Create a new org and add the owner as a member."""
        org_id = uuid.uuid4().hex[:12]
        now = time.time()
        org = Org(org_id=org_id, name=name, owner_id=owner_id, personal=personal, created_at=now)

        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""INSERT INTO ck.orgs ({_ORG_COLS})
                    VALUES (%s, %s, %s, %s, %s, NULL)""",
                (org_id, name, owner_id, personal, now),
            )
            cur.execute(
                f"""INSERT INTO ck.org_members ({_MEMBER_COLS})
                    VALUES (%s, %s, 'owner', %s)
                    ON CONFLICT DO NOTHING""",
                (org_id, owner_id, now),
            )
            cur.close()
            return org

    def create_team_org(self, name: str, owner_id: str, limit: int | None) -> Org:
        """Create a team org unless *owner_id* already owns *limit* of them (None = no limit).

        Counting and creating happen under one lock per owner, so parallel
        requests can't get past the limit.
        """
        with _pg_conn() as conn:
            org = Org(uuid.uuid4().hex[:12], name, owner_id, False, time.time())
            conn.autocommit = False
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"ck:team-orgs:{owner_id}",))
                cur.execute(
                    "SELECT COUNT(*) FROM ck.orgs WHERE owner_id = %s AND NOT personal AND deleted_at IS NULL",
                    (owner_id,),
                )
                if limit is not None and cur.fetchone()[0] >= limit:
                    raise OrgLimitReached
                cur.execute(
                    f"INSERT INTO ck.orgs ({_ORG_COLS}) VALUES (%s, %s, %s, FALSE, %s, NULL)",
                    (org.org_id, name, owner_id, org.created_at),
                )
                cur.execute(
                    f"INSERT INTO ck.org_members ({_MEMBER_COLS}) VALUES (%s, %s, 'owner', %s)",
                    (org.org_id, owner_id, org.created_at),
                )
            conn.commit()
            return org

    def list_owned_orgs(self, owner_id: str, *, include_deleted: bool = False) -> list[Org]:
        """List the orgs a user owns, oldest first."""
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                if include_deleted:
                    cur.execute(
                        f"SELECT {_ORG_COLS} FROM ck.orgs WHERE owner_id = %s ORDER BY created_at, org_id",
                        (owner_id,),
                    )
                else:
                    cur.execute(
                        f"SELECT {_ORG_COLS} FROM ck.orgs "
                        "WHERE owner_id = %s AND deleted_at IS NULL ORDER BY created_at, org_id",
                        (owner_id,),
                    )
                return [_row_to_org(r) for r in cur.fetchall()]

    def list_deleted_orgs(self, owner_id: str | None = None, deleted_before: float | None = None) -> list[Org]:
        """List soft-deleted orgs, oldest deletion first."""
        with _pg_conn() as conn:
            clauses = ["deleted_at IS NOT NULL"]
            params: list[Any] = []
            if owner_id is not None:
                clauses.append("owner_id = %s")
                params.append(owner_id)
            if deleted_before is not None:
                clauses.append("deleted_at <= %s")
                params.append(deleted_before)
            where = " AND ".join(clauses)
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_ORG_COLS} FROM ck.orgs WHERE {where} ORDER BY deleted_at, org_id",
                    tuple(params),
                )
                return [_row_to_org(r) for r in cur.fetchall()]

    def get_org(self, org_id: str, *, include_deleted: bool = False) -> Org | None:
        with _pg_conn() as conn:
            cur = conn.cursor()
            if include_deleted:
                cur.execute(
                    f"SELECT {_ORG_COLS} FROM ck.orgs WHERE org_id = %s",
                    (org_id,),
                )
            else:
                cur.execute(
                    f"SELECT {_ORG_COLS} FROM ck.orgs WHERE org_id = %s AND deleted_at IS NULL",
                    (org_id,),
                )
            row = cur.fetchone()
            cur.close()
            return _row_to_org(row) if row else None

    def rename_org(self, org_id: str, name: str) -> Org | None:
        """Rename an org."""
        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""UPDATE ck.orgs SET name = %s WHERE org_id = %s AND deleted_at IS NULL
                    RETURNING {_ORG_COLS}""",
                (name, org_id),
            )
            row = cur.fetchone()
            cur.close()
            return _row_to_org(row) if row else None

    def list_orgs(self, *, include_deleted: bool = False) -> list[Org]:
        with _pg_conn() as conn:
            cur = conn.cursor()
            if include_deleted:
                cur.execute(f"SELECT {_ORG_COLS} FROM ck.orgs")
            else:
                cur.execute(f"SELECT {_ORG_COLS} FROM ck.orgs WHERE deleted_at IS NULL")
            rows = cur.fetchall()
            cur.close()
            return [_row_to_org(r) for r in rows]

    def list_user_orgs(self, user_id: str) -> list[Org]:
        """List all orgs a user belongs to."""
        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""SELECT {_ORG_COLS} FROM ck.orgs
                    WHERE deleted_at IS NULL
                      AND org_id IN (SELECT org_id FROM ck.org_members WHERE user_id = %s)""",
                (user_id,),
            )
            rows = cur.fetchall()
            cur.close()
            return [_row_to_org(r) for r in rows]

    def get_personal_org(self, user_id: str) -> Org | None:
        """Get a user's personal org, if one exists.

        Returns the oldest (by created_at) if duplicates exist from
        legacy data. The partial unique index prevents new duplicates.
        """
        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""SELECT {_ORG_COLS} FROM ck.orgs
                    WHERE owner_id = %s AND personal = TRUE AND deleted_at IS NULL
                    ORDER BY created_at ASC, org_id ASC""",
                (user_id,),
            )
            rows = cur.fetchall()
            cur.close()
            return _row_to_org(rows[0]) if rows else None

    def ensure_personal_org(self, user_id: str, email: str, display_name: str = "") -> Org:
        """Get or create the user's personal org.

        Uses INSERT ... ON CONFLICT DO NOTHING on the partial unique
        index (owner_id) WHERE personal = TRUE. If the insert conflicted,
        SELECT the existing row. Either way the owner membership is
        upserted so crashes between the two statements self-heal on the
        next call.
        """
        if display_name and display_name.strip():
            derived_name = display_name.strip()
        elif email:
            derived_name = email.split("@")[0]
        else:
            derived_name = user_id[:8]
        workspace_name = f"{derived_name}'s workspace"

        with _pg_conn() as conn:
            cur = conn.cursor()
            org_id = uuid.uuid4().hex[:12]
            now = time.time()
            cur.execute(
                f"""INSERT INTO ck.orgs ({_ORG_COLS})
                    VALUES (%s, %s, %s, TRUE, %s, NULL)
                    ON CONFLICT (owner_id) WHERE personal = TRUE DO NOTHING
                    RETURNING {_ORG_COLS}""",
                (org_id, workspace_name, user_id, now),
            )
            row = cur.fetchone()
            if row is None:
                # A personal org already exists for this owner — fetch it.
                cur.execute(
                    f"""SELECT {_ORG_COLS} FROM ck.orgs
                        WHERE owner_id = %s AND personal = TRUE
                        ORDER BY created_at ASC, org_id ASC LIMIT 1""",
                    (user_id,),
                )
                row = cur.fetchone()
            org = _row_to_org(row)
            # Idempotently ensure the owner is a member of their own
            # personal org, even if an earlier call crashed between the
            # two inserts.
            cur.execute(
                f"""INSERT INTO ck.org_members ({_MEMBER_COLS})
                    VALUES (%s, %s, 'owner', %s)
                    ON CONFLICT (org_id, user_id) DO NOTHING""",
                (org.org_id, user_id, org.created_at or time.time()),
            )
            cur.close()
            return org

    def add_member(self, org_id: str, user_id: str, role: str = "member") -> OrgMember:
        """Add a user to an org. No-op if already a member."""
        now = time.time()
        member = OrgMember(user_id=user_id, org_id=org_id, role=role, joined_at=now)

        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""INSERT INTO ck.org_members ({_MEMBER_COLS})
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (org_id, user_id) DO NOTHING
                    RETURNING {_MEMBER_COLS}""",
                (org_id, user_id, role, now),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    f"""SELECT {_MEMBER_COLS} FROM ck.org_members
                        WHERE org_id = %s AND user_id = %s""",
                    (org_id, user_id),
                )
                row = cur.fetchone()
            cur.close()
            return _row_to_member(row) if row else member

    def remove_member(self, org_id: str, user_id: str) -> bool:
        """Remove a user from an org. Returns True if removed."""
        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """DELETE FROM ck.org_members m
                   WHERE m.org_id = %s AND m.user_id = %s
                     AND EXISTS (SELECT 1 FROM ck.orgs o WHERE o.org_id = m.org_id AND o.deleted_at IS NULL)""",
                (org_id, user_id),
            )
            removed = cur.rowcount > 0
            cur.close()
            return removed

    def list_members(self, org_id: str, *, include_deleted: bool = False) -> list[OrgMember]:
        """List all members of an org."""
        with _pg_conn() as conn:
            cur = conn.cursor()
            if include_deleted:
                cur.execute(
                    f"SELECT {_MEMBER_COLS} FROM ck.org_members WHERE org_id = %s",
                    (org_id,),
                )
            else:
                cur.execute(
                    """SELECT m.org_id, m.user_id, m.role, m.joined_at
                        FROM ck.org_members m
                        JOIN ck.orgs o ON o.org_id = m.org_id
                        WHERE m.org_id = %s AND o.deleted_at IS NULL""",
                    (org_id,),
                )
            rows = cur.fetchall()
            cur.close()
            return [_row_to_member(r) for r in rows]

    def get_member(self, org_id: str, user_id: str) -> OrgMember | None:
        """Get a specific membership."""
        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """SELECT m.org_id, m.user_id, m.role, m.joined_at
                   FROM ck.org_members m
                   JOIN ck.orgs o ON o.org_id = m.org_id
                   WHERE m.org_id = %s AND m.user_id = %s AND o.deleted_at IS NULL""",
                (org_id, user_id),
            )
            row = cur.fetchone()
            cur.close()
            return _row_to_member(row) if row else None

    def is_org_admin(self, org_id: str, user_id: str) -> bool:
        """Check if user is an owner or admin of the org."""
        member = self.get_member(org_id, user_id)
        return member is not None and member.role in ("owner", "admin")

    def is_member(self, org_id: str, user_id: str) -> bool:
        """Check if user belongs to the org."""
        return self.get_member(org_id, user_id) is not None

    def update_member_role(self, org_id: str, user_id: str, role: str) -> OrgMember | None:
        """Change a member's role. Returns updated member or None if not found."""
        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""UPDATE ck.org_members m SET role = %s
                    WHERE m.org_id = %s AND m.user_id = %s
                      AND EXISTS (SELECT 1 FROM ck.orgs o WHERE o.org_id = m.org_id AND o.deleted_at IS NULL)
                    RETURNING {_MEMBER_COLS}""",
                (role, org_id, user_id),
            )
            row = cur.fetchone()
            cur.close()
            return _row_to_member(row) if row else None

    def delete_org(self, org_id: str) -> bool:
        """Soft-delete an org by setting ``deleted_at``.

        Members, settings, and node tokens remain in the database so the org
        can be restored within ``CK_ORG_DELETE_GRACE_DAYS`` days, but normal
        lookups treat the org as nonexistent.
        """
        now = time.time()
        with _pg_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE ck.orgs SET deleted_at = %s WHERE org_id = %s AND deleted_at IS NULL",
                (now, org_id),
            )
            removed = cur.rowcount > 0
            cur.close()
            return removed

    def restore_org(self, org_id: str, limit: int | None, *, grace_days: int | None = None) -> Org:
        """Restore a soft-deleted org under the same per-owner lock as ``create_team_org``."""
        if grace_days is None:
            grace_days = get_org_delete_grace_days()
        cutoff = time.time() - grace_days * 86400

        with _pg_conn() as conn:
            conn.autocommit = False
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT owner_id FROM ck.orgs WHERE org_id = %s",
                        (org_id,),
                    )
                    first = cur.fetchone()
                    if first is None:
                        conn.rollback()
                        raise OrgNotFound(org_id)
                    owner_id = first[0]
                    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"ck:team-orgs:{owner_id}",))
                    cur.execute(
                        f"SELECT {_ORG_COLS} FROM ck.orgs WHERE org_id = %s FOR UPDATE",
                        (org_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        raise OrgNotFound(org_id)
                    org = _row_to_org(row)
                    if org.deleted_at is None:
                        conn.rollback()
                        raise OrgNotDeleted(org_id)
                    if org.deleted_at <= cutoff:
                        conn.rollback()
                        raise OrgRestoreExpired(org_id)
                    if not org.personal and limit is not None:
                        cur.execute(
                            "SELECT COUNT(*) FROM ck.orgs "
                            "WHERE owner_id = %s AND NOT personal AND deleted_at IS NULL",
                            (org.owner_id,),
                        )
                        if cur.fetchone()[0] >= limit:
                            conn.rollback()
                            raise OrgLimitReached
                    cur.execute(
                        f"UPDATE ck.orgs SET deleted_at = NULL WHERE org_id = %s RETURNING {_ORG_COLS}",
                        (org_id,),
                    )
                    restored = _row_to_org(cur.fetchone())
                    cur.execute(
                        """UPDATE ck.node_tokens t
                           SET revoked = TRUE
                           WHERE t.org_id = %s
                             AND t.revoked = FALSE
                             AND t.node_id IS NOT NULL
                             AND EXISTS (
                                 SELECT 1 FROM ck.node_tokens t2
                                 JOIN ck.orgs o2 ON o2.org_id = t2.org_id AND o2.deleted_at IS NULL
                                 WHERE t2.node_id = t.node_id
                                   AND t2.token_hash <> t.token_hash
                                   AND t2.org_id <> t.org_id
                                   AND t2.revoked = FALSE
                             )""",
                        (org_id,),
                    )
                    revoked_tokens = cur.rowcount
                conn.commit()
                if revoked_tokens:
                    logger.info(
                        "Revoked %d token(s) on restore of org %s because their node id was reassigned",
                        revoked_tokens,
                        org_id,
                    )
                return restored
            except BaseException:
                conn.rollback()
                raise

    def purge_org(self, org_id: str) -> bool:
        """Hard-delete an org row (cascading memberships) and its node tokens."""
        with _pg_conn() as conn:
            conn.autocommit = False
            try:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM ck.node_tokens WHERE org_id = %s", (org_id,))
                    cur.execute("DELETE FROM ck.orgs WHERE org_id = %s", (org_id,))
                    removed = cur.rowcount > 0
                conn.commit()
                return removed
            except BaseException:
                conn.rollback()
                raise

    def try_purge_org(
        self,
        org_id: str,
        cutoff: float,
        *,
        before_delete: Callable[[Org], None] | None = None,
        credit_ratio: float = 2.0,
    ) -> tuple[Org | None, bool]:
        """Atomically re-check *deleted_at* <= *cutoff*, clean up files, settle credits, and delete the org.

        Returns ``(purged_org, credits_settled)`` or ``(None, False)`` if the org
        no longer qualifies (missing, personal, restored, or within the grace window).
        """
        from .gpu_credits import _pg_conn, _settle_with_cursor

        with _pg_conn() as conn:
            conn.autocommit = False
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT {_ORG_COLS} FROM ck.orgs WHERE org_id = %s FOR UPDATE",
                        (org_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        return None, False
                    org = _row_to_org(row)
                    if org.personal or org.deleted_at is None or org.deleted_at > cutoff:
                        conn.rollback()
                        return None, False
                    if before_delete is not None:
                        before_delete(org)
                    cur.execute(
                        """SELECT org_id FROM ck.orgs
                           WHERE owner_id = %s AND personal = TRUE AND deleted_at IS NULL
                           ORDER BY created_at ASC, org_id ASC LIMIT 1""",
                        (org.owner_id,),
                    )
                    personal_row = cur.fetchone()
                    settled = False
                    if personal_row:
                        settled = _settle_with_cursor(cur, org.org_id, personal_row[0], credit_ratio)
                    cur.execute("DELETE FROM ck.node_tokens WHERE org_id = %s", (org.org_id,))
                    cur.execute("DELETE FROM ck.orgs WHERE org_id = %s", (org.org_id,))
                conn.commit()
                return org, settled
            except BaseException:
                conn.rollback()
                raise


def heal_missing_personal_orgs() -> int:
    """Full startup heal for org/membership/token consistency.

    Covers five failure modes discovered during the 2026-04-15
    incident where a manual org prune + the CRKY-61 email-to-UUID
    migration left users, orgs, memberships, and node tokens in
    various broken states:

    1. Ghost memberships whose user_id is an email (pre-CRKY-61)
       or a UUID that no longer exists in ck.users. These prevent
       the heal from inserting the correct UUID-keyed membership
       because the ghost row occupies the (org_id, user_id) slot
       for the email key. Delete them first.
    2. Orphan personal orgs whose owner_id doesn't resolve to a
       ck.users row. The owner is gone; the org serves nobody.
    3. Missing personal orgs for approved users who lost theirs to
       a manual prune or a dedup pass.
    4. Missing owner membership rows for personal orgs that exist
       but whose owner isn't in ck.org_members for that org (the
       "Hunt" bug: org exists, membership doesn't, UI says "No
       organizations").
    5. Node tokens whose org_id points at a deleted org. Re-links
       them to the token creator's current personal org so nodes
       re-register under the right org on next heartbeat.

    Idempotent. Every statement uses EXISTS guards, ON CONFLICT DO
    NOTHING, or conditional JOINs so re-running is a no-op when the
    state is already consistent. Safe to call on every container
    startup.

    Returns the number of personal orgs inserted (step 3).
    """
    with _pg_conn() as conn:
        cur = conn.cursor()
        try:
            # Step 1: delete ghost memberships whose user_id isn't in
            # ck.users (email-keyed leftovers from pre-CRKY-61).
            cur.execute(
                """
                DELETE FROM ck.org_members m
                WHERE NOT EXISTS (
                    SELECT 1 FROM ck.users u WHERE u.user_id = m.user_id
                )
                """
            )
            ghost_members = cur.rowcount
            if ghost_members:
                logger.info("Org heal: removed %d ghost membership(s)", ghost_members)

            # Step 2: drop orphan personal orgs whose owner is gone.
            cur.execute(
                """
                DELETE FROM ck.orgs o
                WHERE o.personal = TRUE
                  AND NOT EXISTS (
                      SELECT 1 FROM ck.users u WHERE u.user_id = o.owner_id
                  )
                """
            )
            orphan_orgs = cur.rowcount
            if orphan_orgs:
                logger.info("Org heal: removed %d orphan personal org(s)", orphan_orgs)

            # Step 3: insert missing personal orgs.
            cur.execute(
                """
                INSERT INTO ck.orgs (org_id, name, owner_id, personal, created_at)
                SELECT
                    substring(replace(gen_random_uuid()::text, '-', ''), 1, 12),
                    COALESCE(NULLIF(u.name, ''), split_part(u.email, '@', 1))
                        || '''s workspace',
                    u.user_id,
                    TRUE,
                    EXTRACT(EPOCH FROM NOW())
                FROM ck.users u
                WHERE u.tier != 'pending'
                  AND NOT EXISTS (
                      SELECT 1 FROM ck.orgs o
                      WHERE o.owner_id = u.user_id AND o.personal = TRUE
                  )
                ON CONFLICT (owner_id) WHERE personal = TRUE DO NOTHING
                """
            )
            inserted = cur.rowcount

            # Step 4: ensure owner membership for every personal org.
            cur.execute(
                """
                INSERT INTO ck.org_members (org_id, user_id, role, joined_at)
                SELECT o.org_id, o.owner_id, 'owner', o.created_at
                FROM ck.orgs o
                WHERE o.personal = TRUE
                  AND NOT EXISTS (
                      SELECT 1 FROM ck.org_members m
                      WHERE m.org_id = o.org_id AND m.user_id = o.owner_id
                  )
                ON CONFLICT (org_id, user_id) DO NOTHING
                """
            )
            membership_fixes = cur.rowcount

            # Step 5: re-link node tokens whose org_id is stale.
            cur.execute(
                """
                UPDATE ck.node_tokens t
                SET org_id = new_org.org_id
                FROM (
                    SELECT t2.token_hash, o.org_id
                    FROM ck.node_tokens t2
                    JOIN ck.orgs o
                      ON o.owner_id = t2.created_by AND o.personal = TRUE
                    WHERE NOT EXISTS (
                        SELECT 1 FROM ck.orgs o2 WHERE o2.org_id = t2.org_id
                    )
                ) new_org
                WHERE t.token_hash = new_org.token_hash
                """
            )
            token_fixes = cur.rowcount

            if inserted or membership_fixes or ghost_members or orphan_orgs or token_fixes:
                logger.info(
                    "Org heal complete: "
                    "+%d org(s), +%d membership(s), "
                    "-%d ghost member(s), -%d orphan org(s), "
                    "~%d token(s) re-linked",
                    inserted,
                    membership_fixes,
                    ghost_members,
                    orphan_orgs,
                    token_fixes,
                )
            return int(inserted or 0)
        finally:
            cur.close()


# Singleton
_org_store: OrgStore | None = None


def get_org_store() -> OrgStore:
    """Get the org store singleton."""
    global _org_store
    if _org_store is None:
        _org_store = OrgStore()
    return _org_store
