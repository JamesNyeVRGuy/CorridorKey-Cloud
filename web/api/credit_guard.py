"""GPU credit enforcement — blocks job submission if over ratio (CRKY-37).

Checks the requesting user's org credit balance before allowing job
submission. Projects the estimated cost of the new job into the ratio
calculation — if the job would push the org over the limit, it's rejected.

Settings:
- CK_CREDIT_RATIO: max consumed/contributed ratio (default 2.0).
  Set to 0 to disable enforcement.
  Example: 2.0 means an org can consume 2x what they've contributed.
- CK_CREDIT_GRACE: free GPU-seconds before enforcement kicks in
  (default 3600 = 1 hour). Allows new orgs to submit jobs before
  they've set up nodes.

Hours an org earns with its nodes, or gets from an admin, are its own. Free
hours (the grace period, starter and monthly credits) belong to the owner's
account and are shared by every org that account owns, so more orgs don't
mean more free hours.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from fastapi import HTTPException, Request

from .auth import AUTH_ENABLED, get_current_user
from .gpu_credits import OrgCredits, get_credits_for
from .org_isolation import resolve_org_id
from .orgs import get_org_store

logger = logging.getLogger(__name__)

# Configurable ratio: 0 = disabled, 2.0 = can consume 2x contributed
CREDIT_RATIO = float(os.environ.get("CK_CREDIT_RATIO", "2.0").strip())
# Grace period: free GPU-seconds before enforcement (default 1 hour)
CREDIT_GRACE = float(os.environ.get("CK_CREDIT_GRACE", "3600").strip())

# Default seconds-per-frame estimates when no history is available
_DEFAULT_SPF = {
    "inference": 1.5,
    "gvm_alpha": 2.5,
    "videomama_alpha": 1.5,
    "video_extract": 0.05,
    "video_stitch": 0.02,
}


def estimate_gpu_seconds(job_type: str, frame_count: int) -> float:
    """Estimate GPU-seconds for a job based on historical data.

    Uses median seconds-per-frame from completed jobs of the same type.
    Falls back to default estimates when no history is available.
    """
    from .deps import get_queue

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
            return spf_values[len(spf_values) // 2] * frame_count

    return _DEFAULT_SPF.get(job_type, 1.0) * frame_count


@dataclass
class Budget:
    """What one org may use, given every org its owner has."""

    org: OrgCredits
    others: list[OrgCredits]

    def _free_left(self, extra: float = 0.0) -> float:
        """Free seconds left for the owner after this org uses *extra* more. Negative when overspent."""
        granted = (self.org.free + sum(o.free for o in self.others)) * CREDIT_RATIO
        spent = self.org.beyond_earned(CREDIT_RATIO, extra) + sum(o.beyond_earned(CREDIT_RATIO) for o in self.others)
        return granted - spent

    def _grace_left(self) -> float:
        return CREDIT_GRACE - self.org.consumed_seconds - sum(o.consumed_seconds for o in self.others)

    def allows(self, seconds: float) -> bool:
        if self.org.consumed_seconds + seconds <= self.org.earned * CREDIT_RATIO:
            return True
        return self._free_left(seconds) >= 0 or self._grace_left() >= seconds

    def available(self) -> float | None:
        """Seconds the org can still use, or None when enforcement is off."""
        if CREDIT_RATIO <= 0:
            return None
        own = max(0.0, self.org.earned * CREDIT_RATIO - self.org.consumed_seconds)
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


def check_credit_balance(request: Request, estimated_seconds: float = 0) -> None:
    """Check if the user's org has sufficient GPU credits.

    Projects the estimated cost of the new job into the ratio calculation.
    If submitting this job would push the org over the ratio limit, it's
    rejected before the job even starts.

    Raises HTTP 402 (Payment Required) if the org would exceed their
    earn-to-use ratio. No-op when:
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
    if budget.allows(estimated_seconds):
        return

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
        f"Remaining budget: ~{budget.available() / 60:.0f} GPU-minutes. "
        f"Free hours are shared by all organizations with the same owner. Add more nodes to earn credits.",
    )


def check_credit_balance_by_org(org_id: str, estimated_seconds: float = 0) -> None:
    """Check credits for a specific org (used by pipeline chaining, no Request needed).

    Raises ValueError if over budget. No-op when enforcement is disabled.
    """
    if CREDIT_RATIO <= 0:
        return

    budget = get_budget(org_id)
    if not budget.allows(estimated_seconds):
        raise ValueError(f"Org {org_id} has {budget.available() / 60:.0f} GPU-minutes left")
