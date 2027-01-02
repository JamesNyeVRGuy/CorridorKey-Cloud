"""Worker pool — CPU jobs run in parallel, GPU jobs check VRAM before starting."""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from backend.clip_state import ClipAsset, ClipState
from backend.errors import CorridorKeyError, JobCancelledError
from backend.ffmpeg_tools import extract_frames
from backend.job_queue import OWN_NODES_ONLY, GPUJob, JobStatus, JobType
from backend.project import is_video_file, stamp_retention
from backend.service import CorridorKeyService
from web.shared.gpu_job import run_engine_job

from . import gpu_sandbox, media_sandbox
from .distributed import api_replicas
from .replica_liveness import is_local_claimer, local_claimer_id
from .shutdown import is_draining
from .state import JobState
from .ws import manager

logger = logging.getLogger(__name__)

# Registry of live local job objects — for cross-instance cancel (CRKY-105 Phase 3)
_active_local_jobs: dict[str, GPUJob] = {}
_active_local_jobs_lock = threading.Lock()


def cancel_local_job(job_id: str) -> bool:
    """Set cancel flag on a locally-running job. Called by pub/sub subscriber."""
    with _active_local_jobs_lock:
        job = _active_local_jobs.get(job_id)
        if job is not None:
            job.request_cancel()
            return True
    return False


# CPU-only job types that don't need VRAM
_CPU_JOB_TYPES = {JobType.VIDEO_EXTRACT, JobType.VIDEO_STITCH}

# Minimum free VRAM (GB) required to start a local GPU job.
# Set to 0 to disable the check (always allow).
_vram_limit_gb: float = float(os.environ.get("CK_VRAM_LIMIT_GB", "6.0").strip())
_vram_lock = threading.Lock()

# Local GPU processing toggle. When False, only CPU jobs run locally;
# GPU jobs stay in the queue for remote nodes to claim.
_local_gpu_enabled: bool = True

# Cached local GPU capability probe (avoids importing torch on every poll).
_CAPABILITY_TTL_SECONDS = 300.0
_capability_lock = threading.Lock()
_capability_cache: tuple[bool, str | None, float] | None = None
_logged_gpu_unavailable_reason: str | None = None

# Claim delay: local worker waits this many seconds before claiming a GPU job,
# giving remote nodes a head start. 0 = no delay (claim immediately).
_local_claim_delay: float = 0.0

_SETTINGS_CACHE_TTL = 5.0
_settings_lock = threading.Lock()
_settings_loaded_at: float | None = None
_settings_refreshing = False
_setting_versions: dict[str, int] = {
    "local_gpu_enabled": 0,
    "vram_limit_gb": 0,
    "local_claim_delay": 0,
}
_setting_writes_in_flight: dict[str, int] = {
    "local_gpu_enabled": 0,
    "vram_limit_gb": 0,
    "local_claim_delay": 0,
}


def _probe_local_gpu_capability() -> tuple[bool, str | None]:
    """Check whether this host can execute local GPU jobs."""
    try:
        import torch
    except Exception as exc:
        return False, f"PyTorch is not available ({exc.__class__.__name__})"

    try:
        if not torch.cuda.is_available():
            return False, "CUDA is not available"
    except Exception as exc:
        return False, f"CUDA check failed ({exc})"

    try:
        from backend.v2_engine import build_runtime_paths

        build_runtime_paths().validate()
    except FileNotFoundError as exc:
        first_line = str(exc).splitlines()[0].strip()
        return False, first_line or "missing runtime asset(s)"
    except Exception as exc:
        return False, f"runtime asset check failed ({exc})"

    return True, None


def invalidate_local_gpu_capability() -> None:
    """Clear cached local GPU capability so the next check re-probes."""
    global _capability_cache
    with _capability_lock:
        _capability_cache = None


def local_gpu_capable(force: bool = False) -> tuple[bool, str | None]:
    """Return cached ``(capable, reason)`` for running GPU jobs locally.

    Re-probes on first call, when ``force=True``, after invalidation, or
    once the cached result is older than ``_CAPABILITY_TTL_SECONDS``.
    """
    global _capability_cache
    now = time.monotonic()
    with _capability_lock:
        if not force and _capability_cache is not None and (now - _capability_cache[2]) < _CAPABILITY_TTL_SECONDS:
            return _capability_cache[0], _capability_cache[1]
        capable, reason = _probe_local_gpu_capability()
        _capability_cache = (capable, reason, time.monotonic())
        return capable, reason


def _log_capability_state(capable: bool, reason: str | None) -> None:
    """Log transitions into/out of local GPU unavailability once."""
    global _logged_gpu_unavailable_reason
    if capable:
        if _logged_gpu_unavailable_reason is not None:
            logger.info("Local GPU processing is now available")
            _logged_gpu_unavailable_reason = None
        return
    if reason != _logged_gpu_unavailable_reason:
        logger.warning("Local GPU unavailable: %s", reason)
        _logged_gpu_unavailable_reason = reason


def _wait_for_job_claim(stop_event: threading.Event) -> None:
    """Back off when no compatible local job can be claimed."""
    stop_event.wait(0.5)


