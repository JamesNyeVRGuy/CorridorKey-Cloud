"""GPU job queue with mutual exclusion.

Ensures only ONE GPU job runs at a time across all job types. This prevents VRAM
contention — CorridorKey alone needs ~22.7GB of 24GB.

Design:
    - Thread-safe queue of GPUJob dataclasses
    - Single consumer loop (designed to be driven by a QThread in the UI,
      or called directly in CLI mode)
    - Jobs carry a cancel flag checked between frames
    - Callbacks for progress, warnings, completion, errors
    - Jobs have stable IDs assigned at creation time
    - Deduplication prevents double-submit of same clip+job_type
    - Job history preserved for UI display (cancelled/completed/failed)
    - Multiple jobs can run simultaneously (local + remote nodes)
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from .errors import JobCancelledError
from .vram import MIN_VRAM_INFERENCE_HIGH_RES_GB, vram_meets_requirement

logger = logging.getLogger(__name__)


# Removed job types that still exist in Postgres history, Redis, or old nodes'
# accepted_types. They all map to inference in CorridorKey 2.0.
LEGACY_JOB_TYPES: frozenset[str] = frozenset({"gvm_alpha", "videomama_alpha"})


def normalize_job_type(value: str) -> str:
    """Map removed legacy job type names to ``"inference"``."""
    return "inference" if value in LEGACY_JOB_TYPES else value


def normalize_job_types(values: list[str]) -> list[str]:
    """``normalize_job_type`` over a list, without duplicates."""
    return list(dict.fromkeys(normalize_job_type(v) for v in values))


class JobType(Enum):
    INFERENCE = "inference"
    PREVIEW_REPROCESS = "preview_reprocess"
    VIDEO_EXTRACT = "video_extract"
    VIDEO_STITCH = "video_stitch"
    # An inference job rendered again on another owner's node to check the first
    # result. Nodes see it as plain "inference"; the local worker never runs it.
    VERIFY_INFERENCE = "verify_inference"

    @classmethod
    def _missing_(cls, value: object) -> JobType | None:
        if isinstance(value, str) and value in LEGACY_JOB_TYPES:
            return cls.INFERENCE
        return None


# Job param listing the claimer tags that may not claim a verification job.
VERIFY_NOT_BY = "_verify_not_by"

_WAITING_ENGINE_PREFIX = "Waiting for a node with "

# Job param: the org ids whose nodes may run the job. Set when an org is out of credits: on the GPUs of
# its owner the job is free, so nobody else may run it.
OWN_NODES_ONLY = "_own_nodes_only"

LOCAL_CLAIMER = "local"
LOCAL_CLAIMER_PREFIX = "local:"


def is_local_claimer(claimer_id: str | None) -> bool:
    """True for local worker claims (legacy ``"local"`` or ``"local:<instance>"``)."""
    return bool(claimer_id) and (claimer_id == LOCAL_CLAIMER or claimer_id.startswith(LOCAL_CLAIMER_PREFIX))


def _org_key(org_id: str | None) -> str:
    """Normalize None/empty org IDs so orgless jobs share one group."""
    return org_id or ""


class JobStatus(Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass
class GPUJob:
    """A single GPU job to be executed."""

    job_type: JobType
    clip_name: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    params: dict[str, Any] = field(default_factory=dict)
    status: JobStatus = JobStatus.QUEUED
    _cancel_requested: bool = field(default=False, repr=False)
    error_message: str | None = None
    claimed_by: str | None = None  # node_id or "local"
    preferred_node: str | None = None  # prefer dispatching to this node (pipeline pinning)
    submitted_by: str | None = None  # user_id of who submitted the job (CRKY-66)
    org_id: str | None = None  # org that owns this job (CRKY-66)
    started_at: float = 0  # timestamp when job started running
    completed_at: float = 0  # timestamp when job finished (for duration calc)
    priority: int = 0  # higher = processed first
    queued_at: float = field(default_factory=time.time)  # when first submitted; 0 = unknown
    shard_group: str | None = None  # links shards of the same job
    shard_index: int = 0  # which shard this is (0-based)
    shard_total: int = 1  # total number of shards
    min_vram_gb: float = 0.0  # minimum GPU VRAM required to run this job (0 = any)
    billable_frames: int | None = None  # server-set frame count (None = legacy, 0 = zero); never modified by nodes

    # Progress tracking
    current_frame: int = 0
    total_frames: int = 0
    phase: str = ""  # "", "first_pass", "keying", "uploading"
    phase_current: int = 0
    phase_total: int = 0
    last_progress_at: float = 0  # timestamp of last progress update (stall detection)

    def request_cancel(self) -> None:
        """Signal that this job should stop at the next frame boundary."""
        self._cancel_requested = True

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_requested

    def check_cancelled(self) -> None:
        """Raise JobCancelledError if cancel was requested. Call between frames."""
        if self._cancel_requested:
            raise JobCancelledError(self.clip_name, self.current_frame)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dict for Redis/JSON storage. Lossless round-trip with from_dict()."""
        return {
            "id": self.id,
            "job_type": self.job_type.value,
            "clip_name": self.clip_name,
            "params": self.params,
            "status": self.status.value,
            "error_message": self.error_message,
            "claimed_by": self.claimed_by,
            "preferred_node": self.preferred_node,
            "submitted_by": self.submitted_by,
            "org_id": self.org_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "priority": self.priority,
            "queued_at": self.queued_at,
            "shard_group": self.shard_group,
            "shard_index": self.shard_index,
            "shard_total": self.shard_total,
            "min_vram_gb": self.min_vram_gb,
            "billable_frames": self.billable_frames,
            "current_frame": self.current_frame,
            "total_frames": self.total_frames,
            "phase": self.phase,
            "phase_current": self.phase_current,
            "phase_total": self.phase_total,
            "last_progress_at": self.last_progress_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> GPUJob:
        """Reconstruct a GPUJob from a dict. Inverse of to_dict()."""
        job = cls(
            job_type=JobType(d["job_type"]),
            clip_name=d["clip_name"],
            params=d.get("params", {}),
        )
        job.id = d["id"]
        job.status = JobStatus(d["status"])
        job.error_message = d.get("error_message")
        job.claimed_by = d.get("claimed_by")
        job.preferred_node = d.get("preferred_node")
        job.submitted_by = d.get("submitted_by")
        job.org_id = d.get("org_id")
        job.started_at = d.get("started_at", 0)
        job.completed_at = d.get("completed_at", 0)
        job.priority = d.get("priority", 0)
        job.queued_at = d.get("queued_at", 0)
        job.shard_group = d.get("shard_group")
        job.shard_index = d.get("shard_index", 0)
        job.shard_total = d.get("shard_total", 1)
        job.min_vram_gb = float(d.get("min_vram_gb", 0) or 0)
        if d["job_type"] in LEGACY_JOB_TYPES:  # the removed matte jobs asked for more than inference needs
            job.min_vram_gb = min(job.min_vram_gb, MIN_VRAM_INFERENCE_HIGH_RES_GB)
        raw_billable = d.get("billable_frames")
        job.billable_frames = None if raw_billable is None else max(0, int(raw_billable))
        job.current_frame = d.get("current_frame", 0)
        job.total_frames = d.get("total_frames", 0)
        job.phase = d.get("phase", "")
        job.phase_current = d.get("phase_current", 0)
        job.phase_total = d.get("phase_total", 0)
        job.last_progress_at = d.get("last_progress_at", 0)
        return job


# Callback type aliases
ProgressCallback = Callable[[str, int, int], None]  # clip_name, current, total
WarningCallback = Callable[[str], None]  # message
CompletionCallback = Callable[[str], None]  # clip_name
ErrorCallback = Callable[[str, str], None]  # clip_name, error_message


class GPUJobQueue:
    """Thread-safe GPU job queue supporting multiple concurrent running jobs.

    Usage (CLI mode):
        queue = GPUJobQueue()
        queue.submit(GPUJob(JobType.INFERENCE, "shot1", params={...}))
        queue.submit(GPUJob(JobType.VIDEO_EXTRACT, "shot2", params={...}))

        # Process all jobs sequentially
        while queue.has_pending:
            job = queue.next_job()
            if job:
                queue.start_job(job)
                try:
                    run_the_job(job)  # your processing function
                    queue.complete_job(job)
                except Exception as e:
                    queue.fail_job(job, str(e))

    Usage (distributed):
        Multiple workers (local + remote nodes) can claim and run jobs
        simultaneously. All running jobs are tracked and visible in the API.
    """

    _MAX_HISTORY = 1000  # Cap history to prevent unbounded memory growth

    def __init__(self):
        self._queue: deque[GPUJob] = deque()
        self._lock = threading.Lock()
        self._running_jobs: list[GPUJob] = []
        self._history: list[GPUJob] = []  # completed/cancelled/failed jobs for UI display
        self._settlements: dict[str, dict[str, Any]] = {}  # waiting credit charges keyed by settlement id
        # Callbacks (set by UI or CLI)
        self.on_progress: ProgressCallback | None = None
        self.on_warning: WarningCallback | None = None
        self.on_completion: CompletionCallback | None = None
        self.on_error: ErrorCallback | None = None

    def _add_to_history(self, job: GPUJob) -> None:
        """Append a job to history, evicting oldest if over capacity. Must hold _lock."""
        self._history.append(job)
        if len(self._history) > self._MAX_HISTORY:
            self._history = self._history[-self._MAX_HISTORY :]

    def submit(self, job: GPUJob) -> bool:
        """Add a job to the queue. Returns False if duplicate detected.

        PREVIEW_REPROCESS uses replacement semantics — any existing preview
        reprocess in the queue for the same org is replaced by the new one (latest-only).
        """
        with self._lock:
            job_org = _org_key(job.org_id)
            # PREVIEW_REPROCESS: replace existing queued preview jobs for this org (latest-only)
            if job.job_type == JobType.PREVIEW_REPROCESS:
                replaced = [
                    j for j in self._queue if j.job_type == JobType.PREVIEW_REPROCESS and _org_key(j.org_id) == job_org
                ]
                for old in replaced:
                    self._queue.remove(old)
                    old.status = JobStatus.CANCELLED
                    logger.debug(f"Preview reprocess [{old.id}] replaced by [{job.id}]")
            else:
                # Deduplication: reject if same org+clip+job_type already queued or running
                # Sharded jobs (shard_group set) bypass dedup — they're intentional splits
                if not job.shard_group:
                    for existing in self._queue:
                        if (
                            existing.clip_name == job.clip_name
                            and existing.job_type == job.job_type
                            and _org_key(existing.org_id) == job_org
                        ):
                            logger.warning(
                                f"Duplicate job rejected: {job.job_type.value} for '{job.clip_name}' "
                                f"(already queued as {existing.id})"
                            )
                            return False
                    for running in self._running_jobs:
                        if (
                            running.clip_name == job.clip_name
                            and running.job_type == job.job_type
                            and _org_key(running.org_id) == job_org
                            and running.status == JobStatus.RUNNING
                        ):
                            logger.warning(
                                f"Duplicate job rejected: {job.job_type.value} for '{job.clip_name}' "
                                f"(already running as {running.id})"
                            )
                            return False

            job.status = JobStatus.QUEUED
            self._insert_by_priority(job)
            logger.info(f"Job queued [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
            return True

    def _insert_by_priority(self, job: GPUJob) -> None:
        """Insert sorted by priority (higher first). Same priority = FIFO. Caller holds the lock."""
        for idx, other in enumerate(self._queue):
            if other.priority < job.priority:
                self._queue.insert(idx, job)
                return
        self._queue.append(job)

    def next_job(self) -> GPUJob | None:
        """Get the next pending job without starting it. Returns None if empty."""
        with self._lock:
            if self._queue:
                return self._queue[0]
            return None

    def claim_job(
        self,
        claimer_id: str = "local",
        accepted_types: list[str] | None = None,
        org_id: str | None = None,
        exclude_orgs: set[str] | None = None,
        engines: list[str] | None = None,
        default_engine: str | None = None,
        vram_gb: float | None = None,
        claimer_tags: list[str] | None = None,
        claimer_org: str | None = None,
    ) -> GPUJob | None:
        """Atomically pop the next job and mark it as running.

        Args:
            claimer_id: Identifier of the worker claiming the job (node_id or "local").
            accepted_types: Job types this claimer can handle. None or empty = all types.
            org_id: Org filter — only claim jobs from this org. None = any org (CRKY-19).
            exclude_orgs: Skip jobs from these orgs (shared node opt-out).
            vram_gb: Total VRAM (GB) of the claiming GPU. None or <= 0 disables VRAM filtering.
            claimer_tags: Who the claimer is (node, owner, org). Verification jobs
                skip claimers sharing a tag with the node being checked.
            claimer_org: Org the claiming node belongs to. Jobs marked OWN_NODES_ONLY list who may claim them.

        Returns:
            The claimed job, or None if no claimable job is available.
        """
        # CPU-bound jobs that need the local filesystem — never dispatch to nodes
        _LOCAL_ONLY = {JobType.VIDEO_EXTRACT, JobType.VIDEO_STITCH}

        with self._lock:
            for i, job in enumerate(self._queue):
                # Skip jobs pinned to a different node
                if job.preferred_node and job.preferred_node != claimer_id:
                    continue
                # Extract/stitch must run locally (need source video on disk)
                if not is_local_claimer(claimer_id) and job.job_type in _LOCAL_ONLY:
                    continue
                # Skip jobs this claimer can't handle
                is_verify = job.job_type == JobType.VERIFY_INFERENCE
                seen_type = JobType.INFERENCE.value if is_verify else job.job_type.value
                if accepted_types and seen_type not in normalize_job_types(accepted_types):
                    continue
                if is_verify and (
                    is_local_claimer(claimer_id)
                    or not claimer_tags
                    or set(claimer_tags) & set(job.params.get(VERIFY_NOT_BY, []))
                ):
                    continue
                # Skip jobs from other orgs (CRKY-19)
                if org_id and job.org_id and job.org_id != org_id:
                    continue
                # Skip jobs from orgs that opted out of shared nodes
                if exclude_orgs and job.org_id and job.org_id in exclude_orgs:
                    continue
                # Skip jobs their org can't pay for, unless this is the org's own node
                if (
                    job.params.get(OWN_NODES_ONLY)
                    and job.job_type not in _LOCAL_ONLY
                    and claimer_org not in job.params[OWN_NODES_ONLY]
                ):
                    continue
                # Skip jobs that need more VRAM than this GPU has
                if vram_gb is not None and vram_gb > 0 and not vram_meets_requirement(vram_gb, job.min_vram_gb):
                    continue

                del self._queue[i]
                if job.error_message and job.error_message.startswith(_WAITING_ENGINE_PREFIX):
                    job.error_message = None
                job.status = JobStatus.RUNNING
                job.claimed_by = claimer_id
                job.started_at = time.time()
                job.last_progress_at = job.started_at
                self._running_jobs.append(job)
                logger.info(f"Job claimed [{job.id}] by {claimer_id}: {job.job_type.value} for '{job.clip_name}'")
                return job
            return None

    def start_job(self, job: GPUJob) -> None:
        """Mark a job as running. Must be called before processing."""
        with self._lock:
            if job in self._queue:
                self._queue.remove(job)
            job.status = JobStatus.RUNNING
            if job not in self._running_jobs:
                self._running_jobs.append(job)
            logger.info(f"Job started [{job.id}]: {job.job_type.value} for '{job.clip_name}'")

    def complete_job(self, job: GPUJob, settlement: dict[str, Any] | None = None) -> bool:
        """Mark a running job as successfully completed. Returns False if not running."""
        with self._lock:
            if job.status != JobStatus.RUNNING or job not in self._running_jobs:
                return False
            job.status = JobStatus.COMPLETED
            job.completed_at = time.time()
            self._running_jobs.remove(job)
            self._add_to_history(job)
            if settlement is not None:
                self._settlements[settlement["id"]] = dict(settlement)
            logger.info(f"Job completed [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
        # Emit AFTER lock release (Codex: no deadlock risk)
        if self.on_completion:
            self.on_completion(job.clip_name)
        return True

    def fail_job(self, job: GPUJob, error: str) -> bool:
        """Mark a running job as failed. Returns False if not running."""
        with self._lock:
            if job.status != JobStatus.RUNNING or job not in self._running_jobs:
                return False
            job.status = JobStatus.FAILED
            job.error_message = error
            self._running_jobs.remove(job)
            self._add_to_history(job)
            logger.error(f"Job failed [{job.id}]: {job.job_type.value} for '{job.clip_name}': {error}")
        # Emit AFTER lock release
        if self.on_error:
            self.on_error(job.clip_name, error)
        return True

    def move_job(self, job_id: str, position: int) -> bool:
        """Move a queued job to a specific position (0 = front). Returns False if not found."""
        with self._lock:
            for i, job in enumerate(self._queue):
                if job.id == job_id:
                    del self._queue[i]
                    pos = max(0, min(position, len(self._queue)))
                    self._queue.insert(pos, job)
                    logger.info(f"Job [{job_id}] moved to position {pos}")
                    return True
            return False

    def set_job_priority(self, job_id: str, priority: int) -> bool:
        """Put a queued job last among jobs of *priority*. Returns False if it isn't queued."""
        with self._lock:
            job = next((j for j in self._queue if j.id == job_id), None)
            if job is None:
                return False
            self._queue.remove(job)
            job.priority = priority
            self._insert_by_priority(job)
            return True

    def requeue_job(self, job: GPUJob) -> bool:
        """Return a running job to the front of its priority group (e.g. orphan reaper).

        Returns False, and changes nothing, if the job no longer runs for the same claimer or is being cancelled.
        """
        with self._lock:
            current = next((running for running in self._running_jobs if running.id == job.id), None)
            if current is None or current.status != JobStatus.RUNNING or current.is_cancelled:
                return False
            if (current.claimed_by, current.started_at) != (job.claimed_by, job.started_at):
                return False
            snapshot, job = job, current
            job.status = JobStatus.QUEUED
            job.claimed_by = None
            job.current_frame = 0
            job.total_frames = 0
            job.phase = ""
            job.phase_current = 0
            job.phase_total = 0
            job.last_progress_at = 0
            if job in self._running_jobs:
                self._running_jobs.remove(job)
            front = next((i for i, other in enumerate(self._queue) if other.priority <= job.priority), len(self._queue))
            self._queue.insert(front, job)
            if snapshot is not job:  # the caller reads the new state from the job it passed
                vars(snapshot).update(vars(job))
            logger.info(f"Job requeued [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
            return True

    def mark_cancelled(self, job: GPUJob, settlement: dict[str, Any] | None = None) -> bool:
        """Mark a running job as cancelled AND remove from running list. Returns False if not running."""
        with self._lock:
            if job.status != JobStatus.RUNNING or job not in self._running_jobs:
                return False
            job.status = JobStatus.CANCELLED
            self._running_jobs.remove(job)
            self._add_to_history(job)
            if settlement is not None:
                self._settlements[settlement["id"]] = dict(settlement)
            logger.info(f"Job cancelled [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
            return True

    def pending_settlements(self) -> list[dict[str, Any]]:
        """Return waiting credit charges, oldest first."""
        with self._lock:
            items = [dict(v) for v in self._settlements.values()]
        items.sort(key=lambda s: (float(s.get("created_at") or 0.0), str(s.get("id") or "")))
        return items

    def remove_settlement(self, settlement_id: str) -> None:
        """Remove a settled credit charge by id."""
        if not settlement_id:
            return
        with self._lock:
            self._settlements.pop(settlement_id, None)

    def cancel_job(self, job: GPUJob) -> None:
        """Request cancellation of a specific job."""
        with self._lock:
            if job.status == JobStatus.QUEUED:
                if job in self._queue:
                    self._queue.remove(job)
                job.status = JobStatus.CANCELLED
                self._add_to_history(job)
                logger.info(f"Job removed from queue [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
            elif job.status == JobStatus.RUNNING:
                # Signal cancel — worker calls mark_cancelled() after catching JobCancelledError
                job.request_cancel()
                logger.info(f"Job cancel requested [{job.id}]: {job.job_type.value} for '{job.clip_name}'")

    def cancel_current(self) -> None:
        """Cancel all currently running jobs."""
        with self._lock:
            for job in self._running_jobs:
                if job.status == JobStatus.RUNNING:
                    job.request_cancel()

    def cancel_all(self) -> None:
        """Cancel all running jobs and clear the queue."""
        with self._lock:
            # Cancel running
            for job in self._running_jobs:
                if job.status == JobStatus.RUNNING:
                    job.request_cancel()
            # Clear queue — preserve in history
            for job in self._queue:
                job.status = JobStatus.CANCELLED
                self._add_to_history(job)
            self._queue.clear()
            logger.info("All jobs cancelled")

    def report_progress(self, clip_name: str, current: int, total: int) -> None:
        """Report progress for a job by clip name. Called by processing code."""
        with self._lock:
            for job in self._running_jobs:
                if job.clip_name == clip_name and job.status == JobStatus.RUNNING:
                    job.current_frame = current
                    job.total_frames = total
                    job.last_progress_at = time.time()
                    break
        if self.on_progress:
            self.on_progress(clip_name, current, total)

    def report_warning(self, message: str) -> None:
        """Report a non-fatal warning. Called by processing code."""
        logger.warning(message)
        if self.on_warning:
            self.on_warning(message)

    def find_job_by_id(self, job_id: str) -> GPUJob | None:
        """Find a job by ID in running, queue, or history."""
        with self._lock:
            for job in self._running_jobs:
                if job.id == job_id:
                    return job
            for job in self._queue:
                if job.id == job_id:
                    return job
            for job in self._history:
                if job.id == job_id:
                    return job
        return None

    def shard_group_progress(self, shard_group: str) -> dict:
        """Get combined progress for all shards in a group."""
        with self._lock:
            all_jobs = list(self._running_jobs) + list(self._queue) + self._history
            shards = [j for j in all_jobs if j.shard_group == shard_group]
            if not shards:
                return {
                    "total_shards": 0,
                    "completed": 0,
                    "running": 0,
                    "failed": 0,
                    "current_frame": 0,
                    "total_frames": 0,
                }

            completed = sum(1 for s in shards if s.status == JobStatus.COMPLETED)
            running = sum(1 for s in shards if s.status == JobStatus.RUNNING)
            failed = sum(1 for s in shards if s.status == JobStatus.FAILED)
            cancelled = sum(1 for s in shards if s.status == JobStatus.CANCELLED)
            current = sum(s.current_frame for s in shards)
            total = sum(s.total_frames for s in shards)

            return {
                "shard_group": shard_group,
                "total_shards": len(shards),
                "completed": completed,
                "running": running,
                "failed": failed,
                "cancelled": cancelled,
                "current_frame": current,
                "total_frames": total,
            }

    def shard_group_all_done(self, shard_group: str) -> bool:
        """Check if all shards in a group have completed (or failed)."""
        if not shard_group:
            return True
        with self._lock:
            all_jobs = list(self._running_jobs) + list(self._queue) + self._history
            shards = [j for j in all_jobs if j.shard_group == shard_group]
            if not shards:
                return True
            return all(s.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED) for s in shards)

    def cancel_shard_group(self, shard_group: str) -> int:
        """Cancel all shards in a group. Returns the number cancelled."""
        cancelled = 0
        with self._lock:
            # Cancel queued shards
            to_remove = [j for j in self._queue if j.shard_group == shard_group]
            for job in to_remove:
                self._queue.remove(job)
                job.status = JobStatus.CANCELLED
                self._add_to_history(job)
                cancelled += 1
            # Request cancel on running shards
            for job in self._running_jobs:
                if job.shard_group == shard_group and job.status == JobStatus.RUNNING:
                    job.request_cancel()
                    cancelled += 1
        if cancelled:
            logger.info(f"Cancelled {cancelled} shards in group {shard_group}")
        return cancelled

    def retry_failed_shards(self, shard_group: str) -> list["GPUJob"]:
        """Re-submit failed shards from a group. Returns new jobs."""
        new_jobs = []
        with self._lock:
            failed = [j for j in self._history if j.shard_group == shard_group and j.status == JobStatus.FAILED]
            for old in failed:
                job = GPUJob(
                    job_type=old.job_type,
                    clip_name=old.clip_name,
                    params=dict(old.params),
                    shard_group=old.shard_group,
                    shard_index=old.shard_index,
                    shard_total=old.shard_total,
                    org_id=old.org_id,
                    submitted_by=old.submitted_by,
                    min_vram_gb=old.min_vram_gb,
                    billable_frames=old.billable_frames,
                )
                new_jobs.append(job)
        # Submit outside lock
        submitted = []
        for job in new_jobs:
            if self.submit(job):
                submitted.append(job)
        return submitted

    def clear_history(self) -> None:
        """Clear job history (for UI reset)."""
        with self._lock:
            self._history.clear()

    def remove_job(self, job_id: str) -> None:
        """Remove a single finished job from history."""
        with self._lock:
            self._history = [j for j in self._history if j.id != job_id]

    @property
    def has_pending(self) -> bool:
        with self._lock:
            return len(self._queue) > 0

    @property
    def current_job(self) -> GPUJob | None:
        """Return the first running job (backward compat). Use running_jobs for all."""
        with self._lock:
            return self._running_jobs[0] if self._running_jobs else None

    @property
    def running_jobs(self) -> list[GPUJob]:
        """Return a copy of all currently running jobs."""
        with self._lock:
            return list(self._running_jobs)

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def queue_snapshot(self) -> list[GPUJob]:
        """Return a copy of the current queue for display purposes."""
        with self._lock:
            return list(self._queue)

    @property
    def history_snapshot(self) -> list[GPUJob]:
        """Return a copy of job history for display purposes."""
        with self._lock:
            return list(self._history)

    @property
    def all_jobs_snapshot(self) -> list[GPUJob]:
        """Return running + queued + history for full queue panel display."""
        with self._lock:
            result = list(self._running_jobs)
            result.extend(self._queue)
            result.extend(self._history)
            return result
