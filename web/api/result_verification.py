"""Result verification — duplicate processing for untrusted nodes (CRKY-26).

A random share of the inference jobs finished by untrusted nodes is rendered
again on a node with a different owner and organization. A few randomly chosen
frames are then compared to detect tampering or faulty hardware.

- Nodes can't tell a check from a normal job: it is dispatched as "inference"
  with a fresh id, and only the server knows which frames are compared.
- The original frames are copied before the check starts, and the second render
  goes to ``<clip>/.verify/<job id>``. A clip's own outputs are never changed.
- A mismatch says that two nodes disagree, not which one is wrong. It is logged
  and listed under ``/api/admin/verifications``; nobody is penalized for it.

Trusted nodes (the org's own and platform admins') are not checked.

Configuration:
- CK_VERIFY_PERCENT: percentage of eligible jobs to verify (default 5, 0 = off).
  A check renders the whole job again, because v2 output depends on the frames
  around it.
- CK_VERIFY_FRAMES: frames compared per output pass (default 8)
- CK_VERIFY_PSNR_THRESHOLD: minimum PSNR for frames to be considered
  matching (default 30 dB). The v2 engine sizes its frame window to the GPU's
  free memory, so honest nodes with different cards differ, mostly around fine
  edges: 34 dB was measured on a synthetic hair clip. 30 dB catches wrong,
  blank, swapped or degraded frames, but not a small or subtle local edit.
- CK_VERIFY_MAX_WAIT_HOURS: give up if no other node takes the check (default 24)
"""

from __future__ import annotations

import copy
import logging
import os
import random
import shutil
import time

from backend.clip_state import ClipAsset
from backend.frame_numbers import resolve_frame_numbers
from backend.job_queue import VERIFY_NOT_BY, GPUJob, JobType

logger = logging.getLogger(__name__)

VERIFY_PERCENT = int(os.environ.get("CK_VERIFY_PERCENT", "5").strip())
VERIFY_FRAMES = int(os.environ.get("CK_VERIFY_FRAMES", "8").strip())
VERIFY_PSNR_THRESHOLD = float(os.environ.get("CK_VERIFY_PSNR_THRESHOLD", "30").strip())
VERIFY_MAX_WAIT_HOURS = float(os.environ.get("CK_VERIFY_MAX_WAIT_HOURS", "24").strip())

# Server-side state of a check, kept in its job params and never sent to a node.
_PRIVATE = "_verify_"
_ORIGINAL = "_verify_original"  # {"job_id", "node_id", "started_at"}
_DIR = "_verify_dir"
_SAMPLES = "_verify_samples"  # {"Output/FG": ["00012.exr", ...], ...}
_CREATED = "_verify_created_at"

_OUTPUT_DIRS = ("Output/FG", "Output/Matte", "Output/Comp", "Output/Processed")
_INPUT_DIRS = ("Frames", "Input", "Source", "AlphaHint")

_random = random.SystemRandom()  # a node must not be able to predict what gets checked


def is_verification(job: GPUJob) -> bool:
    return job.job_type == JobType.VERIFY_INFERENCE


def public_job_type(job: GPUJob) -> str:
    """Job type as shown to nodes and their owners."""
    return JobType.INFERENCE.value if is_verification(job) else job.job_type.value


def public_params(job: GPUJob) -> dict:
    # Redis hands empty params back as [] (Lua has one empty table).
    return {k: v for k, v in (job.params or {}).items() if not k.startswith(_PRIVATE)}


def claimer_tags(node_id: str, owner_id: str | None, org_id: str | None) -> list[str]:
    """Identities of a node. Two nodes sharing any of them can't check each other."""
    tags = [f"node:{node_id}"]
    if owner_id:
        tags.append(f"owner:{owner_id}")
    if org_id:
        tags.append(f"org:{org_id}")
    return tags


def result_dir(job: GPUJob) -> str:
    return os.path.join(job.params[_DIR], "result")


def eligible(job: GPUJob) -> bool:
    return job.job_type == JobType.INFERENCE and should_verify_job()