def _refresh_settings(force: bool = False) -> None:
    """Refresh cached worker admin settings from storage when stale.

    Does nothing before restore_settings() has run so tests that patch module
    globals directly keep working.
    """
    global _settings_loaded_at, _settings_refreshing, _local_gpu_enabled, _vram_limit_gb, _local_claim_delay
    with _settings_lock:
        if not force:
            if _settings_loaded_at is None:
                return
            if (time.monotonic() - _settings_loaded_at) < _SETTINGS_CACHE_TTL:
                return
            if _settings_refreshing:
                return
            _settings_refreshing = True
        snap_versions = dict(_setting_versions)
        snap_in_flight = dict(_setting_writes_in_flight)

    capability_changed = False
    try:
        try:
            from .database import get_storage

            storage = get_storage()
            fetched = {
                "local_gpu_enabled": bool(storage.get_setting("local_gpu_enabled", True, strict=True)),
                "vram_limit_gb": max(0.0, float(storage.get_setting("vram_limit_gb", 0.0, strict=True))),
                "local_claim_delay": max(0.0, float(storage.get_setting("local_claim_delay", 0.0, strict=True))),
            }
        except Exception as exc:
            logger.warning("Failed to refresh worker settings from storage: %s", exc)
            with _settings_lock:
                _settings_loaded_at = time.monotonic()
            return

        with _settings_lock:

            def _can_apply(key: str) -> bool:
                return (
                    snap_in_flight[key] == 0
                    and _setting_writes_in_flight[key] == 0
                    and _setting_versions[key] == snap_versions[key]
                )

            if _can_apply("local_gpu_enabled"):
                new_enabled = fetched["local_gpu_enabled"]
                if new_enabled != _local_gpu_enabled:
                    _local_gpu_enabled = new_enabled
                    capability_changed = True
            if _can_apply("vram_limit_gb"):
                new_vram = fetched["vram_limit_gb"]
                if new_vram != _vram_limit_gb:
                    _vram_limit_gb = new_vram
                    capability_changed = True
            if _can_apply("local_claim_delay"):
                _local_claim_delay = fetched["local_claim_delay"]
            _settings_loaded_at = time.monotonic()
    finally:
        if not force:
            with _settings_lock:
                _settings_refreshing = False

    if capability_changed:
        invalidate_local_gpu_capability()


def _persist_setting(key: str, value: object) -> None:
    try:
        from .database import get_storage

        get_storage().set_setting(key, value)
    finally:
        with _settings_lock:
            _setting_versions[key] += 1
            _setting_writes_in_flight[key] -= 1


def set_local_gpu_enabled(enabled: bool) -> None:
    global _local_gpu_enabled
    enabled = bool(enabled)
    with _settings_lock:
        _local_gpu_enabled = enabled
        _setting_versions["local_gpu_enabled"] += 1
        _setting_writes_in_flight["local_gpu_enabled"] += 1
    invalidate_local_gpu_capability()
    logger.info(f"Local GPU processing {'enabled' if enabled else 'disabled (remote-only)'}")
    _persist_setting("local_gpu_enabled", enabled)


def local_gpu_allowed() -> bool:
    """With several replicas the API must not run GPU jobs itself; nodes do."""
    return api_replicas() == 1


def get_local_gpu_enabled() -> bool:
    _refresh_settings()
    with _settings_lock:
        enabled = _local_gpu_enabled
    return enabled and local_gpu_allowed()


def set_local_claim_delay(seconds: float) -> None:
    global _local_claim_delay
    clamped = max(0.0, seconds)
    with _settings_lock:
        _local_claim_delay = clamped
        _setting_versions["local_claim_delay"] += 1
        _setting_writes_in_flight["local_claim_delay"] += 1
    logger.info(f"Local claim delay set to {clamped:.1f}s")
    _persist_setting("local_claim_delay", clamped)


def get_local_claim_delay() -> float:
    _refresh_settings()
    with _settings_lock:
        return _local_claim_delay


def set_vram_limit(gb: float) -> None:
    global _vram_limit_gb
    clamped = max(0.0, gb)
    with _settings_lock:
        _vram_limit_gb = clamped
        _setting_versions["vram_limit_gb"] += 1
        _setting_writes_in_flight["vram_limit_gb"] += 1
    invalidate_local_gpu_capability()
    logger.info(f"VRAM limit set to {clamped:.1f} GB")
    _persist_setting("vram_limit_gb", clamped)


def restore_settings() -> None:
    """Restore persisted settings on startup."""
    _refresh_settings(force=True)
    invalidate_local_gpu_capability()
    with _settings_lock:
        enabled = _local_gpu_enabled
        vram = _vram_limit_gb
        delay = _local_claim_delay
    if not enabled:
        logger.info("Restored setting: local GPU processing disabled (remote-only)")
    if vram > 0:
        logger.info(f"Restored setting: VRAM limit {vram:.1f} GB")
    if delay > 0:
        logger.info(f"Restored setting: local claim delay {delay:.1f}s")


def get_vram_limit() -> float:
    _refresh_settings()
    with _settings_lock:
        return _vram_limit_gb


