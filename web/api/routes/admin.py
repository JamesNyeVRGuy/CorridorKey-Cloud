"""Admin endpoints — user management, approval workflow (CRKY-2, CRKY-20).

All endpoints require platform_admin tier. Provides user listing,
tier management (approve/reject), and user deletion.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, StrictInt

from .. import gotrue_admin
from ..audit import audit_from_request
from ..auth import TIER_HIERARCHY, UserContext, get_current_user
from ..orgs import get_org_store
from ..tier_guard import require_admin
from ..users import activate_user, get_user_store
from .auth import heal_legacy_user_id
from .nodes_mgmt import remove_nodes_of_user

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class SetTierRequest(BaseModel):
    tier: str


def _get_admin(request: Request) -> UserContext:
    """Extract admin user from request state."""
    user = get_current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def _confirm_gotrue_email(user_id: str, email: str, warnings: list[str]) -> bool:
    """Best-effort: mark the GoTrue email confirmed so the user can log in.

    Legacy records keyed by email are first resolved to the GoTrue UUID and
    re-keyed locally (GoTrue rejects non-UUID ids on its admin endpoints).
    """
    gotrue_id = heal_legacy_user_id(user_id, email)
    if gotrue_id is None:
        warnings.append("email_confirm_failed")
        return False
    try:
        gotrue_admin.confirm_email(gotrue_id)
        return True
    except Exception:
        logger.exception("confirm_email failed for %s", user_id)
        warnings.append("email_confirm_failed")
        return False


# --- User management ---


_DEFAULT_USER_LIMIT = 50
_MAX_USER_LIMIT = 200


def _clamp_limit(limit: int | None) -> int:
    if limit is None or limit <= 0:
        return _DEFAULT_USER_LIMIT
    return min(int(limit), _MAX_USER_LIMIT)


@router.get("/users")
def list_users(
    tier: str | None = None,
    q: str | None = None,
    status: str | None = None,
    limit: int = _DEFAULT_USER_LIMIT,
    offset: int = 0,
    page: int | None = None,
    page_size: int | None = None,
):
    """List users with server-side filter, search, and pagination.

    Query params:
        tier   - filter by tier (pending, member, contributor, org_admin,
                 platform_admin). Omit for all non-pending users.
        q      - case-insensitive substring match against email, name, company.
        status - all (default), pending (email not confirmed), active, banned,
                 flagged (looks suspicious; most reasons first).
        limit  - page size (default 50, max 200).
        offset - page offset (default 0).

    Returns {users, total, limit, offset}. ``total`` is the full count of
    matching rows, not the length of ``users``.
    """
    limit = _clamp_limit(page_size if page_size is not None else limit)
    if page is not None:
        offset = (max(1, page) - 1) * limit
    offset = max(0, int(offset or 0))
    if status not in (None, "all", "pending", "active", "banned", "flagged"):
        raise HTTPException(status_code=400, detail="status must be one of: all, pending, active, banned, flagged")
    status = None if status == "all" else status

    store = get_user_store()
    org_store = get_org_store()

    if status == "flagged":
        from .admin_users import flagged_accounts

        reasons = {rec.user_id: len(flags) for rec, flags in flagged_accounts(store)[0]}
        matches = [u for u in store.list_users(tier_filter=tier, q=q) if u.user_id in reasons]
        # The sort is stable, so ties keep the store's newest-first order.
        matches.sort(key=lambda u: reasons[u.user_id], reverse=True)
        total = len(matches)
        users = matches[offset : offset + limit]
    else:
        total = store.count_users(tier_filter=tier, q=q, status=status)
        users = store.list_users(tier_filter=tier, q=q, status=status, limit=limit, offset=offset)

    enriched = []
    for u in users:
        data = u.to_dict()
        user_orgs = org_store.list_user_orgs(u.user_id)
        data["orgs"] = [{"org_id": o.org_id, "name": o.name} for o in user_orgs]
        enriched.append(data)
    return {"users": enriched, "total": total, "limit": limit, "offset": offset}


@router.get("/users/pending")
def list_pending_users(
    q: str | None = None,
    limit: int = _DEFAULT_USER_LIMIT,
    offset: int = 0,
):
    """List users awaiting approval, paginated."""
    limit = _clamp_limit(limit)
    offset = max(0, int(offset or 0))

    store = get_user_store()
    total = store.count_users(tier_filter="pending", q=q)
    pending = store.list_users(tier_filter="pending", q=q, limit=limit, offset=offset)
    return {
        "users": [u.to_dict() for u in pending],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post("/users/{user_id}/approve")
def approve_user(user_id: str, request: Request):
    """Deprecated alias: activates the user (pending -> member). Kept for the old admin UI."""
    admin = _get_admin(request)
    user_store = get_user_store()
    if not user_store.get_user(user_id):
        raise HTTPException(status_code=404, detail="User not found")
    warnings: list[str] = []
    updated = activate_user(user_id, actor=admin.user_id, warnings=warnings)
    target = user_store.get_user(user_id)
    if target is not None:
        _confirm_gotrue_email(user_id, target.email, warnings)
    return {"status": "approved", "warnings": warnings, "user": updated.to_dict() if updated else None}


@router.post("/users/{user_id}/reject")
def reject_user(user_id: str, request: Request):
    """Deprecated alias: bans the user with reason "Rejected by admin"."""
    from .admin_users import ban_user_by_admin

    user = ban_user_by_admin(user_id, "Rejected by admin", request)
    return {"status": "rejected", "user": user}


@router.post("/users/{user_id}/tier")
def set_user_tier(user_id: str, req: SetTierRequest, request: Request):
    """Set a user's trust tier directly. Platform admin only."""
    _get_admin(request)
    valid_tiers = set(TIER_HIERARCHY)
    if req.tier not in valid_tiers:
        raise HTTPException(status_code=400, detail=f"Invalid tier. Must be one of: {', '.join(TIER_HIERARCHY)}")

    user_store = get_user_store()
    user = user_store.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    old_tier = user.tier
    updated = user_store.set_tier(user_id, req.tier)

    # Ensure personal org + starter credits when promoting from pending
    if old_tier == "pending" and req.tier != "pending":
        personal_org = get_org_store().ensure_personal_org(user_id, user.email, display_name=user.name)
        from ..gpu_credits import STARTER_CREDITS, add_contributed

        if STARTER_CREDITS > 0:
            add_contributed(personal_org.org_id, STARTER_CREDITS, kind="starter")
        _confirm_gotrue_email(user_id, user.email, [])

    audit_from_request(
        "user.tier_changed",
        request,
        target_type="user",
        target_id=user_id,
        details={"old_tier": old_tier, "new_tier": req.tier},
    )
    return {"status": "updated", "user": updated.to_dict() if updated else None}


