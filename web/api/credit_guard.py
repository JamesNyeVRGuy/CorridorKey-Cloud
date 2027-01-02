"""GPU credit enforcement — blocks job submission if over ratio (CRKY-37).

Jobs are priced at a fixed rate of GPU-seconds per frame (not wall-clock time),
so the same clip costs the same on every node. Credit checks count the new job
plus every queued or running job across all orgs of the same owner.

Settings:
- CK_CREDIT_RATIO: max consumed/contributed ratio (default 2.0).
  Set to 0 to disable enforcement.
  Example: 2.0 means an org can consume 2x what they've contributed.
- CK_CREDIT_GRACE: free GPU-seconds before enforcement kicks in
  (default 3600 = 1 hour). Allows new orgs to submit jobs before
  they've set up nodes.
- CK_CREDIT_SECONDS_PER_FRAME_INFERENCE: credit GPU-seconds per frame for
  keying (default 1.5).
Invalid, negative, or non-finite rate overrides fall back to their defaults.

Hours an org earns with its nodes, or gets from an admin, are its own. Free
hours (the grace period, starter and monthly credits) belong to the owner's
account and are shared by every org that account owns, so more orgs don't
mean more free hours.
"""

from __future__ import annotations

import logging
import math
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

from backend.job_queue import OWN_NODES_ONLY

from .auth import AUTH_ENABLED, get_current_user
from .gpu_credits import OrgCredits, get_credits_for
from .org_isolation import resolve_org_id
from .orgs import get_org_store

logger = logging.getLogger(__name__)

# Configurable ratio: 0 = disabled, 2.0 = can consume 2x contributed
CREDIT_RATIO = float(os.environ.get("CK_CREDIT_RATIO", "2.0").strip())
# Grace period: free GPU-seconds before enforcement (default 1 hour)
CREDIT_GRACE = float(os.environ.get("CK_CREDIT_GRACE", "3600").strip())

# Fixed credit rates (GPU-seconds per frame) by job type. CPU jobs are free.
_DEFAULT_RATES: dict[str, float] = {
    "inference": 1.5,
    "video_extract": 0.0,
    "video_stitch": 0.0,
}

_RATE_ENV_VARS: dict[str, str] = {
    "inference": "CK_CREDIT_SECONDS_PER_FRAME_INFERENCE",
}

# Default wall-clock seconds-per-frame estimates when no history is available.
_DEFAULT_SPF = {
    "inference": 1.5,
    "video_extract": 0.05,
    "video_stitch": 0.02,
}

# Phases where no frames have been keyed yet (current_frame must not be billed).
_PRE_KEYING_PHASES = frozenset({"downloading", "first_pass"})


def _load_rate(job_type: str, default: float) -> float:
    env_var = _RATE_ENV_VARS.get(job_type)
    if not env_var:
        return default
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %s", env_var, raw, default)
        return default
    if not math.isfinite(value) or value < 0:
        logger.warning("Invalid %s=%r (must be finite and >= 0); using default %s", env_var, raw, default)
        return default
    return value


def _load_rates() -> dict[str, float]:
    return {job_type: _load_rate(job_type, default) for job_type, default in _DEFAULT_RATES.items()}


SECONDS_PER_FRAME: dict[str, float] = _load_rates()


def job_price(job_type: str, frames: int) -> float:
    """Fixed credit price in GPU-seconds for a job type and frame count."""
    count = max(0, int(frames or 0))
    return SECONDS_PER_FRAME.get(job_type, 0.0) * count


def estimate_gpu_seconds(job_type: str, frame_count: int) -> float:
    """Return the fixed credit price in GPU-seconds for a job."""
    return job_price(job_type, frame_count)