def _get_free_vram_gb() -> float | None:
    """Return free VRAM in GB, or None if unavailable."""
    try:
        import torch

        if not torch.cuda.is_available():
            return None
        total = torch.cuda.get_device_properties(0).total_memory
        if gpu_sandbox.enabled():
            reserved = gpu_sandbox.get_pool().reserved_bytes()  # the model lives in the worker
        else:
            reserved = torch.cuda.memory_reserved(0)
        return (total - reserved) / (1024**3)
    except Exception:
        return None


def _can_start_gpu_job() -> bool:
    """Check if there's enough free VRAM to start another GPU job.

    Note: VRAM checking only works on CUDA. On Mac/MLX, _get_free_vram_gb()
    returns None and this gate is effectively disabled — multiple GPU jobs
    can run simultaneously with no throttle. MLX unified memory checking
    is not yet implemented.
    """
    limit = get_vram_limit()
    if limit <= 0:
        return True  # no limit set
    free = _get_free_vram_gb()
    if free is None:
        return True  # non-CUDA (e.g. MLX) — can't check, allow it
    can = free >= limit
    if not can:
        logger.warning(f"VRAM check: {free:.1f} GB free < {limit:.1f} GB required — waiting for VRAM to free up")
    return can


def _friendly_error(e: Exception) -> str:
    """Map exceptions to actionable user-facing messages."""
    msg = str(e).lower()
    if isinstance(e, CorridorKeyError):
        return str(e)
    if "cuda" in msg and ("out of memory" in msg or "oom" in msg):
        return "GPU ran out of memory. Try a shorter clip or wait for a larger GPU."
    if "no alpha" in msg or "alphahint" in msg and "not found" in msg:
        return "No alpha hints found. Check the clip's alpha hint settings and try again."
    if "not found" in msg and "clip" in msg:
        return "Clip not found. It may have been deleted or moved."
    if "codec" in msg or "decode" in msg or "corrupt" in msg:
        return "Could not read input frames. Check your video is a supported format (MP4, MOV, AVI, MKV)."
    if "timeout" in msg or "connection refused" in msg:
        return "Network error during processing. Your job may be requeued automatically."
    if "permission" in msg or "access denied" in msg:
        return "File access error on the server. Please contact an admin."
    return "Internal processing error. Check the job log for details."


def _find_clip(service: CorridorKeyService, clips_dir: str, clip_name: str):
    """Find a clip by name from the clips directory."""
    clips = service.scan_clips(clips_dir)
    for clip in clips:
        if clip.name == clip_name:
            return clip
    return None


class _JobCancelEvent:
    """A job's cancel flag in the form extract_frames() polls."""

    def __init__(self, job: GPUJob):
        self._job = job

    def is_set(self) -> bool:
        return self._job.is_cancelled


def _execute_extraction(job: GPUJob, clip, clips_dir: str) -> None:
    """Extract frames from a video clip."""
    video_path = None

    if clip.input_asset and clip.input_asset.asset_type == "video" and os.path.isfile(clip.input_asset.path):
        video_path = clip.input_asset.path
    else:
        source_dir = os.path.join(clip.root_path, "Source")
        if os.path.isdir(source_dir):
            videos = [f for f in os.listdir(source_dir) if is_video_file(f)]
            if videos:
                video_path = os.path.join(source_dir, videos[0])

    if not video_path:
        raise CorridorKeyError(f"No video file found for clip '{clip.name}'")
    frames_dir = os.path.join(clip.root_path, "Frames")

    def on_progress(current: int, total: int) -> None:
        job.current_frame = current
        job.total_frames = total
        manager.send_job_progress(job.id, clip.name, current, total, org_id=job.org_id)

    # Rejects a mislabelled file or an oversized stream before anything is decoded.
    info = media_sandbox.probe_video(video_path)
    total_frames = info.get("frame_count", 0)
    count = extract_frames(
        video_path,
        frames_dir,
        input_format=media_sandbox.validate_video(video_path),
        total_frames=total_frames,
        on_progress=on_progress,
        cancel_event=_JobCancelEvent(job),
        # An interrupted extraction starts over, so a long clip must fit in one run.
        timeout=max(600, total_frames / 2),
    )
    job.check_cancelled()
    logger.info(f"Extracted {count} frames for clip '{clip.name}'")

    try:
        from backend.project import invalidate_preview_rev

        from .routes.preview import generate_clip_thumbnail

        invalidate_preview_rev(clip.root_path)
        generate_clip_thumbnail(clip.root_path)
    except Exception:
        logger.warning("Failed to generate preview thumbnail for clip '%s'", clip.name, exc_info=True)

    clip.input_asset = ClipAsset(frames_dir, "sequence")
    try:
        clip.transition_to(ClipState.RAW)
    except Exception:
        pass

    manager.send_clip_state_changed(clip.name, "RAW", org_id=job.org_id)