def should_verify_job() -> bool:
    """Randomly decide if a job should be verified (duplicate processed).

    Returns True VERIFY_PERCENT% of the time.
    """
    return _random.random() * 100 < VERIFY_PERCENT


def _inputs_changed_since(clip_root: str, since: float) -> bool:
    """True if any input was added, removed or rewritten after *since*."""
    for sub in _INPUT_DIRS:
        path = os.path.join(clip_root, sub)
        if not os.path.isdir(path):
            continue
        if os.stat(path).st_mtime > since:
            return True
        with os.scandir(path) as entries:
            if any(e.stat().st_mtime > since for e in entries):
                return True
    return False


def _expected_frame_numbers(clip_root: str, frame_range) -> set[int] | None:
    """Output frame numbers for *frame_range* from the clip's input frame list.

    Returns None when the clip has no extracted input frame sequence (e.g. a video),
    so callers compare numeric output names directly against *frame_range*.
    """
    start, end = int(frame_range[0]), int(frame_range[1])
    if start < 0 or end < start:
        return set()
    for sub in ("Frames", "Input"):
        path = os.path.join(clip_root, sub)
        if os.path.isdir(path) and os.listdir(path):
            files = ClipAsset(path, "sequence").get_frame_files()
            return set(resolve_frame_numbers(files)[start : end + 1]) if files else None
    return None


def _pick_samples(job: GPUJob, clip_root: str) -> dict[str, list[str]]:
    """Choose random output frames that *job* wrote, per output pass."""
    frame_range = (job.params or {}).get("frame_range")
    expected = _expected_frame_numbers(clip_root, frame_range) if frame_range else None
    samples: dict[str, list[str]] = {}
    for sub in _OUTPUT_DIRS:
        path = os.path.join(clip_root, sub)
        if not os.path.isdir(path):
            continue
        names = []
        with os.scandir(path) as entries:
            for entry in entries:
                stem = os.path.splitext(entry.name)[0]
                if not stem.isdecimal() or not entry.is_file(follow_symlinks=False):
                    continue
                if frame_range:
                    num = int(stem)
                    in_range = (
                        num in expected if expected is not None else int(frame_range[0]) <= num <= int(frame_range[1])
                    )
                    if not in_range:
                        continue  # another shard's frame
                if entry.stat().st_mtime >= job.started_at:
                    names.append(entry.name)
        if names:
            samples[sub] = sorted(_random.sample(names, min(VERIFY_FRAMES, len(names))))
    return samples


def start(job: GPUJob, node_id: str, node_tags: list[str], clip_root: str, queue) -> GPUJob | None:
    """Queue a second render of a finished *job*. Returns the check, or None if there is nothing to compare."""
    if _inputs_changed_since(clip_root, job.started_at):
        return None
    samples = _pick_samples(job, clip_root)
    if not samples:
        return None
    check = GPUJob(job_type=JobType.VERIFY_INFERENCE, clip_name=job.clip_name, org_id=job.org_id, priority=-1)
    check.min_vram_gb = job.min_vram_gb  # it runs the same work, so it needs the same GPU
    check.billable_frames = job.billable_frames  # what the second node earns; the job's org isn't charged
    work_dir = os.path.join(clip_root, ".verify", check.id)
    check.params = {
        **copy.deepcopy(job.params or {}),
        VERIFY_NOT_BY: node_tags,
        _ORIGINAL: {"job_id": job.id, "node_id": node_id, "started_at": job.started_at},
        _DIR: work_dir,
        _SAMPLES: samples,
        _CREATED: time.time(),
    }
    # Dedup is per clip and type; shards of one clip may each be checked.
    check.shard_group = f"verify-{check.id}"
    try:
        for sub, names in samples.items():
            dest = os.path.join(work_dir, "original", sub)
            os.makedirs(dest)
            for name in names:
                shutil.copyfile(os.path.join(clip_root, sub, name), os.path.join(dest, name))
        create_verification_job(job.id, job.org_id, {"original_node": node_id})
        if queue.submit(check):
            logger.info("Job %s from node %s will be verified by job %s", job.id, node_id, check.id)
            return check
        abandon(check, "could not be queued")
    except Exception:
        logger.exception("Could not start verification of job %s", job.id)
        abandon(check, "could not be started")
    return None


