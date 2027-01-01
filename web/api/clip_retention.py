"""Automatic clip cleanup based on tier-based retention policy (CRKY-115).

Runs as a background daemon thread. Scans org directories periodically,
deletes expired clips based on the org owner's tier. Uses a distributed
Redis lock for multi-instance safety.

Configurable via admin API:
    GET /api/admin/retention   — read current policy
    PUT /api/admin/retention   — update policy

Delete modes:
    outputs_only — remove Output/ (FG, Matte, Processed, Comp). Keep Source/, Frames/.
    full         — remove entire clip + empty project folder.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime

from backend.project import read_project_json

logger = logging.getLogger(__name__)

_LOCK_KEY = "ck:lock:cleanup"
_SETTINGS_KEY = "clip_retention_policy"
_LOCK_TTL_MS = 55000
# Stands in for the Redis lock on single-instance deployments.
_local_lock = threading.Lock()

_DEFAULT_RETENTION = {
    "pending": 7,
    "member": 30,
    "contributor": 90,
    "org_admin": 90,
    "platform_admin": -1,
}


def never_stop() -> bool:
    """Default ``should_stop`` for work that runs without a lock lease."""
    return False


@dataclass
class RetentionPolicy:
    enabled: bool = True
    retention_days: dict[str, int] = field(default_factory=lambda: dict(_DEFAULT_RETENTION))
    delete_mode: str = "outputs_only"  # "outputs_only" or "full"
    check_interval: int = 3600  # seconds

    def days_for_tier(self, tier: str) -> int:
        return self.retention_days.get(tier, self.retention_days.get("member", 30))


def _policy_from_dict(raw: dict) -> RetentionPolicy:
    return RetentionPolicy(
        enabled=raw.get("enabled", True),
        retention_days=raw.get("retention_days", dict(_DEFAULT_RETENTION)),
        delete_mode=raw.get("delete_mode", "outputs_only"),
        check_interval=raw.get("check_interval", 3600),
    )


def get_retention_policy() -> RetentionPolicy:
    """Load the retention policy from the DB, or return defaults."""
    import json

    from .database import get_pg_conn

    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute("SELECT policy FROM ck.clip_retention_policy WHERE id = 'default'")
            row = cur.fetchone()
            cur.close()
            if row and isinstance(row[0], dict):
                return _policy_from_dict(row[0])
            if row and isinstance(row[0], str):
                try:
                    return _policy_from_dict(json.loads(row[0]))
                except ValueError:
                    pass
            return RetentionPolicy()

    from .database import get_storage

    raw = get_storage().get_setting(_SETTINGS_KEY)
    if raw and isinstance(raw, dict):
        return _policy_from_dict(raw)
    return RetentionPolicy()


def set_retention_policy(policy: RetentionPolicy) -> None:
    """Save the retention policy. Atomic UPSERT on the singleton row."""
    import json

    from .database import get_pg_conn

    payload = json.dumps(asdict(policy))

    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO ck.clip_retention_policy (id, policy, updated_at)
                   VALUES ('default', %s::jsonb, NOW())
                   ON CONFLICT (id) DO UPDATE SET
                       policy = EXCLUDED.policy,
                       updated_at = NOW()""",
                (payload,),
            )
            cur.close()
            return

    from .database import get_storage

    get_storage().set_setting(_SETTINGS_KEY, asdict(policy))


def _get_clip_created_at(
    clip_root: str,
    project_dir: str | None,
    *,
    project_data: dict | None = None,
) -> float | None:
    """Get clip creation time as unix seconds from project.json 'created' or dir mtime."""
    if project_dir:
        data = read_project_json(project_dir) if project_data is None else project_data
        if data and data.get("created"):
            try:
                created = datetime.fromisoformat(data["created"])
                # Naive local time only; aware strings raise TypeError against datetime.now().
                if created.tzinfo is None:
                    return created.timestamp()
            except (ValueError, TypeError):
                pass
    try:
        return os.stat(clip_root).st_mtime
    except OSError:
        return None


