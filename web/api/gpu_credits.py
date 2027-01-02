"""GPU credit tracking — contributed vs consumed per org (CRKY-6).

Tracks GPU credits (expressed in GPU-seconds at fixed per-frame rates, not
wall-clock time) contributed by nodes and consumed by jobs per org.
Used by the credit enforcement system (CRKY-37) to ensure fair
resource sharing.

Credits are stored in ck.gpu_credits (org_id keyed). Postgres is required;
there is no JSON fallback.

Monthly recurring grants (CRKY-185) are gated by a separate ledger
(ck.credit_grants) so the sweep is idempotent within a calendar month
and multi-worker safe via ON CONFLICT DO NOTHING.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_PG_REQUIRED = "CorridorKey needs Postgres for GPU credits: set CK_DATABASE_URL"


@contextmanager
def _pg_conn():
    """Yield a Postgres connection or fail closed when Postgres is unavailable."""
    from .database import get_pg_conn

    with get_pg_conn() as conn:
        if conn is None:
            raise RuntimeError(_PG_REQUIRED)
        yield conn


# Starter credits granted to new orgs on user approval (GPU-seconds, 1:1).
# Default 7200 = 2 hours. Set to 0 to disable.
STARTER_CREDITS = float(os.environ.get("CK_STARTER_CREDITS", "7200").strip())

# Monthly recurring credits granted once per calendar month to every
# confirmed, unbanned account (in its personal org, 1:1). Default 7200 = 2 hours per month.
# Set to 0 to disable the recurring grant daemon entirely. Enabled by default (CRKY-185).
MONTHLY_CREDITS = float(os.environ.get("CK_MONTHLY_CREDITS", "7200").strip())


# Kinds of credits the site gives away for free (shared 1:1 across an owner's orgs).
FREE_KINDS = ("monthly", "starter")


@dataclass
class OrgCredits:
    """Credit balance for an org.

    ``contributed_seconds`` is the sum of earned (node), granted (admin, 1:1,
    own org), and free (monthly/starter, 1:1, shared by the owner's orgs).
    Only earned seconds receive the CK_CREDIT_RATIO multiplier.
    """

    org_id: str
    contributed_seconds: float = 0.0
    consumed_seconds: float = 0.0
    # The part of contributed_seconds the site gave away (monthly/starter). Shared 1:1 by all orgs of one owner.
    free_seconds: float = 0.0
    # The part of contributed_seconds granted by an admin. Own org only, 1:1.
    granted_seconds: float = 0.0

    @property
    def free(self) -> float:
        return min(self.free_seconds, max(0.0, self.contributed_seconds))

    @property
    def granted(self) -> float:
        return min(self.granted_seconds, max(0.0, self.contributed_seconds - self.free))

    @property
    def earned(self) -> float:
        """Seconds earned by this org's nodes (eligible for CK_CREDIT_RATIO)."""
        return max(0.0, self.contributed_seconds - self.free - self.granted)

    def own_allowance(self, ratio: float) -> float:
        """Hours only this org can use: earned * ratio + granted."""
        return self.earned * ratio + self.granted

    def beyond_earned(self, ratio: float, extra: float = 0.0) -> float:
        """Use not covered by this org's own allowance (earned * ratio + granted), counting against shared free."""
        return max(0.0, self.consumed_seconds + extra - self.own_allowance(ratio))

    @property
    def balance(self) -> float:
        """Net balance: contributed - consumed. Positive = surplus."""
        return self.contributed_seconds - self.consumed_seconds

    @property
    def ratio(self) -> float:
        """Consumption ratio: consumed / contributed. <1.0 = surplus."""
        if self.contributed_seconds <= 0:
            return float("inf") if self.consumed_seconds > 0 else 0.0
        return self.consumed_seconds / self.contributed_seconds

    def to_dict(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "contributed_seconds": round(self.contributed_seconds, 1),
            "consumed_seconds": round(self.consumed_seconds, 1),
            "granted_seconds": round(self.granted_seconds, 1),
            "balance_seconds": round(self.balance, 1),
            "contributed_hours": round(self.contributed_seconds / 3600, 2),
            "consumed_hours": round(self.consumed_seconds / 3600, 2),
            "ratio": round(self.ratio, 3) if self.ratio != float("inf") else None,
        }


_CREDIT_COLS = "org_id, contributed_seconds, consumed_seconds, free_seconds, granted_seconds"


def _revoke_amounts(credits: OrgCredits, revoke: float, ratio: float) -> tuple[float, float]:
    """Return (contributed_delta, granted_delta) removing *revoke* seconds of own allowance.

    Draws from granted (1:1) first, then earned (at *ratio*), floored at 0 own
    allowance. Never reduces free_seconds.
    """
    if revoke <= 0:
        return 0.0, 0.0
    take_granted = min(revoke, credits.granted)
    remaining = revoke - take_granted
    if remaining <= 0:
        return -take_granted, -take_granted
    take_earned = min(remaining / ratio, credits.earned) if ratio > 0 else min(remaining, credits.earned)
    return -(take_granted + take_earned), -take_granted


def get_credits_for(org_ids: list[str]) -> list[OrgCredits]:
    """Get the credit balances for several orgs, in the given order."""
    with _pg_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT {_CREDIT_COLS} FROM ck.gpu_credits WHERE org_id = ANY(%s)", (list(org_ids),))
        found = {row[0]: OrgCredits(*row) for row in cur.fetchall()}
        cur.close()
        return [found.get(oid) or OrgCredits(org_id=oid) for oid in org_ids]


def get_org_credits(org_id: str) -> OrgCredits:
    """Get the credit balance for an org."""
    return get_credits_for([org_id])[0]


def _change_with_cursor(
    cur,
    org_id: str,
    kind: str,
    credit_ratio: float,
    contributed: float = 0.0,
    consumed: float = 0.0,
) -> None:
    """Apply a balance change and daily usage row on an open transaction cursor."""
    from .usage_log import RECORD_SQL

    free = contributed if kind in FREE_KINDS else 0.0
    granted = contributed if (kind == "admin" and contributed > 0) else 0.0
    if contributed < 0:
        cur.execute(
            f"SELECT {_CREDIT_COLS} FROM ck.gpu_credits WHERE org_id = %s FOR UPDATE",
            (org_id,),
        )
        row = cur.fetchone()
        current = OrgCredits(*row) if row else OrgCredits(org_id=org_id)
        contributed, granted = _revoke_amounts(current, -contributed, credit_ratio)
    cur.execute(
        """INSERT INTO ck.gpu_credits
               (org_id, contributed_seconds, consumed_seconds, free_seconds, granted_seconds, updated_at)
           VALUES (%s, %s, %s, %s, %s, NOW())
           ON CONFLICT (org_id) DO UPDATE
           SET contributed_seconds = ck.gpu_credits.contributed_seconds + EXCLUDED.contributed_seconds,
               consumed_seconds = ck.gpu_credits.consumed_seconds + EXCLUDED.consumed_seconds,
               free_seconds = ck.gpu_credits.free_seconds + EXCLUDED.free_seconds,
               granted_seconds = ck.gpu_credits.granted_seconds + EXCLUDED.granted_seconds,
               updated_at = NOW()""",
        (org_id, contributed, consumed, free, granted),
    )
    cur.execute(RECORD_SQL, (kind, org_id, contributed + consumed))


def _change(org_id: str, kind: str, contributed: float = 0.0, consumed: float = 0.0) -> None:
    """Change a balance and record it in the daily totals, in one transaction."""
    from .credit_guard import CREDIT_RATIO

    with _pg_conn() as conn:
        conn.autocommit = False
        with conn.cursor() as cur:
            _change_with_cursor(cur, org_id, kind, CREDIT_RATIO, contributed=contributed, consumed=consumed)
        conn.commit()


def add_contributed(org_id: str, seconds: float, kind: str = "node") -> None:
    """Add GPU-seconds to an org's balance.

    *kind* says where they come from: ``node`` (earned), ``monthly``,
    ``starter`` or ``admin``. Only an admin can take seconds away, and never
    more than the org has.
    """
    if not org_id or seconds == 0 or (seconds < 0 and kind != "admin"):
        return
    _change(org_id, kind, contributed=seconds)


def add_consumed(org_id: str, seconds: float) -> None:
    """Add consumed GPU-seconds for an org (from job completion)."""
    if seconds <= 0 or not org_id:
        return
    _change(org_id, "used", consumed=seconds)


def settle(charge: dict[str, Any]) -> bool:
    """Apply a job charge once, atomically recording its id in ``ck.credit_settlements``.

    The ledger row, org debit, node credit and their ``usage_daily`` rows share
    one transaction. Credit rows are updated in sorted org order so concurrent
    settlements cannot deadlock. Returns True when this call applied the charge,
    False when the id was already settled.
    """
    from .credit_guard import CREDIT_RATIO

    settlement_id = str(charge.get("id") or "")
    job_id = str(charge.get("job_id") or "")
    if not settlement_id:
        raise ValueError("Settlement charge is missing id")

    debit_org = charge.get("debit_org") or None
    debit_seconds = float(charge.get("debit_seconds") or 0.0)
    credit_org = charge.get("credit_org") or None
    credit_seconds = float(charge.get("credit_seconds") or 0.0)
    if debit_seconds < 0 or credit_seconds < 0:
        raise ValueError(f"Settlement charge {settlement_id} has negative seconds")

    changes: list[tuple[str, str, float, float]] = []
    if debit_org and debit_seconds > 0:
        changes.append((str(debit_org), "used", 0.0, debit_seconds))
    if credit_org and credit_seconds > 0:
        changes.append((str(credit_org), "node", credit_seconds, 0.0))
    changes.sort(key=lambda item: (item[0], item[1]))

    with _pg_conn() as conn:
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ck.credit_settlements (id, job_id)
                   VALUES (%s, %s)
                   ON CONFLICT (id) DO NOTHING
                   RETURNING id""",
                (settlement_id, job_id),
            )
            won = cur.fetchone() is not None
            if won:
                for org_id, kind, contributed, consumed in changes:
                    _change_with_cursor(cur, org_id, kind, CREDIT_RATIO, contributed=contributed, consumed=consumed)
        conn.commit()
        return won


def prune_settlements(keep_days: int = 90, exclude_ids: set[str] | None = None) -> int:
    """Delete settlement ledger rows older than *keep_days*, keeping any id in *exclude_ids*."""
    with _pg_conn() as conn:
        with conn.cursor() as cur:
            if exclude_ids:
                cur.execute(
                    """DELETE FROM ck.credit_settlements
                       WHERE settled_at < NOW() - make_interval(days => %s)
                         AND NOT (id = ANY(%s))""",
                    (int(keep_days), list(exclude_ids)),
                )
            else:
                cur.execute(
                    """DELETE FROM ck.credit_settlements
                       WHERE settled_at < NOW() - make_interval(days => %s)""",
                    (int(keep_days),),
                )
            return cur.rowcount


def get_all_credits() -> list[OrgCredits]:
    """Get credits for all orgs (admin view)."""
    with _pg_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT {_CREDIT_COLS} FROM ck.gpu_credits")
        result = [OrgCredits(*row) for row in cur.fetchall()]
        cur.close()
        return result


def _settle_with_cursor(cur, org_id: str, owner_org_id: str, ratio: float) -> bool:
    """Move *org_id*'s free credits and excess use to *owner_org_id* using an open transaction cursor."""
    cur.execute(f"DELETE FROM ck.gpu_credits WHERE org_id = %s RETURNING {_CREDIT_COLS}", (org_id,))
    row = cur.fetchone()
    if not row:
        return False
    gone = OrgCredits(*row)
    cur.execute(
        """INSERT INTO ck.gpu_credits
               (org_id, contributed_seconds, consumed_seconds, free_seconds, updated_at)
           VALUES (%s, %s, %s, %s, NOW())
           ON CONFLICT (org_id) DO UPDATE
           SET contributed_seconds = ck.gpu_credits.contributed_seconds + EXCLUDED.contributed_seconds,
               consumed_seconds = ck.gpu_credits.consumed_seconds + EXCLUDED.consumed_seconds,
               free_seconds = ck.gpu_credits.free_seconds + EXCLUDED.free_seconds,
               updated_at = NOW()""",
        (owner_org_id, gone.free, gone.beyond_earned(ratio), gone.free),
    )
    return True


def settle_deleted_org(org_id: str, owner_org_id: str, ratio: float) -> bool:
    """Move a deleted org's free credits, and the use charged to them, to the owner's personal org.

    Without this, deleting a team org would hand its owner fresh free hours.
    Hours the org earned itself, and use covered by them, end with the org.
    Safe to repeat: returns True only when a credit row existed and was settled.
    """
    with _pg_conn() as conn:
        conn.autocommit = False
        with conn.cursor() as cur:
            settled = _settle_with_cursor(cur, org_id, owner_org_id, ratio)
        conn.commit()
        return settled


# --- Monthly recurring grants (CRKY-185) ---


def _current_period() -> str:
    """Current grant period identifier. One period = one UTC calendar month."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m")


def grant_monthly_credits(org_id: str, period: str, seconds: float) -> bool:
    """Grant monthly credits for an org if not already granted this period.

    The ledger row in ``ck.credit_grants`` is the source of truth. Insert
    wins atomically: if the row already exists, ON CONFLICT DO NOTHING
    short-circuits and we do NOT bump the balance. Multiple workers
    racing the same (org_id, period) is safe — exactly one INSERT wins
    and only that worker calls add_contributed.

    Returns:
        True if a grant was applied (insert won and balance bumped),
        False if skipped because this org already has a ledger row for
        the period, or the inputs are zero/empty.
    """
    if seconds <= 0 or not org_id or not period:
        return False

    from .credit_guard import CREDIT_RATIO

    with _pg_conn() as conn:
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO ck.credit_grants (org_id, grant_type, period, seconds)
                   VALUES (%s, 'monthly', %s, %s)
                   ON CONFLICT (org_id, grant_type, period) DO NOTHING
                   RETURNING org_id""",
                (org_id, period, seconds),
            )
            won = cur.fetchone() is not None
            if won:
                _change_with_cursor(cur, org_id, "monthly", CREDIT_RATIO, contributed=seconds)
        conn.commit()
        return won


