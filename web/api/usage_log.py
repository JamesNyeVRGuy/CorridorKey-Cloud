"""Daily GPU-hour totals for the admin overview.

One row per (UTC day, kind, org) in ck.usage_daily. Balances in ck.gpu_credits
only say where an org stands now; this says when hours were granted and used.

Kinds:
- monthly, starter: free hours from the site
- admin: hours an admin granted (negative when revoked)
- node: hours earned by contributing a node
- used: hours spent by finished and cancelled jobs
- failed: hours lost to failed jobs, which are not charged
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

GRANT_KINDS = ("monthly", "starter", "admin")
KINDS = (*GRANT_KINDS, "node", "used", "failed")

RECORD_SQL = """INSERT INTO ck.usage_daily (day, kind, org_id, seconds, events)
                VALUES ((NOW() AT TIME ZONE 'UTC')::date, %s, %s, %s, 1)
                ON CONFLICT (day, kind, org_id) DO UPDATE
                SET seconds = ck.usage_daily.seconds + EXCLUDED.seconds,
                    events = ck.usage_daily.events + 1"""

_BLOB_KEY = "usage_daily"


def record_blob(storage, kind: str, org_id: str, seconds: float) -> None:
    """JSON storage version of RECORD_SQL (dev and tests)."""
    days = storage.get_setting(_BLOB_KEY, {})
    key = f"{datetime.now(timezone.utc).date().isoformat()}|{kind}|{org_id}"
    row = days.get(key, {"seconds": 0.0, "events": 0})
    days[key] = {"seconds": row["seconds"] + seconds, "events": row["events"] + 1}
    storage.set_setting(_BLOB_KEY, days)


def record_failed_job(org_id: str | None, seconds: float) -> None:
    """Count a failed job. Never raises: statistics must not break job handling."""
    try:
        from .database import get_pg_conn, get_storage

        org_id = org_id or ""
        seconds = max(0.0, seconds)
        with get_pg_conn() as conn:
            if conn is not None:
                with conn.cursor() as cur:
                    cur.execute(RECORD_SQL, ("failed", org_id, seconds))
                return
        record_blob(get_storage(), "failed", org_id, seconds)
    except Exception:
        logger.warning("Could not record a failed job", exc_info=True)


def _rows(since: str) -> list[tuple[str, str, str, float, int]]:
    from .database import get_pg_conn, get_storage

    with get_pg_conn() as conn:
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT day::text, kind, org_id, seconds, events FROM ck.usage_daily WHERE day >= %s::date",
                    (since,),
                )
                return cur.fetchall()
    rows = []
    for key, value in get_storage().get_setting(_BLOB_KEY, {}).items():
        day, kind, org_id = key.split("|", 2)
        if day >= since:
            rows.append((day, kind, org_id, value["seconds"], value["events"]))
    return rows


def totals() -> dict[str, float]:
    """All-time seconds per kind, for Prometheus."""
    from .database import get_pg_conn

    result = dict.fromkeys(KINDS, 0.0)
    with get_pg_conn() as conn:
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute("SELECT kind, SUM(seconds) FROM ck.usage_daily GROUP BY kind")
                result.update({kind: float(seconds) for kind, seconds in cur.fetchall()})
            return result
    for _, kind, _, seconds, _ in _rows(""):
        result[kind] = result.get(kind, 0.0) + seconds
    return result


def _empty(start: str) -> dict:
    return {"start": start, **dict.fromkeys(KINDS, 0.0), "granted": 0.0, "jobs": 0, "failed_jobs": 0, "active_orgs": 0}


def _bucket_starts(by: str, count: int, now: datetime) -> list[str]:
    if by == "day":
        return [(now.date() - timedelta(days=i)).isoformat() for i in reversed(range(count))]
    month = now.year * 12 + now.month - 1
    return [f"{m // 12:04d}-{m % 12 + 1:02d}-01" for m in range(month - count + 1, month + 1)]


def usage_series(by: str, count: int, now: datetime | None = None) -> list[dict]:
    """Hours per kind for the last *count* UTC days or months, oldest first, gaps filled with zeros."""
    starts = _bucket_starts(by, count, now or datetime.now(timezone.utc))
    buckets = {start: _empty(start) for start in starts}
    active: dict[str, set[str]] = {start: set() for start in starts}
    for day, kind, org_id, seconds, events in _rows(starts[0]):
        start = day if by == "day" else f"{day[:7]}-01"
        bucket = buckets.get(start)
        if bucket is None or kind not in KINDS:
            continue
        bucket[kind] += seconds / 3600
        if kind in GRANT_KINDS:
            bucket["granted"] += seconds / 3600
        elif kind == "used":
            bucket["jobs"] += events
            active[start].add(org_id)
        elif kind == "failed":
            bucket["failed_jobs"] += events
    for start, bucket in buckets.items():
        bucket["active_orgs"] = len(active[start])
        for key in (*KINDS, "granted"):
            bucket[key] = round(bucket[key], 2)
    return list(buckets.values())