def verify_clip_frame_count(job: GPUJob, clip) -> str | None:
    """Return an error message if a clip is missing or its frame count changed after submission."""
    if job.job_type != JobType.INFERENCE:
        return None
    if job.billable_frames is None or job.billable_frames <= 0:
        return None
    if clip is None or clip.input_asset is None:
        return f"Clip '{job.clip_name}' is missing or has no input frames. Please resubmit."
    actual = int(clip.input_asset.frame_count or 0)
    raw_expected = (job.params or {}).get("_clip_frame_count")
    expected = int(raw_expected) if raw_expected is not None else int(job.billable_frames)
    if expected > 0 and actual != expected:
        return (
            f"Clip '{job.clip_name}' changed after submission "
            f"(expected {expected} frames, found {actual}). Please resubmit."
        )
    return None


def _execute_gpu_job(service: CorridorKeyService, job: GPUJob, clips_dir: str, queue: JobState | None = None) -> int:
    """Execute a GPU inference job. Returns the clip's frame count."""
    clip = _find_clip(service, clips_dir, job.clip_name)
    if clip is None:
        raise CorridorKeyError(f"Clip '{job.clip_name}' not found")
    if clip.input_asset is None and clip.error_message:  # refused source; a worker would not know
        raise CorridorKeyError(clip.error_message)
    mismatch = verify_clip_frame_count(job, clip)
    if mismatch:
        raise CorridorKeyError(mismatch)
    clip_frames = int(clip.input_asset.frame_count or 0) if clip.input_asset else 0
    sandboxed = gpu_sandbox.enabled()

    def check_cancelled() -> None:
        if not sandboxed:  # the sandbox forwards the cancel request to its worker
            job.check_cancelled()

    def on_progress(clip_name: str, current: int, total: int) -> None:
        if current > 0 and job.phase in ("", "downloading", "first_pass"):
            job.phase = "keying"
        job.current_frame = current
        job.total_frames = total
        if sandboxed and queue is not None:
            queue.update_job(job)
        manager.send_job_progress(
            job.id,
            clip_name,
            current,
            total,
            org_id=job.org_id,
            phase=job.phase or None,
            phase_current=job.phase_current if job.phase else None,
            phase_total=job.phase_total if job.phase else None,
        )
        # Check cancel every frame — service.py also checks, but this
        # ensures the UI-driven cancel propagates immediately
        check_cancelled()
        if not sandboxed and current % 10 == 0:
            vram = service.get_vram_info()
            if vram:
                manager.send_vram_update(vram)

    def on_phase_progress(clip_name: str, phase: str, current: int, total: int) -> None:
        job.phase = phase
        job.phase_current = current
        job.phase_total = total
        if phase == "keying":
            return
        if sandboxed and queue is not None:
            queue.update_job(job)
        manager.send_job_progress(
            job.id,
            clip_name,
            job.current_frame,
            job.total_frames,
            org_id=job.org_id,
            phase=phase,
            phase_current=current,
            phase_total=total,
        )
        check_cancelled()

    def on_warning(message: str) -> None:
        manager.send_job_warning(job.id, message, org_id=job.org_id, clip_name=job.clip_name)

    callbacks = {"on_progress": on_progress, "on_phase_progress": on_phase_progress, "on_warning": on_warning}
    if sandboxed:
        state = gpu_sandbox.get_pool().run(job, clip, clips_dir, on_vram=manager.send_vram_update, **callbacks)
    else:
        run_engine_job(service, clip, job, **callbacks)
        state = clip.state.value

    try:
        from backend.project import invalidate_preview_rev

        invalidate_preview_rev(clip.root_path)
    except Exception:
        pass

    # Saved while the job still counts as running, so no cleanup can slip in between.
    if job.job_type == JobType.INFERENCE:
        stamp_retention(clip.root_path)

    manager.send_clip_state_changed(job.clip_name, state, org_id=job.org_id)
    return clip_frames


def _record_keyed(service: CorridorKeyService, job: GPUJob, clips_dir: str) -> None:
    """Restart the clip's retention days after a successful keying."""
    if job.job_type != JobType.INFERENCE:
        return
    try:
        if job.org_id:
            from .org_isolation import resolve_node_clips_dir

            clips_dir = resolve_node_clips_dir(job.org_id) or clips_dir
        clip = _find_clip(service, clips_dir, job.clip_name)
        if clip is not None:
            stamp_retention(clip.root_path)
    except Exception:
        logger.warning("Failed to save the keying date for '%s'", job.clip_name, exc_info=True)


