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

import hashlib
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import partial

from backend.project import read_project_json, read_retention_stamp, stamp_retention

logger = logging.getLogger(__name__)

_LOCK_KEY = "ck:lock:cleanup"
_SETTINGS_KEY = "clip_retention_policy"
_LOCK_TTL_MS = 55000
# Stands in for the Redis lock on single-instance deployments.
_local_lock = threading.Lock()
# A job keeps its clip's files this long at most. The reaper ends stuck running jobs
# much sooner, but a job that no node can take stays queued.
_JOB_HOLD_SECONDS = 7 * 86400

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


def _get_retention_start(
    clip_root: str,
    project_dir: str | None,
    *,
    project_data: dict | None = None,
) -> float | None:
    """The date the retention days count from: the project date, or a later add or keying."""
    created_at = _get_clip_created_at(clip_root, project_dir, project_data=project_data)
    if created_at is None:
        return None
    stamp = read_retention_stamp(clip_root)
    return created_at if stamp is None else max(created_at, stamp)


def hold_retention_for_move(clip_root: str) -> None:
    """Save the clip's current start date, so moving it cannot bring its deletion forward.

    Raises OSError if it cannot be saved.
    """
    start = _get_retention_start(clip_root, _find_project_dir(clip_root))
    if start is not None and not stamp_retention(clip_root, start):
        raise OSError(f"Could not save the cleanup date for {clip_root}")


def _get_clip_age_days(clip_root: str, project_dir: str | None) -> float:
    """Get clip age in days. Uses project.json 'created' field, falls back to dir mtime."""
    created_at = _get_clip_created_at(clip_root, project_dir)
    if created_at is None:
        return 0
    return (time.time() - created_at) / 86400


def _get_org_tier(org_id: str) -> str | None:
    """Get the retention tier for an org (based on owner's tier), or None if soft-deleted."""
    try:
        from .orgs import get_org_store
        from .users import get_user_store

        org = get_org_store().get_org(org_id, include_deleted=True)
        if org is None:
            return "member"
        if org.deleted_at is not None:
            return None
        user = get_user_store().get_user(org.owner_id)
        return user.tier if user else "member"
    except Exception:
        return "member"


def _find_project_dir(clip_root: str) -> str | None:
    """Find the project directory for a clip (parent of clips/ dir)."""
    from backend.project import loose_clip_project

    return loose_clip_project(clip_root)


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
    start = _get_retention_start(clip_root, project_dir, project_data=project_data)
    if start is None:
        return None
    return {
        "deletes": rule["deletes"],
        "delete_at": start + rule["days"] * 86400,
    }


def _first_seen(job_id: str) -> float:
    """When cleanup first met a job saved before jobs carried a time. Stored once."""
    from .database import get_storage

    storage = get_storage()
    key = f"job_first_seen:{job_id}"
    storage.add_setting(key, time.time())
    return float(storage.get_setting(key, strict=True))


def _has_job(org_id: str, clip_name: str) -> bool:
    """True while a queued or running job may use the clip's files. Raises if that cannot be read."""
    from backend.job_queue import JobStatus

    from .deps import get_queue

    queue = get_queue()
    # Queued is read twice: a job can move between queued and running in between.
    jobs = [*queue.queue_snapshot, *queue.running_jobs, *queue.queue_snapshot]
    oldest = time.time() - _JOB_HOLD_SECONDS
    for job in jobs:
        # Without logins, jobs carry no org.
        if job.clip_name != clip_name or job.org_id not in (org_id, None, ""):
            continue
        since = job.started_at if job.status == JobStatus.RUNNING else job.queued_at
        if (since or _first_seen(job.id)) > oldest:
            return True
    return False


def _is_due(
    clip_root: str, org_id: str, clip_name: str, tier: str, policy: RetentionPolicy, project_dir: str | None
) -> bool:
    """Check again right before deleting: a job may have started or finished during the sweep."""
    # Jobs first: a keying saves its date before it stops counting as running.
    if _has_job(org_id, clip_name):
        return False
    decision = get_clip_retention(clip_root, tier, policy, project_dir=project_dir)
    return decision is not None and time.time() > decision["delete_at"]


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