def discard_unsampled(job: GPUJob) -> None:
    """Drop uploaded frames that won't be compared, so a check needs little disk space."""
    for sub in _OUTPUT_DIRS:
        path = os.path.join(result_dir(job), sub)
        if os.path.isdir(path):
            keep = set(job.params[_SAMPLES].get(sub, []))
            for name in os.listdir(path):
                if name not in keep:
                    os.remove(os.path.join(path, name))


def finish(job: GPUJob, node_id: str, completed: bool) -> None:
    """Compare a finished check with the original frames, record the verdict and clean up."""
    original = job.params[_ORIGINAL]
    work_dir = job.params[_DIR]
    clip_root = os.path.dirname(os.path.dirname(work_dir))
    details = {"original_node": original["node_id"], "verifying_node": node_id}
    passed: bool | None = None
    try:
        if not completed:
            details["reason"] = "the second render did not complete"
        elif _inputs_changed_since(clip_root, original["started_at"]):
            details["reason"] = "the clip's inputs changed in the meantime"
        else:
            passed, compared = _compare(work_dir, job.params[_SAMPLES])
            details.update(compared)
    except Exception as e:
        logger.exception("Verification of job %s could not be compared", original["job_id"])
        passed, details["reason"] = None, f"comparison error: {e.__class__.__name__}"
    finally:
        _remove_work_dir(work_dir)
    record_verification_result(original["job_id"], job.id, passed, details)


def _compare(work_dir: str, samples: dict[str, list[str]]) -> tuple[bool | None, dict]:
    worst, compared, mismatched, missing = float("inf"), 0, [], []
    for sub, names in samples.items():
        for name in names:
            second = os.path.join(work_dir, "result", sub, name)
            if not os.path.isfile(second):
                missing.append(f"{sub}/{name}")
                continue
            ok, psnr = compare_frames(os.path.join(work_dir, "original", sub, name), second)
            compared += 1
            worst = min(worst, psnr)
            if not ok:
                mismatched.append(f"{sub}/{name}")
    # JSON has no infinity: identical frames are reported as null.
    details = {"compared": compared, "worst_psnr": None if worst == float("inf") else round(worst, 1)}
    if mismatched:
        return False, {**details, "mismatched": mismatched}
    if missing:
        return None, {**details, "reason": "the second render is missing frames", "missing": missing}
    return True, details


def _remove_work_dir(work_dir: str) -> None:
    shutil.rmtree(work_dir, ignore_errors=True)
    try:
        os.rmdir(os.path.dirname(work_dir))  # .verify, unless another check uses it
    except OSError:
        pass


def abandon(job: GPUJob, reason: str) -> None:
    """Close a check that will never be rendered."""
    original = job.params[_ORIGINAL]
    _remove_work_dir(job.params[_DIR])
    record_verification_result(
        original["job_id"], job.id, None, {"original_node": original["node_id"], "reason": reason}
    )


def expire_stale(queue) -> None:
    """Drop checks no eligible node has picked up in time."""
    cutoff = time.time() - VERIFY_MAX_WAIT_HOURS * 3600
    for job in list(queue.queue_snapshot):
        if is_verification(job) and job.params[_CREATED] < cutoff:
            queue.cancel_job(job)
            abandon(job, "no other node was available")


def list_verifications(status: str | None = None, limit: int = 100) -> list[dict]:
    """Recorded checks, newest first."""
    from .database import get_pg_conn, get_storage

    keys = ("original_job_id", "verification_job_id", "status", "org_id", "details")
    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute(
                """SELECT original_job_id, verification_job_id, status, org_id, details, created_at, completed_at
                   FROM ck.verification_jobs WHERE (%s::text IS NULL OR status = %s)
                   ORDER BY created_at DESC LIMIT %s""",
                (status, status, limit),
            )
            rows = cur.fetchall()
            cur.close()
            return [
                {
                    **dict(zip(keys, row[:5], strict=True)),
                    "created_at": row[5].isoformat(),
                    "completed_at": row[6].isoformat() if row[6] else None,
                }
                for row in rows
            ]

    records = reversed(get_storage().get_setting("verification_jobs", {}).values())
    return [r for r in records if status is None or r["status"] == status][:limit]