def estimate_wall_clock_seconds(job_type: str, frame_count: int) -> float:
    """Estimate wall-clock runtime from historical median seconds per frame."""
    from .deps import get_queue

    count = max(0, int(frame_count or 0))
    queue = get_queue()
    history = queue.history_snapshot

    completed = [
        j
        for j in history
        if j.status.value == "completed"
        and j.job_type.value == job_type
        and j.total_frames > 0
        and j.started_at > 0
        and j.completed_at > j.started_at
    ]

    if completed:
        spf_values = []
        for j in completed:
            duration = j.completed_at - j.started_at
            spf = duration / j.total_frames
            if spf < 60:
                spf_values.append(spf)
        if spf_values:
            spf_values.sort()
            return spf_values[len(spf_values) // 2] * count

    return _DEFAULT_SPF.get(job_type, 1.0) * count


def _effective_billable_frames(job, clip_frame_count: int | None = None) -> int:
    raw = getattr(job, "billable_frames", None)
    if raw is not None:
        return max(0, int(raw))
    # Legacy jobs (billable_frames is None) are priced from a server-side frame count
    # only — never from node-reported total_frames or current_frame.
    if clip_frame_count is None or clip_frame_count <= 0:
        return 0
    frames = int(clip_frame_count)
    params = getattr(job, "params", None) or {}
    fr = params.get("frame_range")
    if isinstance(fr, (list, tuple)) and len(fr) == 2:
        try:
            start, end = int(fr[0]), int(fr[1])
            if 0 <= start <= end:
                frames = min(frames, end - start + 1)
        except (TypeError, ValueError):
            pass
    return max(0, frames)


def job_price_for_job(
    job,
    *,
    status: str | None = None,
    clip_frame_count: int | None = None,
    max_frames: int | None = None,
) -> float:
    """Credit price in GPU-seconds for a job given its status."""
    effective_status = status if status is not None else job.status.value
    if effective_status == "failed":
        return 0.0
    job_type = getattr(job, "job_type", None)
    if job_type is None:
        return 0.0
    job_type_val = job_type.value if hasattr(job_type, "value") else str(job_type)
    if SECONDS_PER_FRAME.get(job_type_val, 0.0) <= 0:
        return 0.0
    billable = _effective_billable_frames(job, clip_frame_count=clip_frame_count)
    if max_frames is not None:
        billable = min(billable, max(0, int(max_frames)))
    if effective_status == "cancelled":
        if (getattr(job, "phase", "") or "") in _PRE_KEYING_PHASES:
            return 0.0
        done = max(0, int(getattr(job, "current_frame", 0) or 0))
        return job_price(job_type_val, min(done, billable))
    return job_price(job_type_val, billable)


def is_own_gpu(job, node) -> bool:
    """True if *node* belongs to the job's org, or to another org of the same owner."""
    if not node or not node.org_id or not job.org_id:
        return False
    if node.org_id == job.org_id:
        return True
    store = get_org_store()
    job_org = store.get_org(job.org_id, include_deleted=True)
    node_org = store.get_org(node.org_id, include_deleted=True)
    return bool(job_org and node_org and job_org.owner_id and job_org.owner_id == node_org.owner_id)


def restrict_to_own_nodes(job, org_id: str | None) -> bool:
    """Let an org without credits still run *job* for free on a GPU of its owner.

    Returns False if the owner has no connected node that can run the job.
    """
    from backend.job_queue import _WAITING_ENGINE_PREFIX, JobType
    from backend.vram import vram_meets_requirement

    from .deps import get_node_state
    from .org_prefs import get_orgs_disallowing_shared_nodes

    if not org_id:
        return False
    store = get_org_store()
    org = store.get_org(org_id)
    own_orgs = {org_id}
    # Nodes of the owner's other orgs reach this org's jobs only as shared nodes.
    if org and org.owner_id and org_id not in get_orgs_disallowing_shared_nodes():
        own_orgs |= {o.org_id for o in store.list_owned_orgs(org.owner_id)}
    # A pipeline starts with an extraction on the server; its GPU step is what the node has to run.
    gpu_type = "inference" if job.job_type == JobType.VIDEO_EXTRACT else job.job_type.value
    for node in get_node_state().list_nodes():
        if node.org_id not in own_orgs or (node.org_id != org_id and node.visibility != "shared"):
            continue
        if not node.is_alive or not node.version_ok or not node.accepts_job_type(gpu_type):
            continue
        vram = max([g.vram_total_gb for g in node.gpus] + [node.vram_total_gb])
        if vram <= 0 or vram_meets_requirement(vram, job.min_vram_gb):
            job.params[OWN_NODES_ONLY] = sorted(own_orgs)
            if job.job_type != JobType.VIDEO_EXTRACT:
                job.error_message = (
                    f"{_WAITING_ENGINE_PREFIX}your own GPU, where it's free, because you're out of credits. "
                    "Once you have credits again, cancel this job and start it again to use other GPUs."
                )
            return True
    return False


def make_settlement(
    job_id: str,
    *,
    debit_org: str | None = None,
    debit_seconds: float = 0.0,
    credit_org: str | None = None,
    credit_seconds: float = 0.0,
    created_at: float | None = None,
) -> dict[str, Any]:
    """Build an immutable charge dict with a fresh uuid (never keyed by the 8-char job id)."""
    return {
        "id": uuid.uuid4().hex,
        "job_id": job_id,
        "debit_org": debit_org or None,
        "debit_seconds": float(debit_seconds) if debit_org and debit_seconds > 0 else 0.0,
        "credit_org": credit_org or None,
        "credit_seconds": float(credit_seconds) if credit_org and credit_seconds > 0 else 0.0,
        "created_at": time.time() if created_at is None else float(created_at),
    }


def decide_charge(
    job,
    *,
    status: str | None = None,
    node=None,
    node_id: str | None = None,
    clip_frame_count: int | None = None,
    max_frames: int | None = None,
) -> dict[str, Any] | None:
    """Decide a job's org debit and node credit without changing any balance.

    Running your own jobs on your own GPU is free and earns nothing: credits come from helping others.
    Returns None when nothing should be charged or earned.
    """
    effective_status = status if status is not None else job.status.value
    if effective_status not in ("completed", "cancelled"):
        return None
    amount = job_price_for_job(
        job,
        status=effective_status,
        clip_frame_count=clip_frame_count,
        max_frames=max_frames,
    )
    if amount <= 0:
        return None
    claim = None
    try:
        from .routes.nodes import _get_claim_info

        # As it was at the claim: the node may be gone by now, or registered again by another account.
        claim = _get_claim_info(job)
        own = claim.own_gpu if claim else is_own_gpu(job, node)
    except Exception:
        logger.warning(
            "Could not tell whose node ran job %s (%.1fs); not charging it",
            job.id,
            amount,
            exc_info=True,
        )
        return None
    if own or (getattr(job, "params", None) or {}).get(OWN_NODES_ONLY):
        logger.info("Credit: job %s ran on its owner's own node, nothing charged or earned", job.id)
        return None
    if claim and node and node.org_id != claim.node_org:
        logger.warning("Credit: node %s changed org during job %s, not paying it", node_id, job.id)
        node = None
    debit_org = job.org_id or None
    debit_seconds = amount if debit_org else 0.0
    credit_org = None
    credit_seconds = 0.0
    if node and node.org_id and (not job.org_id or job.org_id == node.org_id or node.visibility == "shared"):
        credit_org = node.org_id
        credit_seconds = amount
    if not debit_org and not credit_org:
        return None
    return make_settlement(
        job.id,
        debit_org=debit_org,
        debit_seconds=debit_seconds,
        credit_org=credit_org,
        credit_seconds=credit_seconds,
    )


def settle_charge(queue, charge: dict[str, Any] | None) -> bool:
    """Settle a pending charge once and remove it from *queue* after commit.

    Never raises: a failure leaves the charge waiting in *queue* for the
    background recovery loop.
    """
    if not charge:
        return True
    from .gpu_credits import settle

    debit_org = charge.get("debit_org")
    debit_seconds = float(charge.get("debit_seconds") or 0.0)
    credit_org = charge.get("credit_org")
    credit_seconds = float(charge.get("credit_seconds") or 0.0)
    try:
        won = settle(charge)
    except Exception:
        logger.exception(
            "Failed to settle credit charge %s for job %s (debit=%s %.1fs, credit=%s %.1fs); leaving pending",
            charge.get("id"),
            charge.get("job_id"),
            debit_org,
            debit_seconds,
            credit_org,
            credit_seconds,
        )
        return False
    if won:
        if debit_org and debit_seconds > 0:
            logger.info("Credit: %.1fs consumed by org %s (job %s)", debit_seconds, debit_org, charge.get("job_id"))
        if credit_org and credit_seconds > 0:
            logger.info("Credit: +%.1fs -> org %s (job %s)", credit_seconds, credit_org, charge.get("job_id"))
    if queue is not None:
        try:
            queue.remove_settlement(charge["id"])
        except Exception:
            logger.exception(
                "Settled credit charge %s for job %s but failed to remove it from queue",
                charge.get("id"),
                charge.get("job_id"),
            )
            return False
    return True


def charge_job(
    job,
    *,
    status: str | None = None,
    node=None,
    node_id: str | None = None,
    clip_frame_count: int | None = None,
    max_frames: int | None = None,
) -> float:
    """Charge a job's org at the fixed per-frame rate and credit the node's org the same amount.

    Completion paths call ``decide_charge`` before finishing the job and
    ``settle_charge`` after, so a database failure or crash cannot lose a charge.
    """
    charge = decide_charge(
        job,
        status=status,
        node=node,
        node_id=node_id,
        clip_frame_count=clip_frame_count,
        max_frames=max_frames,
    )
    if not charge:
        return 0.0
    settle_charge(None, charge)
    return float(charge["debit_seconds"] or charge["credit_seconds"] or 0.0)


@dataclass
class Budget:
    """What one org may use, given every org its owner has.

    Only earned (node-contributed) seconds are multiplied by CREDIT_RATIO.
    Admin grants (own org) and free hours (monthly/starter, shared) count 1:1.
    """

    org: OrgCredits
    others: list[OrgCredits]

    def _free_left(self, extra: float = 0.0) -> float:
        """Free seconds left for the owner after this org uses *extra* more. Negative when overspent."""
        granted = self.org.free + sum(o.free for o in self.others)
        spent = self.org.beyond_earned(CREDIT_RATIO, extra) + sum(o.beyond_earned(CREDIT_RATIO) for o in self.others)
        return granted - spent

    def _grace_left(self) -> float:
        return CREDIT_GRACE - self.org.consumed_seconds - sum(o.consumed_seconds for o in self.others)

    def allows(self, seconds: float) -> bool:
        if self.org.consumed_seconds + seconds <= self.org.own_allowance(CREDIT_RATIO):
            return True
        return self._free_left(seconds) >= 0 or self._grace_left() >= seconds

    def available(self) -> float | None:
        """Seconds the org can still use, or None when enforcement is off."""
        if CREDIT_RATIO <= 0:
            return None
        own = max(0.0, self.org.own_allowance(CREDIT_RATIO) - self.org.consumed_seconds)
        return max(own + max(0.0, self._free_left()), self._grace_left())


def get_budget(org_id: str) -> Budget:
    store = get_org_store()
    org = store.get_org(org_id, include_deleted=True)
    others = (
        [o.org_id for o in store.list_owned_orgs(org.owner_id, include_deleted=True) if o.org_id != org_id]
        if org
        else []
    )
    credits = get_credits_for([org_id, *others])
    return Budget(org=credits[0], others=credits[1:])


def available_seconds(budget: Budget) -> float | None:
    """Round a budget's available seconds to 0.1, keeping None when enforcement is off."""
    available = budget.available()
    return None if available is None else round(available, 1)


def org_credits_with_available(org_id: str) -> dict:
    """Org credit balance dict plus available_seconds (None when enforcement is off)."""
    budget = get_budget(org_id)
    return {
        **budget.org.to_dict(),
        "available_seconds": available_seconds(budget),
    }


def owner_credit_lock(org_id: str | None, timeout: float = 60.0):
    """Per-owner lock protecting credit check + job submit across all orgs of an owner."""
    from contextlib import nullcontext

    from .distributed import SharedLock

    if not org_id:
        return nullcontext()
    org = get_org_store().get_org(org_id)
    key = org.owner_id if org and org.owner_id else org_id
    return SharedLock(f"credits:{key}", timeout=timeout)


def _pending_seconds_by_org(
    org_ids: set[str],
    exclude_job_ids: set[str] | None = None,
) -> dict[str, float]:
    """Total price of queued and running jobs per org, reading the queue once."""
    if not org_ids:
        return {}
    from .deps import get_queue

    try:
        queue = get_queue()
        jobs = list(queue.queue_snapshot) + list(queue.running_jobs)
    except Exception:
        logger.warning("Could not read queued jobs for credit check", exc_info=True)
        return {}

    totals: dict[str, float] = {}
    seen_ids: set[str] = set()
    for job in jobs:
        if job.id in seen_ids:
            continue
        seen_ids.add(job.id)
        if not job.org_id or job.org_id not in org_ids:
            continue
        if (getattr(job, "params", None) or {}).get(OWN_NODES_ONLY):
            continue  # free
        if exclude_job_ids and job.id in exclude_job_ids:
            continue
        job_type_val = job.job_type.value if hasattr(job.job_type, "value") else str(job.job_type)
        params = getattr(job, "params", None) or {}
        if job_type_val == "video_extract" and params.get("pipeline"):
            price = job_price("inference", int(params.get("_estimated_billable_frames") or 0))
        else:
            price = job_price_for_job(job, status="queued")
        if price > 0:
            totals[job.org_id] = totals.get(job.org_id, 0.0) + price
    return totals


def _with_pending(budget: Budget, pending: dict[str, float]) -> Budget:
    """Return a budget with each org's queued and running work counted as consumed."""

    def _add(credits: OrgCredits) -> OrgCredits:
        extra = pending.get(credits.org_id, 0.0)
        if extra <= 0:
            return credits
        return OrgCredits(
            org_id=credits.org_id,
            contributed_seconds=credits.contributed_seconds,
            consumed_seconds=credits.consumed_seconds + extra,
            free_seconds=credits.free_seconds,
            granted_seconds=credits.granted_seconds,
        )

    return Budget(org=_add(budget.org), others=[_add(o) for o in budget.others])


def _project_budget(budget: Budget, exclude_job_ids: set[str] | None = None) -> tuple[Budget, float]:
    org_ids = {budget.org.org_id, *(o.org_id for o in budget.others)}
    pending = _pending_seconds_by_org(org_ids, exclude_job_ids=exclude_job_ids)
    return _with_pending(budget, pending), sum(pending.values())


def check_credit_balance(
    request: Request,
    estimated_seconds: float = 0,
    *,
    exclude_job_ids: set[str] | None = None,
) -> None:
    """Check if the user's org has sufficient GPU credits.

    Counts the new job plus queued and running jobs across all orgs of the same
    owner. Raises HTTP 402 if the projected total would exceed the limit.
    No-op when:
    - Auth is disabled
    - Credit enforcement is disabled (CK_CREDIT_RATIO=0)
    - User is platform_admin
    - Org hasn't exhausted the grace period
    """
    if not AUTH_ENABLED or CREDIT_RATIO <= 0:
        return

    user = get_current_user(request)
    if not user:
        return
    if user.is_admin:
        return

    # The org the job will be charged to
    org_id = resolve_org_id(request)
    if not org_id:
        return

    budget = get_budget(org_id)
    projected, total_pending = _project_budget(budget, exclude_job_ids=exclude_job_ids)
    if projected.allows(estimated_seconds):
        return

    remaining = max(0.0, projected.available() or 0.0)
    if total_pending > 0 and budget.allows(estimated_seconds):
        raise HTTPException(
            status_code=402,
            detail=(
                f"This job would exceed your GPU credit limit once queued and running jobs "
                f"({total_pending / 60:.0f} GPU-minutes) are counted. "
                f"Remaining budget: ~{remaining / 60:.0f} GPU-minutes."
            ),
        )

    credits = budget.org
    if credits.contributed_seconds <= 0 and not any(o.free for o in budget.others):
        raise HTTPException(
            status_code=402,
            detail=f"Your organization has used {credits.consumed_seconds / 3600:.1f} GPU-hours "
            f"but hasn't contributed any compute. Add a node to earn credits.",
        )
    raise HTTPException(
        status_code=402,
        detail=f"This job would exceed your GPU credit limit. "
        f"Remaining budget: ~{remaining / 60:.0f} GPU-minutes. "
        f"Free hours are shared by all organizations with the same owner. Add more nodes to earn credits.",
    )


def check_credit_balance_by_org(
    org_id: str,
    estimated_seconds: float = 0,
    *,
    exclude_job_ids: set[str] | None = None,
) -> None:
    """Check credits for a specific org (used by pipeline chaining, no Request needed).

    Counts queued and running jobs across all orgs of the same owner.
    Raises ValueError if over budget. No-op when enforcement is disabled.
    """
    if CREDIT_RATIO <= 0:
        return

    budget = get_budget(org_id)
    projected, total_pending = _project_budget(budget, exclude_job_ids=exclude_job_ids)
    if not projected.allows(estimated_seconds):
        available = max(0.0, projected.available() or 0.0)
        if total_pending > 0 and budget.allows(estimated_seconds):
            raise ValueError(
                f"Org {org_id} has {available / 60:.0f} GPU-minutes left "
                f"after {total_pending / 60:.0f} GPU-minutes of queued and running jobs"
            )
        raise ValueError(f"Org {org_id} has {available / 60:.0f} GPU-minutes left")
