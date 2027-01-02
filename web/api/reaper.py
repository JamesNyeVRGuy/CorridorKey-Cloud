"""Job reaper -- requeues orphaned and stalled jobs.

A job whose user already asked to cancel it is cancelled instead of requeued.

Runs as a background thread on the server. Every 30 seconds, checks
all running jobs for two conditions:
1. Dead node: heartbeat timed out, job is requeued immediately.
2. Stalled job: node is alive but no progress for CK_STALL_TIMEOUT
   seconds (default 600). Catches GPU hangs, infinite loops, etc.

In multi-instance mode (Redis), one replica per interval runs the reaper
(CRKY-105 Phase 4).
"""

from __future__ import annotations

import logging
import os
import threading
import time

from backend.job_queue import GPUJob, JobStatus

from .distributed import run_once_per_interval
from .replica_liveness import is_local_claimer, is_replica_alive, local_instance_id
from .result_verification import abandon, expire_stale, is_verification
from .state import JobState, NodeState
from .ws import manager

logger = logging.getLogger(__name__)

_REAP_INTERVAL = 30  # seconds

# Max seconds a running job can go without progress before being reaped.
# Covers download (up to 300s) + model compilation (up to 60s) + buffer.
# Set CK_STALL_TIMEOUT=0 to disable stall detection.
_STALL_TIMEOUT = int(os.environ.get("CK_STALL_TIMEOUT", "600"))


def release_job(queue: JobState, job: GPUJob) -> JobStatus | None:
    """Take a running job away from its node: back to the queue, or cancelled if the user asked.

    Returns None, and changes nothing, if the job finished or changed hands in the meantime.
    """
    cancelled = queue.is_cancel_requested(job)
    if cancelled or not queue.requeue_job(job):
        # requeue_job also refuses a job whose cancel came in after the first look, so look again.
        if not (cancelled or queue.is_cancel_requested(job)):
            return None
        settlement = None
        if job.org_id and not is_verification(job):
            from .credit_guard import decide_charge

            settlement = decide_charge(job, status=JobStatus.CANCELLED.value)
        if queue.mark_cancelled(job, settlement=settlement) is False:
            return None
        if settlement:
            from .credit_guard import settle_charge

            settle_charge(queue, settlement)
    if not is_verification(job):
        manager.send_job_status(job.id, job.status.value, org_id=job.org_id, clip_name=job.clip_name)
    elif job.status == JobStatus.CANCELLED:
        abandon(job, "cancelled")
    return job.status


def _reap_once(queue: JobState, nodes: NodeState) -> None:
    """Check for orphaned and stalled jobs and requeue them.

    Scans ALL running jobs (not just the first) to handle multi-GPU
    nodes that may have multiple jobs in flight when they die.

    Two checks per job:
    1. Dead node: heartbeat timed out (existing behavior)
    2. Stalled job: node is alive but no progress for _STALL_TIMEOUT seconds
    """
    expire_stale(queue)
    for job in list(queue.running_jobs):
        if job.status != JobStatus.RUNNING or not job.claimed_by:
            continue
        if is_local_claimer(job.claimed_by):
            instance_id = local_instance_id(job.claimed_by)
            if instance_id is None:
                continue  # legacy "local" jobs are managed by the worker thread
            try:
                alive = is_replica_alive(instance_id)
            except Exception:
                logger.warning(
                    f"Skipping reaper check for local job [{job.id}] on replica '{instance_id}': Redis error",
                    exc_info=True,
                )
                continue
            if not alive:
                outcome = release_job(queue, job)
                if outcome is None:
                    continue
                logger.warning(
                    f"Reaped orphan local job [{job.id}]: replica '{instance_id}' is dead, job is now {outcome.value}"
                )
            continue

        node = nodes.get_node(job.claimed_by)

        # Check 1: Node is dead
        if node is None or not node.is_alive:
            node_id = job.claimed_by  # requeueing clears it
            outcome = release_job(queue, job)
            if outcome is None:
                continue
            logger.warning(f"Reaped orphan job [{job.id}]: node '{node_id}' is dead, job is now {outcome.value}")
            from .node_reputation import record_job_failed

            record_job_failed(node_id)
            if node:
                nodes.set_idle(node_id)
            continue

        # Check 2: Node is alive but job is stalled (no progress for too long)
        if _STALL_TIMEOUT > 0 and job.last_progress_at > 0:
            stall_duration = time.time() - job.last_progress_at
            if stall_duration > _STALL_TIMEOUT:
                node_id = job.claimed_by  # requeueing clears it
                outcome = release_job(queue, job)
                if outcome is None:
                    continue
                logger.warning(
                    f"Reaped stalled job [{job.id}]: no progress for {stall_duration:.0f}s "
                    f"(node '{node_id}' is alive), job is now {outcome.value}"
                )
                from .node_reputation import record_job_failed

                record_job_failed(node_id)
                nodes.set_idle(node_id)


def reaper_loop(queue: JobState, nodes: NodeState, stop_event: threading.Event) -> None:
    """Background thread that periodically checks for orphaned jobs."""
    logger.info(f"Job reaper started (interval: {_REAP_INTERVAL}s)")
    while not stop_event.is_set():
        stop_event.wait(_REAP_INTERVAL)
        if not stop_event.is_set():
            try:
                run_once_per_interval("reaper", _REAP_INTERVAL, lambda: _reap_once(queue, nodes))
            except Exception:
                logger.exception("Reaper error")


def start_reaper(queue: JobState, nodes: NodeState, stop_event: threading.Event) -> threading.Thread:
    """Start the reaper daemon thread."""
    thread = threading.Thread(
        target=reaper_loop,
        args=(queue, nodes, stop_event),
        daemon=True,
        name="job-reaper",
    )
    thread.start()
    return thread