def _get_clip_age_days(clip_root: str, project_dir: str | None) -> float:
    """Get clip age in days. Uses project.json 'created' field, falls back to dir mtime."""
    created_at = _get_clip_created_at(clip_root, project_dir)
    if created_at is None:
        return 0
    return (time.time() - created_at) / 86400


def _get_org_tier(org_id: str) -> str:
    """Get the retention tier for an org (based on owner's tier)."""
    try:
        from .orgs import get_org_store
        from .users import get_user_store

        org = get_org_store().get_org(org_id)
        if org is None:
            return "member"
        user = get_user_store().get_user(org.owner_id)
        return user.tier if user else "member"
    except Exception:
        return "member"


def _find_project_dir(clip_root: str) -> str | None:
    """Find the project directory for a clip (parent of clips/ dir)."""
    parent = os.path.dirname(clip_root)
    if os.path.basename(parent) == "clips":
        return os.path.dirname(parent)
    return None


def retention_policy_for_tier(tier: str, policy: RetentionPolicy) -> dict | None:
    """Return ``{"deletes": "outputs" | "clip", "days": N}`` for *tier*, or None."""
    if not policy.enabled:
        return None
    max_days = policy.days_for_tier(tier)
    if isinstance(max_days, bool) or not isinstance(max_days, int) or max_days < 0:
        return None
    deletes = "clip" if policy.delete_mode == "full" else "outputs"
    return {"deletes": deletes, "days": max_days}


def get_clip_retention(
    clip_root: str,
    tier: str,
    policy: RetentionPolicy,
    *,
    project_dir: str | None = None,
    project_data: dict | None = None,
) -> dict | None:
    """Return ``{"deletes": "outputs" | "clip", "delete_at": float}`` or None.

    Shared by API responses and ``cleanup_once`` so notices match real deletions.
    """
    rule = retention_policy_for_tier(tier, policy)
    if rule is None:
        return None
    if project_dir is None:
        project_dir = _find_project_dir(clip_root)
    created_at = _get_clip_created_at(clip_root, project_dir, project_data=project_data)
    if created_at is None:
        return None
    return {
        "deletes": rule["deletes"],
        "delete_at": created_at + rule["days"] * 86400,
    }


class RetentionContext:
    """Loads retention policy once and caches org tiers for a single request."""

    def __init__(self, policy: RetentionPolicy | None, default_org_id: str | None = None):
        self.policy = policy
        self.default_org_id = default_org_id
        self._tier_cache: dict[str, str] = {}

    def tier_for_org(self, org_id: str | None) -> str:
        if not org_id:
            return "member"
        if org_id not in self._tier_cache:
            self._tier_cache[org_id] = _get_org_tier(org_id)
        return self._tier_cache[org_id]

    def policy_for_org(self, org_id: str | None = None) -> dict | None:
        if self.policy is None:
            return None
        return retention_policy_for_tier(self.tier_for_org(org_id or self.default_org_id), self.policy)

    def for_clip(
        self,
        clip_root: str,
        *,
        org_id: str | None = None,
        project_dir: str | None = None,
        project_data: dict | None = None,
    ) -> dict | None:
        if self.policy is None:
            return None
        target_org = org_id or self.default_org_id
        return get_clip_retention(
            clip_root,
            self.tier_for_org(target_org),
            self.policy,
            project_dir=project_dir,
            project_data=project_data,
        )


def load_retention_context(org_id: str | None = None) -> RetentionContext:
    """Load retention policy once for a request; log and return null notices on failure."""
    try:
        policy = get_retention_policy()
    except Exception:
        logger.warning("Failed to load retention policy; returning null retention notices", exc_info=True)
        return RetentionContext(None, default_org_id=org_id)
    return RetentionContext(policy, default_org_id=org_id)


def _delete_clip_outputs(clip_root: str, *, base_clips_dir: str | None = None) -> int:
    """Delete Output/ and output-pass preview caches. Returns bytes freed."""
    from .preview_cache import remove_output_preview_caches

    output_dir = os.path.join(clip_root, "Output")
    if not os.path.isdir(output_dir):
        return 0
    freed = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fns in os.walk(output_dir) for f in fns)
    shutil.rmtree(output_dir)
    freed += remove_output_preview_caches(clip_root, base_clips_dir=base_clips_dir)
    return freed


