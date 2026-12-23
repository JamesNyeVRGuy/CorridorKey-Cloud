"""Run history for the preview cache sweep and clip retention jobs (CKC-62).

The newest ``MAX_RUNS`` records per job type are kept in Postgres when it is the
storage backend, otherwise in a Redis capped list, otherwise in the JSON state
file. A store that fails is skipped in favour of the next one; records written
there during an outage are not copied back afterwards.

Postgres and Redis give every API replica the same history. The JSON file is
for single-instance deployments only: its read-modify-write is not safe across
processes.

Callers of ``run_retention`` / ``run_sweep`` must hold the cleanup lock.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import uuid
from collections.abc import Callable

from . import clip_retention, preview_cache
from .database import JSONBackend, get_pg_conn
from .redis_client import get_redis, is_redis_configured
from .ws import _INSTANCE_ID

logger = logging.getLogger(__name__)

JOB_SWEEP = "preview_cache_sweep"
JOB_RETENTION = "clip_retention"
JOBS = (JOB_SWEEP, JOB_RETENTION)
MAX_RUNS = 200

CLEAR_COOLDOWN_SECONDS = 30
OVERFLOW_WINDOW_RUNS = 24
OVERFLOW_MIN_EVICTION_RUNS = 6
OVERFLOW_CAP_RATIO = 0.9

_SETTINGS_KEY = "preview_cache_runs"
_REDIS_PREFIX = "ck:cache_runs:"
_COOLDOWN_KEY = "ck:preview_cache:clear_cooldown"
_MAX_ERROR_CHARS = 500
# Eviction reason label -> run record field.
_EVICTION_REASONS = {"ttl": "expired", "cap": "cap_evicted", "orphan": "orphan"}
_COUNT_FIELDS = ("expired", "cap_evicted", "orphan", "cleared", "retention_deleted", "bytes_freed")

_LOCK_LOST_ERROR = "cleanup lock lost"

_json_lock = threading.Lock()
_down_stores: set[str] = set()
# Per-process Prometheus counters; replicas are aggregated with sum().
_eviction_counts = dict.fromkeys(_EVICTION_REASONS, 0)
_counter_lock = threading.Lock()
_cooldown_until = 0.0


class CleanupBusy(Exception):
    """Another cleanup run holds the lock."""


class CleanupCooldown(Exception):
    """A manual run was started too recently."""

    def __init__(self, retry_after: int):
        super().__init__(retry_after)
        self.retry_after = retry_after


# --- Store ---


def _redis():
    return get_redis() if is_redis_configured() else None


def _store_failed(store: str) -> None:
    """Log the start of an outage once; call from an ``except`` block."""
    if store not in _down_stores:
        _down_stores.add(store)
        logger.warning("%s run history unavailable; using the next store", store, exc_info=True)


def _store_ok(store: str) -> None:
    if store in _down_stores:
        _down_stores.discard(store)
        logger.info("%s run history available again", store)


def _record_postgres(run: dict) -> bool:
    """Write to Postgres. Returns False when it is not the storage backend."""
    with get_pg_conn() as conn:
        if conn is None:
            return False
        job = run["job"]
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ck.cache_runs (id, job, started_at, record) VALUES (%s, %s, %s, %s::jsonb)",
                (run["id"], job, run["started_at"], json.dumps(run)),
            )
            cur.execute(
                """DELETE FROM ck.cache_runs WHERE job = %s AND id NOT IN (
                       SELECT id FROM ck.cache_runs WHERE job = %s ORDER BY started_at DESC LIMIT %s)""",
                (job, job, MAX_RUNS),
            )
    return True


def _record_redis(run: dict) -> bool:
    r = _redis()
    if r is None:
        return False
    key = _REDIS_PREFIX + run["job"]
    pipe = r.pipeline()
    pipe.lpush(key, json.dumps(run))
    pipe.ltrim(key, 0, MAX_RUNS - 1)
    pipe.execute()
    return True


def _record_json(run: dict) -> bool:
    # The file backend directly: get_storage() is Postgres when that is configured.
    with _json_lock:
        storage = JSONBackend()
        history = storage.get_setting(_SETTINGS_KEY, {}) or {}
        history[run["job"]] = [run, *history.get(run["job"], [])][:MAX_RUNS]
        storage.set_setting(_SETTINGS_KEY, history)
    return True


def record_run(run: dict) -> None:
    """Persist *run* and trim its job's history. Failures are logged, not raised."""
    for store, write in (("Postgres", _record_postgres), ("Redis", _record_redis), ("JSON", _record_json)):
        try:
            if write(run):
                _store_ok(store)
                return
        except Exception:
            _store_failed(store)