def create_verification_job(
    original_job_id: str, org_id: str | None = None, details: dict | None = None
) -> dict | None:
    """Create a verification record for a job.

    Idempotent: a second call for the same original_job_id is a no-op
    and returns the existing record. Uses INSERT ... ON CONFLICT DO
    NOTHING at the DB level so two parallel calls cannot both insert.
    """
    import json

    from .database import get_pg_conn

    record = {
        "original_job_id": original_job_id,
        "verification_job_id": None,
        "status": "pending",
        "org_id": org_id,
        "details": details or {},
    }

    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO ck.verification_jobs (original_job_id, org_id, status, details)
                   VALUES (%s, %s, 'pending', %s::jsonb)
                   ON CONFLICT (original_job_id) DO NOTHING
                   RETURNING original_job_id, verification_job_id, status, org_id, details""",
                (original_job_id, org_id, json.dumps(details or {})),
            )
            row = cur.fetchone()
            if row is None:
                # Row already existed — return the existing state.
                cur.execute(
                    """SELECT original_job_id, verification_job_id, status, org_id, details
                       FROM ck.verification_jobs WHERE original_job_id = %s""",
                    (original_job_id,),
                )
                row = cur.fetchone()
            cur.close()
            if row:
                return {
                    "original_job_id": row[0],
                    "verification_job_id": row[1],
                    "status": row[2],
                    "org_id": row[3],
                    "details": row[4] or {},
                }
            return record

    from .database import get_storage

    storage = get_storage()
    verifications = storage.get_setting("verification_jobs", {})
    verifications.setdefault(original_job_id, record)
    storage.set_setting("verification_jobs", verifications)
    return verifications[original_job_id]


def record_verification_result(
    original_job_id: str,
    verification_job_id: str,
    passed: bool | None,
    details: dict | None = None,
) -> None:
    """Record the result of a verification comparison (``passed=None``: inconclusive).

    First-write-wins: the update is gated on ``status = 'pending'`` so a
    concurrent second write (retry, duplicate callback) cannot overwrite
    an already-recorded verdict. In particular this prevents a late
    ``passed`` from silently clobbering a just-recorded ``failed``,
    which would let tampered frames into the final render.
    """
    import json

    from .database import get_pg_conn

    status = "inconclusive" if passed is None else "passed" if passed else "failed"
    details_json = json.dumps(details or {})

    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute(
                """UPDATE ck.verification_jobs
                   SET verification_job_id = %s,
                       status = %s,
                       details = %s::jsonb,
                       completed_at = NOW()
                   WHERE original_job_id = %s AND status = 'pending'""",
                (verification_job_id, status, details_json, original_job_id),
            )
            cur.close()
            if passed is False:
                logger.warning(
                    "Verification FAILED for job %s (verified by %s): %s",
                    original_job_id,
                    verification_job_id,
                    details,
                )
            return

    from .database import get_storage

    storage = get_storage()
    verifications = storage.get_setting("verification_jobs", {})
    existing = verifications.get(original_job_id)
    if existing and existing.get("status") == "pending":
        existing["verification_job_id"] = verification_job_id
        existing["status"] = status
        existing["details"] = details or {}
        storage.set_setting("verification_jobs", verifications)

    if passed is False:
        logger.warning(
            "Verification FAILED for job %s (verified by %s): %s",
            original_job_id,
            verification_job_id,
            details,
        )


def compare_frames(frame_a_path: str, frame_b_path: str) -> tuple[bool, float]:
    """Compare two frames using PSNR.

    Returns (passed, psnr_value). Passed if PSNR >= threshold.
    """
    try:
        from . import media_sandbox

        psnr = media_sandbox.frame_psnr(frame_a_path, frame_b_path)
        if psnr is None:
            return False, 0.0
        if psnr == float("inf"):
            return True, psnr

        return psnr >= VERIFY_PSNR_THRESHOLD, float(psnr)
    except Exception as e:
        logger.warning(f"Frame comparison failed: {e}")
        return False, 0.0