def _delete_clip_full(clip_root: str) -> int:
    """Delete entire clip directory. Cleans up empty project. Returns bytes freed."""
    freed = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fns in os.walk(clip_root) for f in fns)
    shutil.rmtree(clip_root)

    # Clean up empty project folder
    parent = os.path.dirname(clip_root)
    if os.path.basename(parent) == "clips" and os.path.isdir(parent):
        remaining = [d for d in os.listdir(parent) if not d.startswith(".")]
        if not remaining:
            project_dir = os.path.dirname(parent)
            shutil.rmtree(project_dir)
            logger.info(f"Removed empty project: {project_dir}")

    return freed


def _sweep_cas_dir(cas_dir: str, org_id: str) -> tuple[int, int]:
    """Sweep a per-org CAS directory for orphaned entries.

    Uses a tombstone-based TTL: first sweep marks orphans (nlink==1) with a
    ``.{name}.orphan`` file; subsequent sweeps reap entries whose tombstone
    is older than 1 hour.

    Note: reap latency is at least ~2 sweep cycles one to create the
    tombstone, one to check it after TTL.  With the default
    ``check_interval=3600`` and a 1-hour TTL, expect ~2 hours minimum
    between "last hardlink removed" and "bytes reclaimed"

    Returns:
        (bytes_freed, files_removed)
    """
    freed_total = 0
    removed = 0

    for fname in os.listdir(cas_dir):
        if fname.startswith(".") or fname.endswith(".probe"):
            continue
        path = os.path.join(cas_dir, fname)
        tombstone = os.path.join(cas_dir, f".{fname}.orphan")
        try:
            st = os.stat(path)
            if st.st_nlink == 1:
                if not os.path.exists(tombstone):
                    with open(tombstone, "w") as f:
                        f.write("")
                    continue

                tomb_mtime = os.stat(tombstone).st_mtime
                if time.time() - tomb_mtime > 3600:
                    # Atomic check-and-remove: hardlink to a probe path,
                    # then re-check nlink. If a concurrent upload linked
                    # onto the CAS entry between our stat and now, nlink
                    # will be >2 and we abort instead of deleting live data.
                    probe = path + f".{uuid.uuid4().hex}.probe"
                    try:
                        os.link(path, probe)
                    except OSError:
                        continue
                    try:
                        real_nlink = os.stat(probe).st_nlink
                        if real_nlink == 2:
                            freed = os.stat(probe).st_size
                            os.remove(path)
                            os.remove(tombstone)
                            freed_total += freed
                            removed += 1
                            logger.info(f"Cleaned up CAS file: {fname} in org {org_id} ({freed} bytes)")
                        else:
                            logger.debug(f"CAS file {fname} re-linked (nlink={real_nlink}), skipping reap")
                            if os.path.exists(tombstone):
                                os.remove(tombstone)
                    finally:
                        try:
                            os.remove(probe)
                        except OSError:
                            pass
            else:
                if os.path.exists(tombstone):
                    os.remove(tombstone)
        except FileNotFoundError:
            if os.path.exists(tombstone):
                try:
                    os.remove(tombstone)
                except OSError:
                    pass
        except Exception:
            logger.warning(f"Failed to stat/remove CAS file {path}", exc_info=True)

    # Clean up orphaned tombstones whose CAS files no longer exist
    for fname in os.listdir(cas_dir):
        if fname.startswith(".") and fname.endswith(".orphan"):
            cas_name = fname[1 : -len(".orphan")]
            if not os.path.exists(os.path.join(cas_dir, cas_name)):
                try:
                    os.remove(os.path.join(cas_dir, fname))
                except OSError:
                    pass

    return freed_total, removed