def _list_postgres(jobs: list[str], limit: int) -> list[dict] | None:
    with get_pg_conn() as conn:
        if conn is None:
            return None
        with conn.cursor() as cur:
            cur.execute(
                "SELECT record FROM ck.cache_runs WHERE job = ANY(%s) ORDER BY started_at DESC LIMIT %s",
                (jobs, limit),
            )
            rows = cur.fetchall()
    return [json.loads(row[0]) if isinstance(row[0], str) else row[0] for row in rows]


def _list_redis(jobs: list[str], limit: int) -> list[dict] | None:
    r = _redis()
    if r is None:
        return None
    return [json.loads(raw) for name in jobs for raw in r.lrange(_REDIS_PREFIX + name, 0, limit - 1)]


def _list_json(jobs: list[str], limit: int) -> list[dict] | None:
    history = JSONBackend().get_setting(_SETTINGS_KEY, {}) or {}
    return [run for name in jobs for run in history.get(name, [])]


def list_runs(job: str | None = None, limit: int = MAX_RUNS) -> list[dict]:
    """Return recorded runs, newest first."""
    jobs = [job] if job else list(JOBS)
    for store, read in (("Postgres", _list_postgres), ("Redis", _list_redis), ("JSON", _list_json)):
        try:
            runs = read(jobs, limit)
        except Exception:
            _store_failed(store)
            continue
        if runs is not None:
            _store_ok(store)
            return sorted(runs, key=lambda run: run["started_at"], reverse=True)[:limit]
    return []


# --- Running jobs ---


def _sizes(result: preview_cache.SweepResult) -> dict[str, int]:
    return {
        "previews_bytes": result.preview_bytes,
        "preview_files": result.preview_files,
        "thumbnails_bytes": result.thumb_bytes,
        "thumbnail_files": result.thumb_files,
        "videos_bytes": result.video_bytes,
        "video_files": result.video_files,
    }


def _new_run(job: str, trigger: str, *, mode: str | None = None, run_id: str | None = None) -> dict:
    return {
        "id": run_id or uuid.uuid4().hex,
        "job": job,
        "trigger": trigger,
        "mode": mode,
        "instance_id": _INSTANCE_ID,
        "started_at": time.time(),
        "finished_at": None,
        "duration_seconds": None,
        **dict.fromkeys(_COUNT_FIELDS, 0),
        "size_before": None,
        "size_after": None,
        "sizes": None,
        "error": None,
    }


def _finish(run: dict) -> dict:
    run["finished_at"] = time.time()
    run["duration_seconds"] = round(run["finished_at"] - run["started_at"], 3)
    if run["error"]:
        run["error"] = run["error"][:_MAX_ERROR_CHARS]
    record_run(run)
    return run