def _chain_next_pipeline_step(job: GPUJob, queue: JobState, clips_dir: str, service: CorridorKeyService) -> None:
    """If this was a pipeline job, submit the next step."""
    if not job.params.get("pipeline"):
        return
    if job.org_id:
        from .orgs import get_org_store

        if get_org_store().get_org(job.org_id) is None:
            logger.info("Pipeline chain skipped for '%s': org %s is deleted or missing", job.clip_name, job.org_id)
            return

    # Re-scan the clip to get its current state after this step completed
    clip = _find_clip(service, clips_dir, job.clip_name)
    if clip is None:
        return

    state = clip.state.value
    params = job.params  # carries pipeline config forward

    # If this job is part of a shard group, wait until ALL shards are done
    # before chaining the next step. Otherwise each shard would independently
    # try to chain, causing duplicate submissions or partial processing.
    if job.shard_group:
        if not queue.shard_group_all_done(job.shard_group):
            logger.debug(
                f"Pipeline chain: waiting for shard group {job.shard_group} to complete "
                f"before chaining next step for '{job.clip_name}'"
            )
            return
        # Check if any shards failed — don't chain on incomplete results
        progress = queue.shard_group_progress(job.shard_group)
        if progress.get("failed", 0) > 0 or progress.get("cancelled", 0) > 0:
            logger.warning(
                f"Pipeline chain: shard group {job.shard_group} has failures/cancellations "
                f"({progress.get('failed', 0)} failed, {progress.get('cancelled', 0)} cancelled), "
                f"skipping next step for '{job.clip_name}'"
            )
            manager.send_job_warning(
                job.id,
                f"Pipeline stopped: {progress.get('failed', 0)} shard(s) failed. "
                f"Retry failed shards or re-run the pipeline.",
                org_id=job.org_id,
                clip_name=job.clip_name,
            )
            return

    next_jobs: list[GPUJob] = []
    frame_count = int(clip.input_asset.frame_count or 0) if clip.input_asset else 0
    frame_range = params.get("frame_range")
    next_params = dict(params)
    if not (isinstance(frame_range, (list, tuple)) and len(frame_range) == 2):
        inf_params = params.get("inference_params") or {}
        fs, fe = inf_params.get("frame_start"), inf_params.get("frame_end")
        if fs is not None or fe is not None:
            start = 0 if fs is None else int(fs)
            end = frame_count - 1 if fe is None else int(fe)
            if frame_count <= 0 or start < 0 or start > end or end >= frame_count:
                logger.warning(
                    "Pipeline chain: invalid frame range %s..%s for '%s' (%d frames)",
                    start,
                    end,
                    job.clip_name,
                    frame_count,
                )
                manager.send_job_warning(
                    job.id,
                    f"Pipeline stopped: invalid frame range {start}..{end} for {frame_count} frames.",
                    org_id=job.org_id,
                    clip_name=job.clip_name,
                )
                return
            frame_range = [start, end]
            next_params["frame_range"] = frame_range
    if isinstance(frame_range, (list, tuple)) and len(frame_range) == 2:
        selected_frames = max(0, int(frame_range[1]) - int(frame_range[0]) + 1)
    else:
        selected_frames = frame_count
    next_params["_clip_frame_count"] = frame_count
    if state in ("RAW", "MASKED", "READY") and job.job_type != JobType.INFERENCE:
        next_jobs = [
            GPUJob(
                job_type=JobType.INFERENCE,
                clip_name=job.clip_name,
                params=next_params,
                billable_frames=selected_frames,
            )
        ]

    from .credit_guard import (
        check_credit_balance_by_org,
        job_price_for_job,
        owner_credit_lock,
        restrict_to_own_nodes,
    )
    from .routes.clips import set_job_min_vram

    for next_job in next_jobs:
        next_job.org_id = job.org_id
        next_job.submitted_by = job.submitted_by
        set_job_min_vram(next_job, clip)
        # Pin to the same node for single (non-sharded) jobs only
        if len(next_jobs) == 1 and job.claimed_by and not is_local_claimer(job.claimed_by):
            next_job.preferred_node = job.claimed_by

    if not next_jobs:
        return

    from .distributed import LockTimeout, LockUnavailable

    lock = None
    for attempt in range(3):
        # Short: a node waits for this answer, and its request times out after 30 s.
        candidate = owner_credit_lock(job.org_id, timeout=5.0)
        try:
            candidate.__enter__()
            lock = candidate
            break
        except (LockTimeout, LockUnavailable) as exc:
            logger.warning(
                "Pipeline chain: credit lock busy/unavailable for '%s' (attempt %d/3): %s",
                job.clip_name,
                attempt + 1,
                exc,
            )
            if attempt < 2:
                time.sleep(0.1 * (attempt + 1))

    if lock is None:
        manager.send_job_warning(
            job.id,
            "Pipeline stopped: could not verify GPU credits right now.",
            org_id=job.org_id,
            clip_name=job.clip_name,
        )
        return

    try:
        # Check credit balance before chaining (the initial pipeline submission
        # estimated the cost, but the balance or clip frame count may have changed)
        if job.params.get(OWN_NODES_ONLY):
            # Already limited to the owner's GPUs; this only adds the message for the user.
            try:
                for next_job in next_jobs:
                    restrict_to_own_nodes(next_job, job.org_id)
            except Exception:
                logger.exception("Pipeline chain: could not look up own nodes for '%s'", job.clip_name)
        elif job.org_id:
            problem: Exception | None = None
            try:
                est = sum(job_price_for_job(j, status="queued") for j in next_jobs)
                check_credit_balance_by_org(job.org_id, est, exclude_job_ids={job.id})
            except ValueError as e:  # out of credits
                try:
                    if not all(restrict_to_own_nodes(j, job.org_id) for j in next_jobs):
                        problem = e
                except Exception as lookup_error:
                    problem = lookup_error
            except Exception as e:
                problem = e
            if problem is not None:
                logger.warning(f"Pipeline chain: credit check failed for '{job.clip_name}': {problem}")
                manager.send_job_warning(
                    job.id,
                    "Pipeline stopped: insufficient GPU credits for next step.",
                    org_id=job.org_id,
                    clip_name=job.clip_name,
                )
                return

        for next_job in next_jobs:
            if queue.submit(next_job):
                logger.info(
                    f"Pipeline chain: {job.job_type.value} → {next_job.job_type.value} "
                    f"for '{job.clip_name}' (pinned to {next_job.preferred_node or 'any'})"
                )
    finally:
        lock.__exit__(None, None, None)