def _delete_clip_outputs(
    clip_root: str,
    *,
    base_clips_dir: str | None = None,
    cache_freed: list[int] | None = None,
    still_due: Callable[[], bool] | None = None,
) -> int:
    """Delete Output/ and output-pass preview caches. Returns bytes freed.

    The preview cache share of that total is also appended to *cache_freed*.
    """
    from .preview_cache import remove_output_preview_caches

    output_dir = os.path.join(clip_root, "Output")
    if not os.path.isdir(output_dir):
        return 0
    freed = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fns in os.walk(output_dir) for f in fns)
    if still_due is not None and not still_due():
        return 0
    shutil.rmtree(output_dir)
    cache_bytes = remove_output_preview_caches(clip_root, base_clips_dir=base_clips_dir)
    freed += cache_bytes
    if cache_freed is not None:
        cache_freed.append(cache_bytes)
    return freed


def _delete_clip_full(clip_root: str, *, still_due: Callable[[], bool] | None = None) -> int:
    """Delete entire clip directory. Cleans up empty project. Returns bytes freed."""
    freed = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fns in os.walk(clip_root) for f in fns)
    if still_due is not None and not still_due():
        return 0
    shutil.rmtree(clip_root)
    from backend.project import project_has_content

    project = _find_project_dir(clip_root)
    if project is None or project_has_content(project):  # not a loose clip, or others remain
        return freed

    # Clean up empty project folder
    parent = os.path.dirname(clip_root)
    if os.path.basename(parent) == "clips" and os.path.isdir(parent):
        project_dir = os.path.dirname(parent)
        remaining = [d for d in os.listdir(parent) if not d.startswith(".")]
        folders = os.path.join(project_dir, "folders")
        if os.path.isdir(folders):  # clips in folders keep the project too
            remaining += [
                c for f in os.scandir(folders) if f.is_dir() for c in os.listdir(f.path) if not c.startswith(".")
            ]
        if not remaining:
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
    ``cache_bytes_freed`` (preview cache only), ``attempted``, ``deleted`` and
    ``errors``. *should_stop* is checked between orgs and clips.
    """
    from backend.clip_state import scan_clips_dir

    from .preview_cache import PREVIEW_CACHE_DIRNAME, _dir_size_no_follow
    from .storage_quota import invalidate_usage_cache
    from .ws import manager

    policy = get_retention_policy()
    if not policy.enabled:
        return {}

    if not os.path.isdir(base_clips_dir):
        return {}

    stats = {} if stats is None else stats
    stats.update(bytes_freed=0, cache_bytes_freed=0, attempted=0, deleted=0, errors=[])
    result: dict[str, list[str]] = {}
    total_freed = 0
    cas_removed = 0
    queue_unreadable = False

    for org_id in os.listdir(base_clips_dir):
        if should_stop():
            break
        org_dir = os.path.join(base_clips_dir, org_id)
        if not os.path.isdir(org_dir) or org_id.startswith("."):
            continue

        # Check live status per org right before touching .cas or clips.
        tier = _get_org_tier(org_id)
        if tier is None:
            continue

        cas_dir = os.path.join(org_dir, ".cas")
        if os.path.isdir(cas_dir):
            freed, removed = _sweep_cas_dir(cas_dir, org_id)
            total_freed += freed
            stats["bytes_freed"] += freed
            cas_removed += removed

        tier = _get_org_tier(org_id)
        if tier is None:
            continue
        rule = retention_policy_for_tier(tier, policy)
        if rule is None:
            continue  # unlimited retention
        if queue_unreadable:
            continue  # without the jobs no clip is safe to delete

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
            if decision["deletes"] != "clip" and not os.path.isdir(os.path.join(clip.root_path, "Output")):
                continue  # nothing left to delete
            if should_stop():
                break
            try:
                if _has_job(org_id, clip.name):
                    continue
            except Exception:
                stats["errors"].append("job queue unreadable")
                logger.warning("Cannot read the job queue; no clips are deleted in this run", exc_info=True)
                queue_unreadable = True
                break

            still_due = partial(_is_due, clip.root_path, org_id, clip.name, tier, policy, project_dir)

            try:
                stats["attempted"] += 1
                if decision["deletes"] == "clip":
                    cache_root = os.path.join(clip.root_path, PREVIEW_CACHE_DIRNAME)
                    cache_bytes = 0 if os.path.islink(cache_root) else _dir_size_no_follow(cache_root)
                    freed = _delete_clip_full(clip.root_path, still_due=still_due)
                    stats["cache_bytes_freed"] += cache_bytes if freed else 0
                else:
                    cache_freed: list[int] = []
                    freed = _delete_clip_outputs(
                        clip.root_path, base_clips_dir=base_clips_dir, cache_freed=cache_freed, still_due=still_due
                    )
                    stats["cache_bytes_freed"] += sum(cache_freed)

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


def _dir_size(path: str) -> int:
    total = 0
    for dp, _, fns in os.walk(path):
        for f in fns:
            try:
                total += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return total


class _MissingClipsRoot(Exception):
    """Raised when an org folder is missing and the clips root looks unmounted/wrong."""


CLIPS_ROOT_MARKER_FILE = ".ck-clips-root"
CLIPS_ROOT_ID_SETTING = "clips_root_id"


def _read_clips_root_marker(base_clips_dir: str) -> str | None:
    """Read the marker id from ``<base_clips_dir>/.ck-clips-root``, or None if missing/invalid."""
    if not base_clips_dir or not os.path.isdir(base_clips_dir):
        return None
    marker_path = os.path.join(os.path.realpath(base_clips_dir), CLIPS_ROOT_MARKER_FILE)
    if os.path.islink(marker_path) or not os.path.isfile(marker_path):
        return None
    try:
        with open(marker_path, encoding="utf-8") as f:
            value = f.read().strip()
        return value or None
    except (OSError, UnicodeDecodeError):
        return None


def _write_clips_root_marker_exclusive(base_clips_dir: str, root_id: str) -> bool:
    """Atomically create ``.ck-clips-root`` without ever overwriting an existing file."""
    real_base = os.path.realpath(base_clips_dir)
    marker_path = os.path.join(real_base, CLIPS_ROOT_MARKER_FILE)
    fd, tmp_path = tempfile.mkstemp(dir=real_base, prefix=".ck-clips-root.", suffix=".tmp")
    try:
        try:
            os.write(fd, f"{root_id}\n".encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp_path, marker_path)
            return True
        except FileExistsError:
            return False
        except OSError:
            try:
                out_fd = os.open(marker_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return False
            try:
                os.write(out_fd, f"{root_id}\n".encode())
                os.fsync(out_fd)
            finally:
                os.close(out_fd)
            return True
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def ensure_clips_root_id(base_clips_dir: str) -> str | None:
    """Create the clips root id in DB settings and ``.ck-clips-root`` together when DB has none yet.

    Multi-replica safe: ``add_setting`` decides the winner in Postgres, and a
    missing or mismatched marker is never repaired automatically once the DB
    already stores an id.
    """
    from .database import get_storage

    if not base_clips_dir or not os.path.isdir(base_clips_dir):
        return None
    storage = get_storage()
    candidate = secrets.token_hex(16)
    won = storage.add_setting(CLIPS_ROOT_ID_SETTING, candidate)
    saved = storage.get_setting(CLIPS_ROOT_ID_SETTING)
    if won and saved:
        created = _write_clips_root_marker_exclusive(base_clips_dir, str(saved))
        if not created:
            logger.warning(
                "Saved new %s in database settings, but %s already exists in %s; not overwriting it",
                CLIPS_ROOT_ID_SETTING,
                CLIPS_ROOT_MARKER_FILE,
                base_clips_dir,
            )
    return str(saved) if saved else None


def _check_clips_root_marker(base_clips_dir: str) -> tuple[bool, str | None]:
    """Verify ``.ck-clips-root`` matches the database ``clips_root_id`` setting."""
    from .database import get_storage

    saved = get_storage().get_setting(CLIPS_ROOT_ID_SETTING)
    if not saved or not isinstance(saved, str):
        return (
            False,
            f"No {CLIPS_ROOT_ID_SETTING} is saved in database settings; "
            f"start the API with the real clips root mounted to create {CLIPS_ROOT_MARKER_FILE}",
        )
    file_id = _read_clips_root_marker(base_clips_dir)
    if file_id is None:
        return (
            False,
            f"Marker file {CLIPS_ROOT_MARKER_FILE} is missing in {base_clips_dir}; "
            f"restore the file with the saved id or remove {CLIPS_ROOT_ID_SETTING} from settings "
            "so a new one is made",
        )
    if not secrets.compare_digest(file_id, saved.strip()):
        return (
            False,
            f"Marker file {CLIPS_ROOT_MARKER_FILE} in {base_clips_dir} does not match "
            f"{CLIPS_ROOT_ID_SETTING} in database settings; mount the right clips root or remove "
            f"{CLIPS_ROOT_ID_SETTING} from settings so a new one is made",
        )
    return True, None


def _org_has_active_jobs(org_id: str) -> bool:
    """True if *org_id* still has any job with status queued or running."""
    from backend.job_queue import JobStatus

    from .deps import get_queue

    queue = get_queue()
    return any(
        j.org_id == org_id and j.status in (JobStatus.QUEUED, JobStatus.RUNNING)
        for j in list(queue.queue_snapshot) + list(queue.running_jobs)
    )


def enforce_deleted_org_stops(*, should_stop: Callable[[], bool] = never_stop) -> None:
    """Cancel jobs and unregister nodes for every soft-deleted org."""
    from .deps import get_node_state, get_queue
    from .orgs import get_org_store
    from .ws import manager

    store = get_org_store()
    queue = get_queue()
    node_state = get_node_state()
    deleted_ids = {o.org_id for o in store.list_deleted_orgs()}
    if not deleted_ids or should_stop():
        return

    def _still_deleted(org_id: str) -> bool:
        org = store.get_org(org_id, include_deleted=True)
        return org is not None and org.deleted_at is not None

    try:
        jobs = list(queue.queue_snapshot) + list(queue.running_jobs)
    except Exception:
        logger.exception("Failed to list jobs for deleted org cleanup")
        jobs = []
    for job in jobs:
        if should_stop():
            return
        if job.org_id in deleted_ids and _still_deleted(job.org_id):
            try:
                queue.cancel_job(job)
            except Exception:
                logger.exception("Failed to cancel job %s for deleted org %s", job.id, job.org_id)

    try:
        nodes = list(node_state.list_nodes())
    except Exception:
        logger.exception("Failed to list nodes for deleted org cleanup")
        nodes = []
    for node in nodes:
        if should_stop():
            return
        if node.org_id in deleted_ids and _still_deleted(node.org_id):
            try:
                node_state.unregister(node.node_id)
                manager.send_node_offline(node.node_id, org_id=node.org_id)
            except Exception:
                logger.exception("Failed to unregister node %s for deleted org %s", node.node_id, node.org_id)


def _remove_org_download_cache(base_clips_dir: str, org_dir: str) -> int:
    """Delete the org's temp ZIP download directory under .cache/preview_videos/downloads/, if safe."""
    real_base = os.path.realpath(base_clips_dir)
    cache_dir = os.path.join(real_base, ".cache")
    videos_dir = os.path.join(cache_dir, "preview_videos")
    downloads_dir = os.path.join(videos_dir, "downloads")
    for p in (cache_dir, videos_dir, downloads_dir):
        if os.path.islink(p):
            logger.warning("Refusing symlinked cache path during org purge: %s", p)
            return 0
    if not os.path.isdir(downloads_dir):
        return 0
    # Matches web/api/routes/preview.py: hashlib.sha256(os.path.realpath(clips_dir).encode()).hexdigest()[:16]
    org_key = hashlib.sha256(os.path.realpath(org_dir).encode()).hexdigest()[:16]
    org_dl_dir = os.path.join(downloads_dir, org_key)
    if os.path.islink(org_dl_dir):
        logger.warning("Refusing symlinked download cache dir during org purge: %s", org_dl_dir)
        return 0
    real_dl = os.path.realpath(downloads_dir)
    real_target = os.path.realpath(org_dl_dir)
    if os.path.dirname(real_target) != real_dl or os.path.basename(real_target) != org_key:
        logger.warning("Refusing download cache path outside downloads root: %s", org_dl_dir)
        return 0
    if not os.path.isdir(real_target):
        return 0
    freed = _dir_size(real_target)
    shutil.rmtree(real_target)
    return freed