def cleanup_once(
    base_clips_dir: str,
    *,
    stats: dict | None = None,
    should_stop: Callable[[], bool] = never_stop,
) -> dict[str, list[str]]:
    """Scan all orgs and delete expired clips. Returns {org_id: [deleted_clip_names]}.

    *stats*, when given, is filled as the run progresses with ``bytes_freed``,
    ``attempted``, ``deleted`` and ``errors``. *should_stop* is checked between
    orgs and clips.
    """
    from backend.clip_state import scan_clips_dir

    from .storage_quota import invalidate_usage_cache
    from .ws import manager

    policy = get_retention_policy()
    if not policy.enabled:
        return {}

    if not os.path.isdir(base_clips_dir):
        return {}

    stats = {} if stats is None else stats
    stats.update(bytes_freed=0, attempted=0, deleted=0, errors=[])
    result: dict[str, list[str]] = {}
    total_freed = 0
    cas_removed = 0

    for org_id in os.listdir(base_clips_dir):
        if should_stop():
            break
        org_dir = os.path.join(base_clips_dir, org_id)
        if not os.path.isdir(org_dir) or org_id.startswith("."):
            continue

        cas_dir = os.path.join(org_dir, ".cas")
        if os.path.isdir(cas_dir):
            freed, removed = _sweep_cas_dir(cas_dir, org_id)
            total_freed += freed
            stats["bytes_freed"] += freed
            cas_removed += removed

        tier = _get_org_tier(org_id)
        rule = retention_policy_for_tier(tier, policy)
        if rule is None:
            continue  # unlimited retention

        try:
            clips = scan_clips_dir(org_dir, allow_standalone_videos=False)
        except Exception as e:
            stats["errors"].append(f"scan failed for org {org_id}: {type(e).__name__}")
            logger.warning(f"Failed to scan org {org_id} for cleanup", exc_info=True)
            continue

        deleted_names: list[str] = []
        for clip in clips:
            project_dir = _find_project_dir(clip.root_path)
            decision = get_clip_retention(clip.root_path, tier, policy, project_dir=project_dir)
            now = time.time()

            if decision is None or now <= decision["delete_at"]:
                continue
            if should_stop():
                break

            try:
                if decision["deletes"] == "clip" or os.path.isdir(os.path.join(clip.root_path, "Output")):
                    stats["attempted"] += 1
                if decision["deletes"] == "clip":
                    freed = _delete_clip_full(clip.root_path)
                else:
                    freed = _delete_clip_outputs(clip.root_path, base_clips_dir=base_clips_dir)

                if freed > 0:
                    total_freed += freed
                    stats["bytes_freed"] += freed
                    stats["deleted"] += 1
                    deleted_names.append(clip.name)
                    age_days = (now - (decision["delete_at"] - rule["days"] * 86400)) / 86400
                    logger.info(
                        f"Cleanup: deleted {'clip' if decision['deletes'] == 'clip' else 'outputs'} "
                        f"'{clip.name}' in org {org_id} (age={age_days:.0f}d, freed={freed / 1e6:.1f}MB)"
                    )
                    manager.send_clip_deleted(clip.name, org_id=org_id)
            except Exception as e:
                stats["errors"].append(f"delete failed for '{clip.name}' in org {org_id}: {type(e).__name__}")
                logger.warning(f"Failed to delete clip '{clip.name}' in org {org_id}", exc_info=True)

        if deleted_names:
            result[org_id] = deleted_names
            invalidate_usage_cache(org_id)

    if total_freed > 0:
        clip_count = sum(len(v) for v in result.values())
        parts = []
        if clip_count:
            parts.append(f"{clip_count} clips")
        if cas_removed:
            parts.append(f"{cas_removed} CAS files")
        summary = ", ".join(parts) if parts else "orphaned data"
        logger.info(f"Cleanup cycle complete: freed {total_freed / 1e9:.2f}GB across {summary}")

    return result


def _acquire_lock(ttl_ms: int = _LOCK_TTL_MS) -> str | None:
    """Acquire distributed cleanup lock. Returns token or None."""
    from .redis_client import get_redis, is_redis_configured

    r = get_redis() if is_redis_configured() else None
    if r is None:
        return "local" if _local_lock.acquire(blocking=False) else None
    token = uuid.uuid4().hex
    if r.set(_LOCK_KEY, token, nx=True, px=ttl_ms):
        return token
    return None