def _run_job(service: CorridorKeyService, job: GPUJob, queue: JobState, clips_dir: str) -> None:
    """Run a single job (called from thread pool). Job must already be claimed."""
    with _active_local_jobs_lock:
        _active_local_jobs[job.id] = job
    try:
        _run_job_inner(service, job, queue, clips_dir)
    finally:
        with _active_local_jobs_lock:
            _active_local_jobs.pop(job.id, None)


def _run_job_inner(service: CorridorKeyService, job: GPUJob, queue: JobState, clips_dir: str) -> None:
    """Inner job execution logic."""
    manager.send_job_status(job.id, JobStatus.RUNNING.value, org_id=job.org_id, clip_name=job.clip_name)

    # Use org-scoped clips dir if the job has an org_id
    job_clips_dir = clips_dir

    try:
        if job.org_id:
            from .org_isolation import resolve_node_clips_dir

            scoped = resolve_node_clips_dir(job.org_id)
            if scoped:
                job_clips_dir = scoped
        clip_frames: int | None = None
        if job.job_type == JobType.VIDEO_EXTRACT:
            clip = _find_clip(service, job_clips_dir, job.clip_name)
            if clip is None:
                raise CorridorKeyError(f"Clip '{job.clip_name}' not found")
            _execute_extraction(job, clip, job_clips_dir)
        elif job.job_type in _CPU_JOB_TYPES:
            raise CorridorKeyError(f"CPU job type '{job.job_type.value}' not yet implemented")
        else:
            clip_frames = _execute_gpu_job(service, job, job_clips_dir, queue=queue)

        settlement = None
        if job.org_id:
            from .credit_guard import decide_charge

            settlement = decide_charge(job, status=JobStatus.COMPLETED.value, clip_frame_count=clip_frames)
        if queue.complete_job(job, settlement=settlement) is False:
            return
        if settlement:
            from .credit_guard import settle_charge

            settle_charge(queue, settlement)
        manager.send_job_status(job.id, JobStatus.COMPLETED.value, org_id=job.org_id, clip_name=job.clip_name)

        # Auto-chain next pipeline step
        _chain_next_pipeline_step(job, queue, job_clips_dir, service)
    except JobCancelledError:
        settlement = None
        if job.org_id:
            from .credit_guard import decide_charge

            settlement = decide_charge(job, status=JobStatus.CANCELLED.value)
        if queue.mark_cancelled(job, settlement=settlement) is False:
            return
        manager.send_job_status(job.id, JobStatus.CANCELLED.value, org_id=job.org_id, clip_name=job.clip_name)
        # Charge only for frames really completed before cancellation
        if settlement:
            from .credit_guard import settle_charge

            settle_charge(queue, settlement)
        try:
            from .app import _save_history_snapshot

            _save_history_snapshot(queue)
        except Exception:
            logger.warning("Failed to save job history snapshot", exc_info=True)
    except Exception as e:
        error_msg = str(e)
        logger.exception(f"Job {job.id} failed: {error_msg}")
        # Map common errors to actionable user-facing messages
        client_msg = _friendly_error(e)
        if queue.fail_job(job, error_msg) is False:  # full detail in server-side history
            return
        from .usage_log import record_failed_job

        record_failed_job(job.org_id, time.time() - job.started_at if job.started_at else 0)
        manager.send_job_status(
            job.id, JobStatus.FAILED.value, error=client_msg, org_id=job.org_id, clip_name=job.clip_name
        )


# Track running GPU jobs
_running_gpu_count = 0
_running_gpu_lock = threading.Lock()


def _detect_local_gpu_count() -> int:
    """Detect number of local GPUs for worker concurrency."""
    try:
        import torch

        if torch.cuda.is_available():
            return max(1, torch.cuda.device_count())
    except Exception:
        pass
    return 1