def run_retention(
    base_clips_dir: str,
    *,
    trigger: str = "scheduled",
    should_stop: Callable[[], bool] = clip_retention.never_stop,
) -> dict | None:
    """Run clip retention and record it. Returns None when retention is disabled."""
    run = _new_run(JOB_RETENTION, trigger)
    stats: dict = {}
    try:
        if not clip_retention.get_retention_policy().enabled:
            return None
        run["size_before"] = preview_cache.measure_preview_cache(base_clips_dir).total_bytes
        clip_retention.cleanup_once(base_clips_dir, stats=stats, should_stop=should_stop)
    except Exception as e:
        logger.exception("Clip cleanup error")
        run["error"] = f"{type(e).__name__}: {e}"
    run["retention_deleted"] = stats.get("deleted", 0)
    run["bytes_freed"] = stats.get("bytes_freed", 0)
    errors = stats.get("errors") or []
    if errors and not run["error"]:
        run["error"] = f"{len(errors)} error(s); first: {errors[0]}"
    if should_stop():
        run["error"] = _LOCK_LOST_ERROR
    try:
        # A delete attempt may change the cache even when it fails part-way; otherwise skip the second walk.
        if run["size_before"] is not None:
            run["size_after"] = (
                preview_cache.measure_preview_cache(base_clips_dir).total_bytes
                if stats.get("attempted") or run["retention_deleted"] or run["error"]
                else run["size_before"]
            )
    except Exception:
        logger.warning("Failed to measure preview cache", exc_info=True)
    return _finish(run)


def run_sweep(
    base_clips_dir: str,
    *,
    trigger: str = "scheduled",
    mode: str = "sweep_now",
    run_id: str | None = None,
    should_stop: Callable[[], bool] = clip_retention.never_stop,
) -> dict:
    """Run a sweep (or a manual clear) and record it."""
    run = _new_run(JOB_SWEEP, trigger, mode=mode, run_id=run_id)
    try:
        if mode == "sweep_now":
            result = preview_cache.sweep_preview_cache_configured(base_clips_dir, should_stop=should_stop)
        else:
            result = preview_cache.clear_preview_cache(
                base_clips_dir, include_thumbnails=mode == "clear_all", should_stop=should_stop
            )
        run.update(
            expired=result.expired_removed,
            cap_evicted=result.lru_removed,
            orphan=result.orphan_videos_removed,
            cleared=result.cleared_removed,
            bytes_freed=result.bytes_freed,
            size_before=result.size_before,
            size_after=result.total_bytes,
            sizes=_sizes(result),
        )
        if result.failed_removals:
            run["error"] = f"{result.failed_removals} file(s) could not be removed"
    except Exception as e:
        logger.exception("Preview cache sweep error")
        run["error"] = f"{type(e).__name__}: {e}"
    if should_stop():
        run["error"] = _LOCK_LOST_ERROR
    with _counter_lock:
        for reason, field in _EVICTION_REASONS.items():
            _eviction_counts[reason] += run[field]
        run["eviction_totals"] = dict(_eviction_counts)
    return _finish(run)


def _check_cooldown() -> None:
    """Claim the manual-run cooldown window or raise CleanupCooldown."""
    global _cooldown_until
    r = _redis()
    if r is not None:
        if not r.set(_COOLDOWN_KEY, "1", nx=True, ex=CLEAR_COOLDOWN_SECONDS):
            raise CleanupCooldown(max(1, r.ttl(_COOLDOWN_KEY)))
        return
    now = time.monotonic()
    if now < _cooldown_until:
        raise CleanupCooldown(math.ceil(_cooldown_until - now))
    _cooldown_until = now + CLEAR_COOLDOWN_SECONDS


def start_manual_run(base_clips_dir: str, mode: str) -> str:
    """Take the cleanup lock and run *mode* in a background thread. Returns the run id."""
    token = clip_retention._acquire_lock()
    if token is None:
        raise CleanupBusy
    try:
        _check_cooldown()
        run_id = uuid.uuid4().hex
        lease = clip_retention._keep_lock_alive(token)

        def _work() -> None:
            try:
                run_sweep(base_clips_dir, trigger="manual", mode=mode, run_id=run_id, should_stop=lease.lost)
            except Exception:
                logger.exception("Manual preview cache run failed")
            finally:
                lease.stop()
                clip_retention._release_lock(token)

        threading.Thread(target=_work, daemon=True, name="preview-cache-manual").start()
    except BaseException:
        clip_retention._release_lock(token)
        raise
    return run_id