@router.delete("/users/{user_id}")
def delete_user(user_id: str, request: Request):
    """Delete a user record. Does not delete the Supabase auth account.

    Also revokes the user's node tokens and removes their nodes.
    """
    user_store = get_user_store()
    if user_store.get_user(user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")
    remove_nodes_of_user(user_id, request)
    user_store.delete_user(user_id)
    return {"status": "deleted"}


# --- Org listing (admin view) ---


@router.get("/orgs")
def list_all_orgs():
    """List all organizations. Platform admin only."""
    org_store = get_org_store()
    orgs = org_store.list_orgs()
    result = []
    for org in orgs:
        members = org_store.list_members(org.org_id)
        result.append({**org.to_dict(), "member_count": len(members)})
    return {"orgs": result}


# --- GPU Credits (admin) ---


class GrantCreditsRequest(BaseModel):
    org_id: str
    hours: float


class BulkGrantCreditsRequest(BaseModel):
    org_ids: list[str]
    hours: float


_MAX_BULK_GRANT_ORGS = 500


@router.post("/credits/grant")
def grant_credits(req: GrantCreditsRequest, request: Request):
    """Grant or revoke GPU credit hours for an org. Platform admin only.

    Positive hours = grant credits. Negative hours = revoke credits.
    """
    from ..gpu_credits import add_contributed

    if req.hours == 0:
        raise HTTPException(status_code=400, detail="Hours must be non-zero")
    org_store = get_org_store()
    org = org_store.get_org(req.org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Org not found")

    seconds = req.hours * 3600
    add_contributed(req.org_id, seconds, kind="admin")

    action = "credits.granted" if req.hours > 0 else "credits.revoked"
    audit_from_request(
        action, request, target_type="org", target_id=req.org_id, details={"hours": req.hours, "seconds": seconds}
    )

    from ..credit_guard import org_credits_with_available

    return org_credits_with_available(req.org_id)


@router.post("/credits/grant/bulk")
def grant_credits_bulk(req: BulkGrantCreditsRequest, request: Request):
    """Grant or revoke GPU credit hours for many orgs in one request.

    Replaces the client-side for-loop pattern that fired N individual
    /credits/grant calls, swallowed failures into a plain counter, and
    left no way to tell which orgs failed or why. Processes every
    org_id in one request and returns a per-id result list; callers
    can surface individual errors to the operator and retry just the
    failures.
    """
    from ..credit_guard import org_credits_with_available
    from ..gpu_credits import add_contributed

    if req.hours == 0:
        raise HTTPException(status_code=400, detail="Hours must be non-zero")
    if not req.org_ids:
        raise HTTPException(status_code=400, detail="At least one org_id required")
    if len(req.org_ids) > _MAX_BULK_GRANT_ORGS:
        raise HTTPException(
            status_code=400,
            detail=f"Bulk grant accepts at most {_MAX_BULK_GRANT_ORGS} orgs per request",
        )

    org_store = get_org_store()
    seconds = req.hours * 3600
    results: list[dict] = []
    granted = 0
    failed = 0

    # De-duplicate org_ids to avoid double-applying and to make the result
    # list easier to reason about when a caller accidentally sends repeats.
    seen: set[str] = set()

    for org_id in req.org_ids:
        if org_id in seen:
            continue
        seen.add(org_id)

        org = org_store.get_org(org_id)
        if not org:
            results.append({"org_id": org_id, "ok": False, "error": "Org not found"})
            failed += 1
            continue

        try:
            add_contributed(org_id, seconds, kind="admin")
            credits = org_credits_with_available(org_id)
            results.append({"org_id": org_id, "ok": True, "balance": credits})
            granted += 1
        except Exception as e:
            logger.exception("Bulk grant failed for org %s", org_id)
            results.append({"org_id": org_id, "ok": False, "error": str(e) or "Internal error"})
            failed += 1

    action = "credits.granted" if req.hours > 0 else "credits.revoked"
    audit_from_request(
        action,
        request,
        target_type="orgs",
        target_id=",".join(sorted(seen))[:200],
        details={
            "hours": req.hours,
            "seconds": seconds,
            "granted": granted,
            "failed": failed,
            "org_count": len(seen),
        },
    )

    return {"results": results, "granted": granted, "failed": failed, "hours": req.hours}


@router.get("/credits")
def list_all_credits():
    """Get GPU credit balances for all orgs. Platform admin only."""
    from ..gpu_credits import get_all_credits

    org_store = get_org_store()
    credits = get_all_credits()
    result = []
    for c in credits:
        org = org_store.get_org(c.org_id, include_deleted=True)
        data = c.to_dict()
        data["org_name"] = org.name if org else ""
        if org and org.deleted_at is not None:
            data["deleted"] = True
        result.append(data)
    return {"credits": result}


# --- Usage stats (admin dashboard) ---


@router.get("/stats")
def get_platform_stats():
    """Platform-wide usage statistics. Platform admin only."""
    user_store = get_user_store()
    org_store = get_org_store()

    all_users = user_store.list_users()
    all_orgs = org_store.list_orgs()

    from ..deps import get_node_state, get_queue
    from ..gpu_credits import get_all_credits

    all_credits = get_all_credits()
    total_contributed = sum(c.contributed_seconds for c in all_credits)
    total_consumed = sum(c.consumed_seconds for c in all_credits)

    queue = get_queue()
    nodes = get_node_state().list_nodes()

    # Fold users into a single pass so the endpoint stays O(n) regardless of
    # how many tiers we track. Always report every known tier (including
    # zero-count ones) so the dashboard renders a stable list instead of
    # omitting rows silently.
    _known_tiers = ["pending", "member", "contributor", "org_admin", "platform_admin"]
    by_tier: dict[str, int] = {t: 0 for t in _known_tiers}
    for u in all_users:
        if u.tier in by_tier:
            by_tier[u.tier] += 1
        else:
            by_tier[u.tier] = by_tier.get(u.tier, 0) + 1

    return {
        "users": {
            "total": len(all_users),
            "by_tier": by_tier,
        },
        "orgs": {
            "total": len(all_orgs),
            "personal": len([o for o in all_orgs if o.personal]),
            "team": len([o for o in all_orgs if not o.personal]),
        },
        "gpu": {
            "total_contributed_hours": round(total_contributed / 3600, 2),
            "total_consumed_hours": round(total_consumed / 3600, 2),
            "balance_hours": round((total_contributed - total_consumed) / 3600, 2),
        },
        "jobs": {
            "running": len(queue.running_jobs),
            "queued": len(queue.queue_snapshot),
            "history": len(queue.history_snapshot),
        },
        "nodes": {
            "total": len(nodes),
            "online": len([n for n in nodes if n.status != "offline"]),
            "busy": len([n for n in nodes if n.status == "busy"]),
        },
    }


@router.get("/usage")
def get_usage(by: Literal["day", "month"] = "day", count: int = Query(30, ge=1, le=366)):
    """GPU hours granted, earned and used per UTC day or month, plus signups. Platform admin only."""
    from .. import gpu_credits, usage_log

    series = usage_log.usage_series(by, count)
    signups = Counter(
        datetime.fromtimestamp(u.signed_up_at, timezone.utc).strftime("%Y-%m-%d" if by == "day" else "%Y-%m-01")
        for u in get_user_store().list_users()
        if u.signed_up_at
    )
    for bucket in series:
        bucket["signups"] = signups[bucket["start"]]

    last_month, this_month = usage_log.usage_series("month", 2)
    eligible, _ = gpu_credits.monthly_grant_orgs()
    per_account = max(0.0, gpu_credits.MONTHLY_CREDITS) / 3600
    return {
        "series": series,
        "this_month": this_month,
        "last_month": last_month,
        "monthly_grant": {
            "accounts": len(eligible),
            "hours_each": round(per_account, 2),
            "hours_total": round(len(eligible) * per_account, 2),
        },
    }


@router.get("/users/{user_id}/activity")
def get_user_activity(user_id: str):
    """Get activity summary for a specific user. Platform admin only."""
    user_store = get_user_store()
    user = user_store.get_user(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    org_store = get_org_store()
    user_orgs = org_store.list_user_orgs(user_id)
    deleted_owned = org_store.list_deleted_orgs(owner_id=user_id)
    activity_orgs = list(user_orgs) + deleted_owned

    from .. import credit_guard
    from ..deps import get_queue

    # Aggregate credits across all user's orgs (including soft-deleted ones they own)
    total_contributed = 0.0
    total_consumed = 0.0
    org_credits = []
    for org in activity_orgs:
        budget = credit_guard.get_budget(org.org_id)
        credits = budget.org
        total_contributed += credits.contributed_seconds
        total_consumed += credits.consumed_seconds
        entry = {
            **credits.to_dict(),
            "org_name": org.name,
            "personal": org.personal,
            "available_seconds": credit_guard.available_seconds(budget),
        }
        if org.deleted_at is not None:
            entry["deleted"] = True
        org_credits.append(entry)

    # Count user's jobs
    queue = get_queue()
    all_jobs = queue.running_jobs + list(queue.queue_snapshot) + list(queue.history_snapshot)
    user_jobs = [j for j in all_jobs if j.submitted_by == user_id]

    org_entries = [
        {"org_id": o.org_id, "name": o.name, "role": "owner" if o.owner_id == user_id else "member"} for o in user_orgs
    ] + [{"org_id": o.org_id, "name": o.name, "role": "owner", "deleted": True} for o in deleted_owned]

    return {
        "user": user.to_dict(),
        "legacy_approval": user_store.get_legacy_approval(user_id),
        "orgs": org_entries,
        "credits": org_credits,
        "credit_ratio": credit_guard.CREDIT_RATIO,
        "totals": {
            "contributed_hours": round(total_contributed / 3600, 2),
            "consumed_hours": round(total_consumed / 3600, 2),
        },
        "jobs": {
            "total": len(user_jobs),
            "completed": len([j for j in user_jobs if j.status.value == "completed"]),
            "failed": len([j for j in user_jobs if j.status.value == "failed"]),
            "running": len([j for j in user_jobs if j.status.value == "running"]),
            "frames": sum(int(j.total_frames if j.status.value == "completed" else j.current_frame) for j in user_jobs),
        },
    }


# --- Server version ---


@router.get("/verifications")
def list_result_verifications(status: str | None = None, limit: Annotated[int, Query(ge=1, le=500)] = 100):
    """Results of re-rendering jobs from untrusted nodes, newest first.

    A ``failed`` check means two nodes disagreed, not which one was wrong.
    """
    from ..result_verification import list_verifications

    return {"verifications": list_verifications(status=status, limit=limit)}


@router.get("/version")
def get_server_version():
    """Server version and build info. Platform admin only."""
    from ..version import API_VERSION, BUILD_COMMIT, VERSION_STRING

    return {
        "version": VERSION_STRING,
        "api_version": API_VERSION,
        "build_commit": BUILD_COMMIT,
    }


# --- Server logs ---


@router.get("/logs")
def get_server_logs(lines: int = 200):
    """View recent server log output. Platform admin only.

    Reads from the structured log buffer if JSON logging is enabled,
    otherwise reads the last N lines from stderr/stdout capture.
    Safe for remote admin access — no shell, no file paths exposed.
    """
    from ..logging_config import LOG_FORMAT

    if LOG_FORMAT == "json":
        # Read from Python's root logger handlers
        import json as _json

        entries = []
        for handler in logging.root.handlers:
            if hasattr(handler, "stream") and hasattr(handler.stream, "getvalue"):
                # StringIO-backed handler (unlikely in production)
                raw = handler.stream.getvalue()
                for line in raw.strip().split("\n")[-lines:]:
                    try:
                        entries.append(_json.loads(line))
                    except Exception:
                        entries.append({"msg": line})
        if entries:
            return {"format": "json", "entries": entries[-lines:]}

    # Fallback: read from the in-memory log ring buffer
    from ..log_buffer import get_recent_logs

    return {"format": "text", "entries": get_recent_logs(lines)}


# --- Audit log ---


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_MAX_AUDIT_ACTORS = 50


@router.get("/audit/actions")
def get_audit_actions():
    """Distinct actions present in the audit log, sorted. Platform admin only."""
    from ..database import get_pg_conn

    with get_pg_conn() as conn:
        if conn is None:
            return {"actions": []}
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT action FROM ck.audit_log ORDER BY action")
        actions = sorted(row[0] for row in cur.fetchall() if row[0])
        cur.close()
        return {"actions": actions}


@router.get("/audit")
def get_audit_log(
    limit: int = 100,
    offset: int = 0,
    action: str | None = None,
    actor: Annotated[list[str] | None, Query()] = None,
    q: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
):
    """Query the audit log. Platform admin only. Paginated, filters combine with AND."""
    from ..database import get_pg_conn

    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    with get_pg_conn() as conn:
        if conn is None:
            return {"entries": [], "total": 0}
        cur = conn.cursor()
        clauses: list[str] = []
        params: list = []
        if action:
            clauses.append("action = %s")
            params.append(action)
        if actor:
            clauses.append("actor_user_id = ANY(%s)")
            params.append(actor[:_MAX_AUDIT_ACTORS])
        if q:
            like = f"%{_escape_like(q)}%"
            clauses.append(
                "(action ILIKE %s ESCAPE '\\' OR target_type ILIKE %s ESCAPE '\\'"
                " OR target_id ILIKE %s ESCAPE '\\' OR details::text ILIKE %s ESCAPE '\\'"
                " OR ip_address ILIKE %s ESCAPE '\\')"
            )
            params.extend([like] * 5)
        if since:
            clauses.append("timestamp >= %s")
            params.append(since)
        if until:
            clauses.append("timestamp < %s")
            params.append(until)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        cur.execute(f"SELECT COUNT(*) FROM ck.audit_log {where}", params)
        total = cur.fetchone()[0]

        cur.execute(
            f"""SELECT id, timestamp, actor_user_id, action, target_type,
                       target_id, details, ip_address
                FROM ck.audit_log {where}
                ORDER BY timestamp DESC LIMIT %s OFFSET %s""",
            [*params, limit, offset],
        )
        entries = []
        for row in cur.fetchall():
            entries.append(
                {
                    "id": row[0],
                    "timestamp": row[1].isoformat() if row[1] else None,
                    "actor_user_id": row[2],
                    "action": row[3],
                    "target_type": row[4],
                    "target_id": row[5],
                    "details": row[6],
                    "ip_address": row[7],
                }
            )
        cur.close()
        return {"entries": entries, "total": total}


# ---------------------------------------------------------------------------
# Clip retention policy (CRKY-115)
# ---------------------------------------------------------------------------


class RetentionPolicyUpdate(BaseModel):
    enabled: bool | None = None
    retention_days: dict[str, StrictInt] | None = None
    delete_mode: str | None = None
    check_interval: int | None = None


@router.get("/retention")
def get_retention():
    """Get current clip retention policy."""
    from ..clip_retention import get_retention_policy

    policy = get_retention_policy()
    return {
        "enabled": policy.enabled,
        "retention_days": policy.retention_days,
        "delete_mode": policy.delete_mode,
        "check_interval": policy.check_interval,
    }


@router.put("/retention")
def update_retention(req: RetentionPolicyUpdate):
    """Update clip retention policy."""
    from ..clip_retention import get_retention_policy, set_retention_policy

    policy = get_retention_policy()
    if req.enabled is not None:
        policy.enabled = req.enabled
    if req.retention_days is not None:
        if any(days < -1 for days in req.retention_days.values()):
            raise HTTPException(status_code=400, detail="retention_days values must be >= -1")
        policy.retention_days = req.retention_days
    if req.delete_mode is not None:
        if req.delete_mode not in ("outputs_only", "full"):
            raise HTTPException(status_code=400, detail="delete_mode must be 'outputs_only' or 'full'")
        policy.delete_mode = req.delete_mode
    if req.check_interval is not None:
        if req.check_interval < 60:
            raise HTTPException(status_code=400, detail="check_interval must be >= 60 seconds")
        policy.check_interval = req.check_interval
    set_retention_policy(policy)
    return {
        "enabled": policy.enabled,
        "retention_days": policy.retention_days,
        "delete_mode": policy.delete_mode,
        "check_interval": policy.check_interval,
    }


# ---------------------------------------------------------------------------
# Preview cache monitoring (CKC-62)
# ---------------------------------------------------------------------------


class PreviewCacheSettings(BaseModel):
    cap_gb: float
    ttl_days: float


class PreviewCacheClear(BaseModel):
    mode: Literal["sweep_now", "clear_previews", "clear_all"]


@router.get("/preview-cache")
def preview_cache_stats():
    """Sizes, settings, last runs, totals and overflow warning."""
    from ..cache_runs import cache_stats

    return cache_stats()


@router.get("/preview-cache/runs")
def preview_cache_runs(
    job: Literal["preview_cache_sweep", "clip_retention"] | None = None,
    limit: int = 50,
):
    """Recorded sweep and retention runs, newest first. 503 when Postgres is unavailable."""
    from ..cache_runs import RunHistoryUnavailable, list_runs

    try:
        return {"runs": list_runs(job, _clamp_limit(limit))}
    except RunHistoryUnavailable as exc:
        raise HTTPException(status_code=503, detail="Run history needs Postgres, which is unavailable") from exc


@router.put("/preview-cache/settings")
def update_preview_cache_settings(req: PreviewCacheSettings, request: Request):
    """Change the cap and TTL; applies from the next sweep."""
    from ..preview_cache import get_preview_cache_policy, set_preview_cache_policy

    if not 1 <= req.cap_gb <= 10000 or not 0 <= req.ttl_days <= 365:
        raise HTTPException(status_code=400, detail="cap_gb must be 1-10000 and ttl_days 0-365")
    old_cap, old_ttl = get_preview_cache_policy()
    new = {"cap_gb": req.cap_gb, "ttl_days": req.ttl_days}
    set_preview_cache_policy(req.cap_gb, req.ttl_days)
    audit_from_request(
        "preview_cache.settings",
        request,
        target_type="preview_cache",
        target_id="policy",
        details={"old": {"cap_gb": old_cap, "ttl_days": old_ttl}, "new": new},
    )
    return new


@router.post("/preview-cache/clear", status_code=202)
def clear_preview_cache(req: PreviewCacheClear, request: Request):
    """Start a manual sweep or clear in the background."""
    from ..cache_runs import CleanupBusy, CleanupCooldown, start_manual_run
    from ..org_isolation import get_base_clips_dir

    base = get_base_clips_dir()
    if not base:
        raise HTTPException(status_code=503, detail="Clips directory is not configured")
    try:
        run_id = start_manual_run(base, req.mode)
    except CleanupBusy:
        raise HTTPException(status_code=409, detail="A cleanup run is already in progress") from None
    except CleanupCooldown as e:
        raise HTTPException(
            status_code=429,
            detail="A manual run was just started; try again shortly",
            headers={"Retry-After": str(e.retry_after)},
        ) from None
    audit_from_request(
        "preview_cache.clear",
        request,
        target_type="preview_cache",
        target_id=run_id,
        details={"mode": req.mode, "run_id": run_id},
    )
    return {"run_id": run_id, "mode": req.mode, "status": "started"}


# ---------------------------------------------------------------------------
# Site-wide banner (CRKY-148)
# ---------------------------------------------------------------------------

_BANNER_KEY = "site_banner"


class BannerUpdate(BaseModel):
    message: str = ""
    level: str = "info"  # info, warning, critical
    expires_at: str | None = None  # ISO 8601 datetime or null


def _get_active_banner() -> dict:
    """Get the current banner if set and not expired."""
    from ..database import get_storage

    banner = get_storage().get_setting(_BANNER_KEY, {})
    if not banner or not banner.get("message"):
        return {"message": "", "level": "info", "expires_at": None}
    if banner.get("expires_at"):
        from datetime import datetime, timezone

        try:
            exp = datetime.fromisoformat(banner["expires_at"])
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > exp:
                return {"message": "", "level": "info", "expires_at": None}
        except (ValueError, TypeError):
            pass
    return banner


@router.get("/banner")
def get_banner():
    """Get current banner."""
    return _get_active_banner()


@router.put("/banner")
def set_banner(req: BannerUpdate):
    """Set or clear the site-wide banner."""
    from ..database import get_storage

    if req.level not in ("info", "warning", "critical"):
        raise HTTPException(status_code=400, detail="level must be 'info', 'warning', or 'critical'")
    banner = {"message": req.message, "level": req.level, "expires_at": req.expires_at}
    get_storage().set_setting(_BANNER_KEY, banner)
    return banner


# ---------------------------------------------------------------------------
# Maintenance mode (CRKY-149)
# ---------------------------------------------------------------------------

_MAINTENANCE_KEY = "maintenance_mode"


class MaintenanceUpdate(BaseModel):
    enabled: bool = False
    starts_at: str | None = None  # ISO 8601
    ends_at: str | None = None  # ISO 8601
    reason: str = ""


def is_maintenance_active() -> bool:
    """Check if maintenance mode is currently active. Used by job dispatch."""
    from ..database import get_storage

    maint = get_storage().get_setting(_MAINTENANCE_KEY, {})
    if not maint or not maint.get("enabled"):
        return False
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    if maint.get("starts_at"):
        try:
            start = datetime.fromisoformat(maint["starts_at"])
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if now < start:
                return False
        except (ValueError, TypeError):
            pass
    if maint.get("ends_at"):
        try:
            end = datetime.fromisoformat(maint["ends_at"])
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            if now > end:
                return False
        except (ValueError, TypeError):
            pass
    return True


@router.get("/maintenance")
def get_maintenance():
    """Get current maintenance mode status."""
    from ..database import get_storage

    maint = get_storage().get_setting(_MAINTENANCE_KEY, {})
    if not maint:
        return {"enabled": False, "starts_at": None, "ends_at": None, "reason": "", "active": False}
    return {**maint, "active": is_maintenance_active()}


@router.put("/maintenance")
def set_maintenance(req: MaintenanceUpdate):
    """Set or clear maintenance mode."""
    from ..database import get_storage

    maint = {
        "enabled": req.enabled,
        "starts_at": req.starts_at,
        "ends_at": req.ends_at,
        "reason": req.reason,
    }
    get_storage().set_setting(_MAINTENANCE_KEY, maint)
    return {**maint, "active": is_maintenance_active()}