def _release_lock(token: str) -> None:
    """Release the distributed cleanup lock."""
    from .redis_client import get_redis, is_redis_configured

    if token == "local":
        if _local_lock.locked():
            _local_lock.release()
        return
    r = get_redis() if is_redis_configured() else None
    if r is None:
        return
    # Safe release: only delete if we still own it
    lua = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"
    try:
        r.eval(lua, 1, _LOCK_KEY, token)
    except Exception:
        logger.debug("Failed to release cleanup lock", exc_info=True)


class _LockLease:
    """Tracks whether a held cleanup lock is still ours."""

    def __init__(self, ttl_seconds: float | None):
        self._ttl = ttl_seconds  # None: process-local lock, which cannot expire
        self._lost = threading.Event()
        self.done = threading.Event()
        self.renewed_at = time.monotonic()

    def mark_lost(self) -> None:
        self._lost.set()

    def lost(self) -> bool:
        """True once renewal failed or the TTL passed without a renewal. Stays true."""
        if self._ttl is not None and time.monotonic() - self.renewed_at > self._ttl:
            self.mark_lost()
        return self._lost.is_set()

    def stop(self) -> None:
        self.done.set()


def _keep_lock_alive(token: str, ttl_ms: int = _LOCK_TTL_MS) -> _LockLease:
    """Renew the Redis lock while a long run holds it. Call ``stop()`` when finished."""
    from .redis_client import get_redis

    if token == "local":
        return _LockLease(None)
    lease = _LockLease(ttl_ms / 1000)

    def _renew() -> None:
        lua = (
            "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('PEXPIRE', KEYS[1], ARGV[2]) end return 0"
        )
        while not lease.done.wait(ttl_ms / 3000):
            started = time.monotonic()
            try:
                renewed = bool(get_redis().eval(lua, 1, _LOCK_KEY, token, ttl_ms))
            except Exception:
                logger.warning("Failed to renew cleanup lock", exc_info=True)
                renewed = False
            if not renewed:
                if not lease.done.is_set():
                    logger.warning("Cleanup lock lost; stopping the current run")
                    lease.mark_lost()
                return
            lease.renewed_at = started

    threading.Thread(target=_renew, daemon=True, name="cleanup-lock-renew").start()
    return lease


def is_cleanup_running() -> bool:
    """True while any instance holds the cleanup lock."""
    from .redis_client import get_redis, is_redis_configured

    r = get_redis() if is_redis_configured() else None
    if r is None:
        return _local_lock.locked()
    return bool(r.exists(_LOCK_KEY))


def cleanup_loop(base_clips_dir: str, stop_event: threading.Event) -> None:
    """Background thread: run cleanup on interval."""
    from .cache_runs import run_retention, run_sweep

    logger.info("Clip cleanup daemon started")
    while not stop_event.is_set():
        try:
            policy = get_retention_policy()
        except Exception:
            logger.warning("Failed to load retention policy; using defaults for the interval", exc_info=True)
            policy = RetentionPolicy()
        stop_event.wait(policy.check_interval)
        if stop_event.is_set():
            break

        token = _acquire_lock()
        if token is None:
            logger.debug("Cleanup lock held by another run, skipping")
            continue
        lease = _keep_lock_alive(token)
        try:
            run_retention(base_clips_dir, should_stop=lease.lost)
            if not lease.lost():
                run_sweep(base_clips_dir, should_stop=lease.lost)
        except Exception:
            logger.exception("Clip cleanup error")
        finally:
            lease.stop()
            _release_lock(token)


def start_cleanup(base_clips_dir: str, stop_event: threading.Event) -> threading.Thread:
    """Start the cleanup daemon thread."""
    thread = threading.Thread(
        target=cleanup_loop,
        args=(base_clips_dir, stop_event),
        daemon=True,
        name="clip-cleanup",
    )
    thread.start()
    return thread
