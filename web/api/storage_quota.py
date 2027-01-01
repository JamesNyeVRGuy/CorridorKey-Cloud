"""Per-org storage quotas (CRKY-15).

Tracks disk usage per org and enforces configurable quotas.
Upload endpoints check remaining quota before accepting files.

The team quota belongs to the owner: all team orgs of one owner share it, so
more orgs don't mean more storage. An org with its own quota set by an admin
is counted on its own, and so is the personal org.
"""

from __future__ import annotations

import logging
import os
import threading
import time

from fastapi import HTTPException, Request

from . import distributed
from .auth import AUTH_ENABLED, get_current_user
from .org_isolation import get_base_clips_dir, resolve_org_id
from .orgs import get_org_store

logger = logging.getLogger(__name__)

# Default quotas in bytes
_GB = 1024**3
DEFAULT_PERSONAL_QUOTA = int(os.environ.get("CK_QUOTA_PERSONAL_GB", "50").strip()) * _GB
DEFAULT_TEAM_QUOTA = int(os.environ.get("CK_QUOTA_TEAM_GB", "200").strip()) * _GB

# Disk usage cache: {org_id: (timestamp, bytes)}
_usage_cache: dict[str, tuple[float, int]] = {}
_CACHE_TTL = 30  # seconds — recompute at most every 30s
_CACHE_MAX_SIZE = 500  # max org entries before eviction
_CACHE_EVICT_AGE = 300  # evict entries older than 5 minutes
_REDIS_WARN_INTERVAL = 60.0  # seconds between repeated Redis error warnings
_last_redis_warn: float | None = None
_redis_warn_lock = threading.Lock()
# Max concurrent uploads per user
_MAX_CONCURRENT_UPLOADS = int(os.environ.get("CK_MAX_CONCURRENT_UPLOADS", "3").strip())
_UPLOAD_SLOT_TIMEOUT = 300  # without Redis: auto-release slots after 5 minutes
_upload_semaphore = distributed.SharedSemaphore("upload", local_timeout=_UPLOAD_SLOT_TIMEOUT)


def _usage_key(org_id: str) -> str:
    return f"ck:quota:usage:{org_id}"


def _warn_redis_error(action: str, org_id: str, exc: Exception) -> None:
    global _last_redis_warn
    now = time.monotonic()
    with _redis_warn_lock:
        if _last_redis_warn is not None and now - _last_redis_warn < _REDIS_WARN_INTERVAL:
            return
        _last_redis_warn = now
    logger.warning("Redis %s failed for usage cache (%s); using local cache: %s", action, org_id, exc)


def _evict_stale_cache() -> None:
    """Remove cache entries older than _CACHE_EVICT_AGE, or oldest if over _CACHE_MAX_SIZE."""
    now = time.time()
    # Remove stale entries
    stale = [k for k, (ts, _) in _usage_cache.items() if now - ts > _CACHE_EVICT_AGE]
    for k in stale:
        del _usage_cache[k]
    # If still over max, evict oldest
    while len(_usage_cache) > _CACHE_MAX_SIZE:
        oldest_key = min(_usage_cache, key=lambda k: _usage_cache[k][0])
        del _usage_cache[oldest_key]


_QUOTA_EXCLUDED_DIRS = frozenset({".preview_cache", ".cache"})


def get_org_disk_usage(org_id: str) -> int:
    """Calculate total disk usage for an org in bytes. Cached for 30s."""
    now = time.time()
    client = distributed.shared_client()
    redis_ok = client is not None
    if client is not None:
        try:
            raw = client.get(_usage_key(org_id))
        except Exception as exc:
            _warn_redis_error("get", org_id, exc)
            redis_ok = False
        else:
            if raw is not None:
                try:
                    return int(raw)
                except (TypeError, ValueError) as exc:
                    _warn_redis_error("parse", org_id, exc)

    if not redis_ok:
        cached = _usage_cache.get(org_id)
        if cached and now - cached[0] < _CACHE_TTL:
            return cached[1]

    base = get_base_clips_dir()
    if not base:
        return 0
    org_dir = os.path.join(base, org_id)
    if not os.path.isdir(org_dir):
        return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(org_dir):
        dirnames[:] = [d for d in dirnames if d not in _QUOTA_EXCLUDED_DIRS]
        for f in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass

    if redis_ok:
        try:
            client.set(_usage_key(org_id), str(total), ex=_CACHE_TTL)
        except Exception as exc:
            _warn_redis_error("set", org_id, exc)
            redis_ok = False
    if not redis_ok:
        # Evict stale entries before adding new ones
        if len(_usage_cache) >= _CACHE_MAX_SIZE:
            _evict_stale_cache()
        _usage_cache[org_id] = (now, total)
    return total


def invalidate_usage_cache(org_id: str) -> None:
    """Clear cached usage after upload completes."""
    _usage_cache.pop(org_id, None)
    client = distributed.shared_client()
    if client is not None:
        try:
            client.delete(_usage_key(org_id))
        except Exception as exc:
            _warn_redis_error("delete", org_id, exc)