def worker_loop(
    service: CorridorKeyService,
    queue: JobState,
    clips_dir: str,
    stop_event: threading.Event,
    max_gpu_workers: int = 0,  # 0 = auto-detect (1 per GPU)
    max_cpu_workers: int = 4,
) -> None:
    """Main worker loop with parallel execution.

    CPU jobs (extraction) run in a separate thread pool and never block GPU jobs.
    GPU jobs run in confined worker processes, one per GPU (``gpu_sandbox``),
    each driven by a thread here. With CK_LOCAL_GPU_SANDBOX=off they run in
    this process on a single GPU, or in GPUWorkerPool subprocesses on several.
    """
    global _running_gpu_count

    from .routes.admin import is_maintenance_active

    gpu_allowed = local_gpu_allowed()
    if not gpu_allowed:
        logger.warning(
            "Local GPU worker not started: CK_API_REPLICAS=%d. Every replica would compete for the "
            "same GPU, so GPU jobs are left for remote nodes. CPU jobs still run here.",
            api_replicas(),
        )
        max_gpu_workers = 0
    else:
        capable, reason = local_gpu_capable(force=True)
        _log_capability_state(capable, reason)
        if max_gpu_workers <= 0:
            max_gpu_workers = _detect_local_gpu_count() if capable else 1

    cpu_pool = ThreadPoolExecutor(max_workers=max_cpu_workers, thread_name_prefix="cpu-worker")

    sandbox = None
    if gpu_allowed and gpu_sandbox.enabled():
        sandbox = gpu_sandbox.configure_pool(max_gpu_workers)
        gpu_sandbox.set_pool(sandbox)

    # Unsandboxed: subprocess pool for multi-GPU, thread pool for single-GPU
    use_subprocess_pool = sandbox is None and max_gpu_workers > 1
    gpu_slots = sandbox.gpu_count if sandbox else 1
    gpu_subprocess_pool = None
    gpu_thread_pool = None

    if use_subprocess_pool:
        from .gpu_pool import GPUWorkerPool

        gpu_subprocess_pool = GPUWorkerPool()

        def _on_sp_progress(
            job_id,
            clip_name,
            current,
            total,
            phase=None,
            phase_current=None,
            phase_total=None,
        ):
            job = queue.find_job_by_id(job_id)
            oid = job.org_id if job else None
            if job:
                if current > 0 and (phase is None or phase == "") and job.phase in ("", "downloading", "first_pass"):
                    job.phase = "keying"
                if current > 0 or total > 0:
                    job.current_frame = current
                    job.total_frames = total
                if phase is not None:
                    job.phase = phase
                if phase_current is not None:
                    job.phase_current = phase_current
                if phase_total is not None:
                    job.phase_total = phase_total
                queue.update_job(job)
            manager.send_job_progress(
                job_id,
                clip_name,
                job.current_frame if job else current,
                job.total_frames if job else total,
                org_id=oid,
                phase=phase,
                phase_current=phase_current,
                phase_total=phase_total,
            )

        def _on_sp_warning(job_id, message):
            job = queue.find_job_by_id(job_id)
            oid = job.org_id if job else None
            manager.send_job_warning(job_id, message, org_id=oid, clip_name=job.clip_name if job else None)

        def _on_sp_completed(job_id, clip_name, clip_state):
            job = queue.find_job_by_id(job_id)
            if job:
                oid = job.org_id
                _record_keyed(service, job, clips_dir)  # before the job counts as finished
                settlement = None
                if oid:
                    from .credit_guard import decide_charge

                    settlement = decide_charge(job, status=JobStatus.COMPLETED.value)
                if queue.complete_job(job, settlement=settlement) is False:
                    return
                if settlement:
                    from .credit_guard import settle_charge

                    settle_charge(queue, settlement)
                manager.send_job_status(job_id, JobStatus.COMPLETED.value, org_id=oid, clip_name=clip_name)
                manager.send_clip_state_changed(clip_name, clip_state, org_id=oid)
                # Use org-scoped clips dir for pipeline chaining
                sp_clips_dir = clips_dir
                if oid:
                    from .org_isolation import resolve_node_clips_dir

                    try:
                        scoped = resolve_node_clips_dir(oid)
                    except ValueError:
                        logger.info("Pipeline chain skipped for '%s': org %s is deleted or missing", clip_name, oid)
                        return
                    if scoped:
                        sp_clips_dir = scoped
                _chain_next_pipeline_step(job, queue, sp_clips_dir, service)
            else:
                logger.error(f"Subprocess completed job {job_id} but job not found in queue")
                manager.send_job_status(job_id, JobStatus.COMPLETED.value)

        def _on_sp_failed(job_id, error):
            job = queue.find_job_by_id(job_id)
            if job:
                oid = job.org_id
                if queue.fail_job(job, error) is False:  # full detail in server-side history
                    return
                manager.send_job_status(
                    job_id,
                    JobStatus.FAILED.value,
                    error="Internal processing error",
                    org_id=oid,
                    clip_name=job.clip_name,
                )
            else:
                logger.error(f"Subprocess failed job {job_id} but job not found in queue: {error}")

        gpu_subprocess_pool.set_callbacks(
            on_progress=_on_sp_progress,
            on_warning=_on_sp_warning,
            on_completed=_on_sp_completed,
            on_failed=_on_sp_failed,
        )
        gpu_subprocess_pool.start()
        logger.info(
            f"Worker pool started (GPU subprocesses: {gpu_subprocess_pool.gpu_count}, CPU workers: {max_cpu_workers})"
        )
    elif gpu_allowed:
        gpu_thread_pool = ThreadPoolExecutor(max_workers=gpu_slots, thread_name_prefix="gpu-worker")
        logger.info(f"Worker pool started (GPU workers: {gpu_slots}, CPU workers: {max_cpu_workers})")
    else:
        logger.info(f"Worker pool started (GPU workers: 0, CPU workers: {max_cpu_workers})")

    def _on_gpu_done(future, job=None):
        global _running_gpu_count
        with _running_gpu_lock:
            _running_gpu_count -= 1

    _cpu_types = [t.value for t in _CPU_JOB_TYPES]
    _gpu_types = [t.value for t in JobType if t not in _CPU_JOB_TYPES]

    while not stop_event.is_set():
        if is_draining():  # a job claimed now would die with the process
            stop_event.wait(0.5)
            continue

        if is_maintenance_active():  # running jobs finish, queued ones wait
            stop_event.wait(2.0)
            continue

        # Always try CPU jobs first — they never block on GPU availability
        cpu_job = queue.claim_job(local_claimer_id(), accepted_types=_cpu_types)
        if cpu_job:
            cpu_pool.submit(_run_job, service, cpu_job, queue, clips_dir)
            continue

        # Check if there are GPU jobs to process
        peeked = queue.next_job()
        if peeked is None:
            stop_event.wait(0.5)
            continue

        if peeked.job_type in _CPU_JOB_TYPES:
            # CPU job that wasn't claimable (e.g. preferred_node mismatch) — wait
            stop_event.wait(0.5)
            continue

        if not (gpu_allowed and get_local_gpu_enabled()):
            stop_event.wait(1.0)
            continue

        capable, reason = local_gpu_capable()
        _log_capability_state(capable, reason)
        if not capable:
            stop_event.wait(1.0)
            continue

        # Claim delay: give remote nodes a head start on GPU jobs
        claim_delay = get_local_claim_delay()
        if claim_delay > 0:
            stop_event.wait(claim_delay)
            # Re-check if job was claimed by a node during the delay
            if queue.next_job() is not peeked:
                continue

        if use_subprocess_pool and gpu_subprocess_pool:
            # Multi-GPU: dispatch to subprocess pool
            if not gpu_subprocess_pool.has_idle_gpu():
                stop_event.wait(0.5)
                continue
            job = queue.claim_job(
                local_claimer_id(),
                accepted_types=_gpu_types,
            )
            if job is None:
                _wait_for_job_claim(stop_event)
                continue
            pool_clips_dir = clips_dir
            try:
                if job.org_id:
                    from .org_isolation import resolve_node_clips_dir

                    pool_clips_dir = resolve_node_clips_dir(job.org_id) or clips_dir
                problem = verify_clip_frame_count(job, _find_clip(service, pool_clips_dir, job.clip_name))
            except ValueError:
                problem = f"Organization '{job.org_id}' is deleted or missing"
            except Exception:
                # Anything escaping here would end the dispatcher thread for good.
                logger.exception("Could not check clip '%s' for job %s", job.clip_name, job.id)
                problem = f"Could not read clip '{job.clip_name}'. Please resubmit."
            if problem:
                if queue.fail_job(job, problem) is not False:
                    manager.send_job_status(
                        job.id, JobStatus.FAILED.value, error=problem, org_id=job.org_id, clip_name=job.clip_name
                    )
                continue
            if not gpu_subprocess_pool.submit(job, pool_clips_dir):
                # All GPUs busy (race): back to the queue, or cancelled if the user asked meanwhile.
                from .reaper import release_job

                release_job(queue, job)
                stop_event.wait(0.5)
        else:
            # One thread per GPU slot (never sleep inside the lock). The VRAM
            # gate only applies to a single GPU: it measures the first one.
            claimed_job = None
            with _running_gpu_lock:
                if _running_gpu_count < gpu_slots and (gpu_slots > 1 or _can_start_gpu_job()):
                    claimed_job = queue.claim_job(
                        local_claimer_id(),
                        accepted_types=_gpu_types,
                    )
                    if claimed_job is not None:
                        _running_gpu_count += 1

            if claimed_job is None:
                stop_event.wait(0.5)
                continue

            future = gpu_thread_pool.submit(_run_job, service, claimed_job, queue, clips_dir)
            future.add_done_callback(lambda f, j=claimed_job: _on_gpu_done(f, j))

    logger.info("Shutting down worker pools")
    if gpu_subprocess_pool:
        gpu_subprocess_pool.stop()
    if gpu_thread_pool:
        gpu_thread_pool.shutdown(wait=True, cancel_futures=True)
    if sandbox:
        sandbox.close()
        gpu_sandbox.set_pool(None)
    cpu_pool.shutdown(wait=True, cancel_futures=True)
    logger.info("Worker pools stopped")


def start_worker(
    service: CorridorKeyService,
    queue: JobState,
    clips_dir: str,
    stop_event: threading.Event | None = None,
) -> tuple[threading.Thread, threading.Event]:
    """Start the worker daemon thread. Returns (thread, stop_event)."""
    if stop_event is None:
        stop_event = threading.Event()
    thread = threading.Thread(
        target=worker_loop,
        args=(service, queue, clips_dir, stop_event),
        daemon=True,
        name="worker-dispatcher",
    )
    thread.start()
    return thread, stop_event
