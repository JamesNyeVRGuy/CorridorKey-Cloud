"""Admin user overview and bans (auth v2).

Routes (all under /api/admin, platform admin only):
    GET  /users/overview   counts, top users, new accounts, flagged look-alikes
    POST /users/{id}/ban   ban a user (tier untouched)
    POST /users/{id}/unban lift a ban
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .. import audit, users
from ..account_flags import AccountInfo, flag_accounts
from ..tier_guard import require_admin
from .admin import _get_admin

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])

_DAY = 86400.0
_TOP_USERS = 20
_NEW_ACCOUNTS = 50
_FLAG_CACHE_TTL = 300.0
_flag_cache: tuple[tuple, float, tuple[dict[str, list], dict]] | None = None


def _flag_cache_key(records: list) -> tuple:
    return (
        len(records),
        max((float(getattr(record, "signed_up_at", 0) or 0) for record in records), default=0.0),
        max((float(getattr(record, "banned_at", 0) or 0) for record in records), default=0.0),
        tuple(
            sorted(
                (
                    str(getattr(record, "user_id", "")),
                    str(getattr(record, "email", "")),
                    str(getattr(record, "name", "")),
                    bool(getattr(record, "banned", False)),
                )
                for record in records
            )
        ),
    )


class BanRequest(BaseModel):
    reason: str = ""


def ban_user_by_admin(user_id: str, reason: str, request: Request) -> dict:
    """Ban ``user_id`` on behalf of the requesting admin. Returns the UserDict.

    Admins cannot ban themselves or a platform_admin (400).
    """
    admin = _get_admin(request)
    store = users.get_user_store()
    target = store.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user_id == admin.user_id:
        raise HTTPException(status_code=400, detail="You cannot ban yourself")
    if target.tier == "platform_admin":
        raise HTTPException(status_code=400, detail="Platform admins cannot be banned")
    updated = store.ban_user(user_id, admin.user_id, reason)
    from ..ws import manager

    manager.close_user_sync(user_id, 4003)
    global _flag_cache
    _flag_cache = None
    audit.audit_from_request(
        "user.banned", request, target_type="user", target_id=user_id, details={"email": target.email, "reason": reason}
    )
    return updated.to_dict() if updated else target.to_dict()


@router.post("/users/{user_id}/ban")
def ban_user(user_id: str, req: BanRequest, request: Request):
    return {"user": ban_user_by_admin(user_id, req.reason, request)}


@router.post("/users/{user_id}/unban")
def unban_user(user_id: str, request: Request):
    _get_admin(request)
    store = users.get_user_store()
    target = store.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    updated = store.unban_user(user_id)
    global _flag_cache
    _flag_cache = None
    audit.audit_from_request(
        "user.unbanned", request, target_type="user", target_id=user_id, details={"email": target.email}
    )
    return {"user": updated.to_dict() if updated else target.to_dict()}


def _top_users(store, since: float) -> list[dict]:
    """Rank users by GPU time over the window.

    Usage source: the job queue history (completed/failed/cancelled jobs plus
    running ones), because jobs carry ``submitted_by`` and timestamps.
    ck.gpu_credits and the credits ledger are per org and cumulative, so they
    cannot be attributed to a user or a time window. Per user and window:
    ``jobs`` is the job count, ``frames`` is total_frames (current_frame for
    unfinished jobs) and ``credits_used`` is GPU-seconds (completed_at -
    started_at, or now - started_at for running jobs; jobs without an
    end time count as 0), the same quantity credit tracking records on
    completion. History is bounded by the queue's history cap, so very old
    activity may be missing.
    """
    try:
        from ..deps import get_queue

        queue = get_queue()
        jobs = list(queue.running_jobs) + list(queue.history_snapshot)
    except Exception:
        logger.warning("overview: job usage unavailable", exc_info=True)
        return []

    now = time.time()
    agg: dict[str, dict] = {}
    for j in jobs:
        uid = j.submitted_by
        stamp = j.completed_at or j.started_at
        if not uid or not stamp or stamp < since:
            continue
        finished = j.status.value == "completed"
        # Cancelled and failed jobs have no end time, so their GPU time is unknown.
        end = j.completed_at or (now if j.status.value == "running" else 0)
        secs = max(0.0, end - j.started_at) if j.started_at else 0.0
        a = agg.setdefault(uid, {"jobs": 0, "frames": 0, "credits_used": 0.0})
        a["jobs"] += 1
        a["frames"] += int(j.total_frames if finished else j.current_frame) or 0
        a["credits_used"] += secs

    ranked = sorted(agg.items(), key=lambda kv: (kv[1]["credits_used"], kv[1]["frames"], kv[1]["jobs"]), reverse=True)
    out = []
    for uid, a in ranked:
        rec = store.get_user(uid)
        if rec is None:
            continue
        out.append({"user": rec.to_dict(), **a, "credits_used": round(a["credits_used"], 1)})
        if len(out) >= _TOP_USERS:
            break
    return out


def flagged_accounts(store, now: float | None = None) -> tuple[list[tuple], dict]:
    """Return ``([(user, flags), ...], coverage)`` for accounts that look suspicious.

    Banned users are neither flagged nor used as related accounts. Results are
    cached briefly because every account has to be compared.
    """
    now = time.time() if now is None else now
    all_users = store.list_users()
    candidates = [u for u in all_users if not u.banned]
    by_id = {u.user_id: u for u in candidates}
    key = _flag_cache_key(all_users)
    global _flag_cache
    cached = _flag_cache
    if cached is not None and cached[0] == key and now - cached[1] < _FLAG_CACHE_TTL:
        flagged_map, coverage = cached[2]
    else:
        infos = [AccountInfo(u.user_id, u.email, u.name, u.signed_up_at) for u in candidates]
        flagged_map, coverage = flag_accounts(infos, now=now, with_metadata=True)
        _flag_cache = (key, now, (flagged_map, coverage))
    return [(by_id[uid], flags) for uid, flags in flagged_map.items() if flags and uid in by_id], coverage


@router.get("/users/overview")
def users_overview(days: int = Query(30, ge=1, le=365)):
    store = users.get_user_store()
    now = time.time()
    week_ago = now - 7 * _DAY

    counts = {
        "total": store.count_users(),
        "pending": store.count_users(status="pending"),
        "banned": store.count_users(status="banned"),
        "new_7d": store.count_users(since=week_ago),
    }
    new_accounts = [u.to_dict() for u in store.list_users(since=week_ago, limit=_NEW_ACCOUNTS)]

    flagged_users, coverage = flagged_accounts(store, now)
    flagged = [
        {
            "user": rec.to_dict(),
            "reasons": [
                {"code": f.code, "detail": f.detail, "related_user_ids": list(f.related_user_ids)} for f in flags
            ],
        }
        for rec, flags in flagged_users
    ]

    return {
        "counts": counts,
        "top_users": _top_users(store, now - days * _DAY),
        "new_accounts": new_accounts,
        "flagged": flagged,
        **coverage,
    }