def get_org_quota(org_id: str) -> int:
    """Get the quota for an org in bytes.

    Checks for a per-org override in settings, then falls back to
    defaults based on org type (personal vs team).
    """
    from .database import get_storage

    storage = get_storage()
    overrides = storage.get_setting("storage_quotas", {})
    if org_id in overrides:
        return int(overrides[org_id]) * _GB

    org_store = get_org_store()
    org = org_store.get_org(org_id)
    if org and org.personal:
        return DEFAULT_PERSONAL_QUOTA
    return DEFAULT_TEAM_QUOTA


def get_quota_orgs(org_id: str) -> list[str]:
    """The orgs whose files count against this org's quota, itself first."""
    from .database import get_storage

    overrides = get_storage().get_setting("storage_quotas", {})
    store = get_org_store()
    org = store.get_org(org_id)
    if org is None or org.personal or org_id in overrides:
        return [org_id]
    return [org_id] + [
        o.org_id
        for o in store.list_owned_orgs(org.owner_id, include_deleted=True)
        if o.org_id != org_id and not o.personal and (o.deleted_at is not None or o.org_id not in overrides)
    ]


def get_org_storage_info(org_id: str) -> dict:
    """Get storage usage and quota info for an org."""
    used = get_org_disk_usage(org_id)
    quota = get_org_quota(org_id)
    sharing = get_quota_orgs(org_id)
    others = sharing[1:]
    other_usage = {oid: get_org_disk_usage(oid) for oid in others}
    counted = used + sum(other_usage.values())
    deleted_bytes = 0
    if others:
        store = get_org_store()
        org = store.get_org(org_id)
        if org is not None:
            deleted_ids = {
                o.org_id for o in store.list_owned_orgs(org.owner_id, include_deleted=True) if o.deleted_at is not None
            }
            deleted_bytes = sum(b for oid, b in other_usage.items() if oid in deleted_ids)
    return {
        "org_id": org_id,
        "used_bytes": used,
        "used_gb": round(used / _GB, 2),
        "quota_bytes": quota,
        "quota_gb": round(quota / _GB, 1),
        "remaining_bytes": max(0, quota - counted),
        "remaining_gb": round(max(0, quota - counted) / _GB, 2),
        "percent_used": round(counted / quota * 100, 1) if quota > 0 else 0,
        # Other team orgs of the same owner that share the quota, and the total they use together
        "shared_with": len(sharing) - 1,
        "shared_used_gb": round(counted / _GB, 2),
        "deleted_gb": round(deleted_bytes / _GB, 2),
    }


def check_storage_quota(request: Request, additional_bytes: int = 0) -> None:
    """Check if the org this upload goes to has sufficient storage quota.

    Also enforces max concurrent uploads per user.
    Raises HTTP 413 if over quota, 429 if too many concurrent uploads.
    No-op when auth is disabled.
    """
    if not AUTH_ENABLED:
        return

    user = get_current_user(request)
    if not user:
        return
    if user.is_admin:
        return

    org_id = resolve_org_id(request)
    if not org_id:
        return  # No org — no quota to check, no slot to track

    # Concurrent upload limit (after org check to avoid slot leak for org-less users)
    if _MAX_CONCURRENT_UPLOADS > 0:
        slot_id = _upload_semaphore.acquire(user.user_id, _MAX_CONCURRENT_UPLOADS)
        if slot_id is None:
            raise HTTPException(
                status_code=429,
                detail=f"Too many concurrent uploads (max {_MAX_CONCURRENT_UPLOADS}). "
                "Wait for current uploads to finish.",
            )
        request.state.upload_slot = slot_id
        _upload_semaphore.keep_alive(user.user_id, slot_id)

    # The caller only releases after this returns, so release here on any failure
    try:
        sharing = get_quota_orgs(org_id)
        used = sum(get_org_disk_usage(oid) for oid in sharing)
        quota = get_org_quota(org_id)

        if used + additional_bytes > quota:
            used_gb = round(used / _GB, 1)
            quota_gb = round(quota / _GB, 1)
            raise HTTPException(
                status_code=413,
                detail=f"Storage quota exceeded: {used_gb} GB used of {quota_gb} GB"
                f"{' across all team organizations with the same owner' if len(sharing) > 1 else ''}. "
                f"Delete clips or contact an admin to increase your quota.",
            )
    except BaseException:
        _release_upload_slot(request, user.user_id)
        raise


def _release_upload_slot(request: Request, user_id: str) -> None:
    """Release the upload slot taken by this request, if any."""
    slot_id = getattr(request.state, "upload_slot", None)
    if slot_id:
        request.state.upload_slot = None
        _upload_semaphore.release(user_id, slot_id)


def finish_upload(request: Request) -> None:
    """Call after an upload completes to release the slot and invalidate cache.

    Should be called in a finally block in upload endpoints.
    """
    if not AUTH_ENABLED:
        return
    user = get_current_user(request)
    if not user or user.is_admin:
        return
    _release_upload_slot(request, user.user_id)
    # Invalidate cached disk usage so next check is fresh
    org_id = resolve_org_id(request)
    if org_id:
        invalidate_usage_cache(org_id)