# --- Reporting ---


def latest_sizes(sweeps: list[dict]) -> dict | None:
    """Newest sweep record that measured the cache."""
    return next((run for run in sweeps if run.get("sizes")), None)


def eviction_counts() -> dict[str, int]:
    """Files evicted by this process since it started, per reason."""
    with _counter_lock:
        return dict(_eviction_counts)


def overflow_warning(sweeps: list[dict], cap_bytes: int | None) -> dict:
    """Flag frequent cap evictions in scheduled sweeps, or a cache still near its cap."""
    window = [run for run in sweeps if run["trigger"] == "scheduled"][:OVERFLOW_WINDOW_RUNS]
    eviction_runs = sum(1 for run in window if run["cap_evicted"])
    reasons = []
    if eviction_runs >= OVERFLOW_MIN_EVICTION_RUNS:
        reasons.append("frequent_cap_evictions")
    sized = latest_sizes(sweeps)
    if cap_bytes and sized and _capped_bytes(sized["sizes"]) > cap_bytes * OVERFLOW_CAP_RATIO:
        reasons.append("near_cap_after_sweep")
    return {
        "active": bool(reasons),
        "reasons": reasons,
        "cap_eviction_runs": eviction_runs,
        "window_runs": len(window),
    }


def _capped_bytes(sizes: dict) -> int:
    """The part of the cache the cap applies to (thumbnails are never evicted)."""
    return sizes["previews_bytes"] + sizes["videos_bytes"]


def _totals(runs: list[dict], since: float) -> dict[str, int]:
    recent = [run for run in runs if run["started_at"] >= since]
    return {
        "runs": len(recent),
        "errors": sum(1 for run in recent if run["error"]),
        **{field: sum(run[field] for run in recent) for field in _COUNT_FIELDS},
    }


def cache_stats() -> dict:
    """Payload for the admin preview cache stats endpoint."""
    cap_gb, ttl_days = preview_cache.get_preview_cache_policy()
    cap_bytes = preview_cache.get_policy_cap_bytes(cap_gb)
    by_job = {job: list_runs(job) for job in JOBS}
    runs = [run for job_runs in by_job.values() for run in job_runs]
    sweeps = by_job[JOB_SWEEP]
    sized = latest_sizes(sweeps)
    sizes = sized["sizes"] if sized else None

    try:
        policy = clip_retention.get_retention_policy()
    except Exception:
        logger.warning("Failed to load retention policy", exc_info=True)
        policy = clip_retention.RetentionPolicy()
    # Both jobs run from the cleanup loop; each is estimated from its own last scheduled run.
    next_runs = {}
    for job, job_runs in by_job.items():
        last = next((run["finished_at"] for run in job_runs if run["trigger"] == "scheduled"), None)
        next_runs[job] = None if last is None else last + policy.check_interval
    if not policy.enabled:
        next_runs[JOB_RETENTION] = None
    now = time.time()
    return {
        "cap_gb": cap_gb,
        "cap_bytes": cap_bytes,
        "ttl_days": ttl_days,
        "sizes": sizes,
        "sizes_measured_at": sized["finished_at"] if sized else None,
        "total_bytes": sized["size_after"] if sized else None,
        "capped_bytes": _capped_bytes(sizes) if sizes else None,
        "percent_used": round(_capped_bytes(sizes) / cap_bytes * 100, 1) if sizes and cap_bytes else None,
        "last_runs": {job: job_runs[0] if job_runs else None for job, job_runs in by_job.items()},
        "next_run_at": next_runs[JOB_SWEEP],
        "next_run_at_by_job": next_runs,
        "in_progress": clip_retention.is_cleanup_running(),
        "totals": {"24h": _totals(runs, now - 86400), "7d": _totals(runs, now - 7 * 86400)},
        "warning": overflow_warning(sweeps, cap_bytes),
    }