def _delete_org_files(base_clips_dir: str, org_id: str) -> int:
    """Delete the exact per-org directory and its org-keyed download cache."""
    from .org_isolation import org_clips_dir_strict

    org_dir = org_clips_dir_strict(base_clips_dir, org_id)
    freed = 0
    if os.path.islink(org_dir):
        raise ValueError(f"Refusing symlinked org directory: {org_id!r}")
    if os.path.isdir(org_dir):
        freed += _dir_size(org_dir)
        shutil.rmtree(org_dir)
    freed += _remove_org_download_cache(base_clips_dir, org_dir)
    return freed


def purge_deleted_orgs(
    base_clips_dir: str,
    *,
    now: float | None = None,
    should_stop: Callable[[], bool] = never_stop,
) -> list[str]:
    """Purge team orgs deleted longer than CK_ORG_DELETE_GRACE_DAYS ago.

    Runs independently of clip retention policy. Only touches rows present in
    ``ck.orgs`` with ``deleted_at`` past the cutoff; unknown folders on disk are
    never inspected or removed.
    """
    from .audit import audit_log
    from .credit_guard import CREDIT_RATIO
    from .org_isolation import org_clips_dir_strict
    from .orgs import get_org_delete_grace_days, get_org_store
    from .storage_quota import invalidate_usage_cache

    current_time = time.time() if now is None else now
    grace_days = get_org_delete_grace_days()
    cutoff = current_time - grace_days * 86400
    store = get_org_store()
    purged: list[str] = []
    marker_warned = False

    def _warn_marker_once(reason: str) -> None:
        nonlocal marker_warned
        if not marker_warned:
            logger.warning("Skipping purge of deleted org(s) with missing folder: %s", reason)
            marker_warned = True

    for candidate in store.list_deleted_orgs(deleted_before=cutoff):
        if should_stop():
            break
        if candidate.personal:
            logger.warning("Skipping purge of personal org %s", candidate.org_id)
            continue
        try:
            org_dir = org_clips_dir_strict(base_clips_dir, candidate.org_id)
        except ValueError as exc:
            logger.warning("Refusing purge of org %s: %s", candidate.org_id, exc)
            continue
        if _org_has_active_jobs(candidate.org_id):
            logger.info("Skipping purge of org %s: queued or running jobs remain", candidate.org_id)
            continue
        if not os.path.isdir(org_dir):
            ok, reason = _check_clips_root_marker(base_clips_dir)
            if not ok:
                _warn_marker_once(reason or "clips root marker check failed")
                continue

        bytes_freed = 0

        def _cleanup(org) -> None:
            nonlocal bytes_freed
            if not base_clips_dir:
                raise _MissingClipsRoot("empty clips root")
            target = org_clips_dir_strict(base_clips_dir, org.org_id)
            if not os.path.isdir(target):
                ok, reason = _check_clips_root_marker(base_clips_dir)
                if not ok:
                    raise _MissingClipsRoot(reason or "clips root marker check failed")
            bytes_freed = _delete_org_files(base_clips_dir, org.org_id)

        try:
            org, settled = store.try_purge_org(
                candidate.org_id,
                cutoff,
                before_delete=_cleanup,
                credit_ratio=CREDIT_RATIO,
            )
        except _MissingClipsRoot as exc:
            _warn_marker_once(str(exc))
            continue
        except Exception:
            logger.exception("Failed to purge deleted org %s", candidate.org_id)
            continue

        if org is None:
            continue
        invalidate_usage_cache(org.org_id)
        purged.append(org.org_id)
        audit_log(
            "org.purged",
            actor="system",
            target_type="org",
            target_id=org.org_id,
            details={
                "name": org.name,
                "owner_id": org.owner_id,
                "deleted_at": org.deleted_at,
                "bytes_freed": bytes_freed,
                "credits_settled": settled,
                "grace_days": grace_days,
            },
        )
        logger.info(
            "Purged deleted org %s (freed=%.1fMB, credits_settled=%s)",
            org.org_id,
            bytes_freed / 1e6,
            settled,
        )

    return purged


def cleanup_loop(base_clips_dir: str, stop_event: threading.Event) -> None:
    """Background thread: run cleanup on interval."""
    from .cache_runs import run_scheduled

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
            run_scheduled(base_clips_dir, should_stop=lease.lost)
            if not lease.lost():
                enforce_deleted_org_stops(should_stop=lease.lost)
            if not lease.lost():
                purge_deleted_orgs(base_clips_dir, should_stop=lease.lost)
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