def monthly_grant_orgs() -> tuple[list[str], int]:
    """Orgs that get monthly credits, and how many personal orgs are left out.

    One grant per account: it goes to the owner's personal org and can be used
    in every org they own. Unconfirmed and banned owners get none.
    """
    from .orgs import get_org_store
    from .users import get_user_store

    user_store = get_user_store()
    eligible: list[str] = []
    skipped = 0
    for org in get_org_store().list_orgs():
        if not org.personal:
            continue
        owner = user_store.get_user(org.owner_id)
        if owner is None or owner.tier == "pending" or getattr(owner, "banned", False):
            skipped += 1
        else:
            eligible.append(org.org_id)
    return eligible, skipped


def run_monthly_grant_cycle(seconds: float | None = None, period: str | None = None) -> dict:
    """Run one monthly grant sweep over every account.

    Idempotent within a calendar month via the credit_grants ledger.
    Returns a summary dict suitable for logging and audit.

    Args:
        seconds: grant amount per account. Defaults to ``MONTHLY_CREDITS``.
                 Passing 0 disables the cycle.
        period: override the period string. Defaults to the current UTC
                month (``YYYY-MM``).
    """
    amount = MONTHLY_CREDITS if seconds is None else float(seconds)
    if amount <= 0:
        return {
            "granted": 0,
            "skipped": 0,
            "total_seconds": 0.0,
            "period": period or _current_period(),
            "disabled": True,
        }

    period = period or _current_period()
    eligible, skipped = monthly_grant_orgs()
    granted = 0
    for org_id in eligible:
        if grant_monthly_credits(org_id, period, amount):
            granted += 1
        else:
            skipped += 1

    return {
        "granted": granted,
        "skipped": skipped,
        "total_seconds": granted * amount,
        "period": period,
        "disabled": False,
    }
