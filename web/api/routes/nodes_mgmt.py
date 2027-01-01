"""Node management endpoints for the frontend (CRKY-53).

Org-scoped node visibility with role-based management actions.
Uses JWT auth (via middleware). Separate from the node agent endpoints
in nodes.py, which use per-node tokens.

- Members see nodes belonging to their org (read-only)
- Org admins can manage nodes (pause, schedule, remove, accepted types)
- Platform admins see and manage all nodes
- Everyone manages the node tokens they created themselves
"""

from __future__ import annotations

import hmac
import logging
import os
import re
from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, field_validator

from ..auth import AUTH_ENABLED, UserContext, get_current_user
from ..deps import get_node_state
from ..node_tokens import NodeToken, get_node_token_store
from ..nodes import NodeInfo, NodeSchedule
from ..orgs import Org, get_org_store
from ..replica_liveness import is_local_claimer
from ..result_verification import public_job_type
from ..tier_guard import require_member
from ..ws import manager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/farm", tags=["farm"], dependencies=[Depends(require_member)])


def _get_user(request: Request) -> UserContext | None:
    return get_current_user(request)


def _user_can_see_node(user: UserContext | None, node: NodeInfo) -> bool:
    """Check if a user can see this node based on org membership and visibility."""
    if not AUTH_ENABLED or user is None:
        return True
    if user.is_admin:
        return True
    if not node.org_id:
        return False  # Unscoped nodes only visible to platform admin
    # Shared nodes are visible to all authenticated users
    if node.visibility == "shared":
        return True
    # Private nodes require org membership
    store = get_org_store()
    return store.is_member(node.org_id, user.user_id)


def _user_can_manage_node(user: UserContext | None, node: NodeInfo) -> bool:
    """Check if a user can manage (pause/schedule/remove) this node."""
    if not AUTH_ENABLED or user is None:
        return True
    if user.is_admin:
        return True
    if not node.org_id:
        return user.is_admin  # Unscoped nodes only manageable by platform admin
    store = get_org_store()
    return store.is_org_admin(node.org_id, user.user_id)


def _require_node_access(request: Request, node_id: str, manage: bool = False) -> NodeInfo:
    """Get a node and verify user access. Raises 404/403."""
    node = get_node_state().get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    user = _get_user(request)
    if not _user_can_see_node(user, node):
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    if manage and not _user_can_manage_node(user, node):
        raise HTTPException(status_code=403, detail="Only org admins can manage this node")
    return node


def _save_node_config(node_id: str, node: NodeInfo) -> None:
    """Persist UI-configurable node settings and write back to state backend."""
    from ..node_config_store import save_node_config

    save_node_config(
        node_id,
        {
            "paused": node.paused,
            "visibility": node.visibility,
            "schedule": node.schedule.to_dict(),
            "accepted_types": node.accepted_types,
        },
    )
    # Write mutated node back to state backend (required for Redis — in-memory is a no-op)
    get_node_state().update_node(node_id, node)


def _broadcast_node_update(node: NodeInfo) -> None:
    """Broadcast a node update via WebSocket with redacted data for non-admin members.

    Shared nodes broadcast with org_id=None so all authenticated users get the update.
    """
    broadcast_org = node.org_id if node.visibility != "shared" else None
    manager.send_node_update(node.to_safe_dict(), org_id=broadcast_org)


# --- Listing ---


def _node_phase(raw_phase: str | None) -> str:
    """Map an internal job phase string to the public node phase enum."""
    if raw_phase == "downloading":
        return "downloading"
    if raw_phase == "uploading":
        return "uploading"
    return "processing"


def _running_jobs_index() -> tuple[dict[str, object], dict[str, object]]:
    """Build single-snapshot lookups of running jobs by job id and node id."""
    from ..deps import get_queue

    queue = get_queue()
    by_id: dict[str, object] = {}
    by_node: dict[str, object] = {}
    for job in queue.running_jobs:
        by_id[job.id] = job
        if job.claimed_by and not is_local_claimer(job.claimed_by):
            by_node.setdefault(job.claimed_by, job)
    return by_id, by_node


@router.get("")
def list_managed_nodes(request: Request):
    """List nodes visible to the current user, filtered by org membership.

    Host addresses are shown only to platform admins. Other operational fields
    are redacted for members who can't manage the node (org admins/owners and
    platform admins can).
    """
    user = _get_user(request)
    all_nodes = get_node_state().list_nodes()
    visible = [n for n in all_nodes if _user_can_see_node(user, n)]
    manageable = {n.node_id for n in all_nodes if _user_can_manage_node(user, n)}
    # Build org name lookup (CRKY-72)
    org_store = get_org_store()
    org_names: dict[str, str] = {}
    for n in visible:
        if n.org_id and n.org_id not in org_names:
            org = org_store.get_org(n.org_id)
            org_names[n.org_id] = org.name if org else ""

    viewer_org_ids: set[str] = set()
    if AUTH_ENABLED and user is not None and not user.is_admin:
        viewer_org_ids = {o.org_id for o in org_store.list_user_orgs(user.user_id)}

    def _can_see_job(job: object | None) -> bool:
        if not AUTH_ENABLED or user is None or user.is_admin:
            return True
        if job is None:
            return False
        job_org_id = getattr(job, "org_id", None)
        return bool(job_org_id and job_org_id in viewer_org_ids)

    running_by_id, running_by_node = _running_jobs_index()

    # Load reputations (CRKY-30)
    from ..node_reputation import get_all_reputations

    rep_map = {r.node_id: r for r in get_all_reputations()}

    result = []
    from ..version import VERSION_STRING as server_version

    for n in visible:
        data = n.to_dict()
        can_manage = n.node_id in manageable
        data["can_manage"] = can_manage
        data["org_name"] = org_names.get(n.org_id or "", "")
        rep = rep_map.get(n.node_id)
        data["reputation"] = rep.to_dict() if rep else None

        # Derive public phase string from the single running-jobs snapshot.
        # Never attach clip name, job id, or org metadata for jobs the viewer cannot see.
        slot_phase: str | None = None
        for g_data in data.get("gpus") or []:
            slot_job_id = g_data.get("current_job_id")
            slot_job = running_by_id.get(slot_job_id) if slot_job_id else None
            g_phase = _node_phase(getattr(slot_job, "phase", None)) if slot_job is not None else None
            g_data["phase"] = g_phase
            if slot_phase is None and g_phase is not None:
                slot_phase = g_phase
            if slot_job_id and not _can_see_job(slot_job):
                g_data["current_job_id"] = None

        # Phase: the node's own current job, else the first busy GPU slot, else any
        # running job claimed by this node (phase only, never its identity).
        own_job = running_by_id.get(n.current_job_id) if n.current_job_id else None
        phase_job = own_job if own_job is not None else (None if slot_phase else running_by_node.get(n.node_id))
        if own_job is not None:
            data["phase"] = _node_phase(getattr(own_job, "phase", None))
        elif slot_phase is not None:
            data["phase"] = slot_phase
        elif phase_job is not None:
            data["phase"] = _node_phase(getattr(phase_job, "phase", None))
        else:
            data["phase"] = None
        # Mask the serialized id based on the exact job it names.
        if data.get("current_job_id") and not _can_see_job(own_job):
            data["current_job_id"] = None

        # Version comparison — use build_number for proper ordering
        from ..version import BUILD_NUMBER

        if n.build_number > 0 and BUILD_NUMBER > 0:
            data["version_match"] = n.build_number >= BUILD_NUMBER
        elif n.agent_version:
            data["version_match"] = n.agent_version == server_version
        else:
            data["version_match"] = True
        data["server_version"] = server_version
        if AUTH_ENABLED and user is not None and not user.is_admin:
            # Node addresses are for platform admins only, even for org admins.
            data["host"] = "***"
        if not can_manage:
            # Redact infrastructure/operational details for read-only members.
            # Members see: name, status, GPU names, busy state — enough to
            # understand queue behavior. Not IPs, logs, or config.
            data["host"] = "***"
            data["shared_storage"] = None
            data["capabilities"] = []
            data["cpu_stats"] = {}
            data["accepted_types"] = []
        result.append(data)
    return result


# --- Operational info (require org admin) ---


@router.get("/{node_id}/health")
def get_node_health(node_id: str, request: Request):
    """Get health history for a node. Requires org admin."""
    node = _require_node_access(request, node_id, manage=True)
    return {"history": node.health_history}


@router.get("/{node_id}/logs")
def get_node_logs(node_id: str, request: Request):
    """Get recent log lines from a node. Requires org admin."""
    node = _require_node_access(request, node_id, manage=True)
    return {"logs": node.recent_logs}


@router.get("/{node_id}/metrics")
def get_node_metrics(node_id: str, request: Request):
    """Get performance metrics for a node: reputation breakdown + recent job history.

    Accessible to any user who can see the node. Job history is anonymized
    (no clip names or submitter info for non-managers).
    """
    node = _require_node_access(request, node_id)
    user = _get_user(request)
    can_manage = _user_can_manage_node(user, node)

    # Reputation
    from ..node_reputation import get_reputation

    rep = get_reputation(node_id)

    # Recent jobs claimed by this node (from in-memory queue history)
    from ..deps import get_queue

    queue = get_queue()
    all_jobs = queue.all_jobs_snapshot
    node_jobs = [j for j in all_jobs if j.claimed_by == node_id]
    # Sort newest first, cap at 50
    node_jobs.sort(key=lambda j: j.completed_at or j.started_at, reverse=True)
    node_jobs = node_jobs[:50]

    job_list = []
    for j in node_jobs:
        duration = (j.completed_at - j.started_at) if j.completed_at and j.started_at else 0
        fps = j.total_frames / duration if duration > 0 and j.total_frames > 0 else 0
        entry: dict = {
            "job_id": j.id,
            # A check must look like any other job to the node's owner.
            "job_type": public_job_type(j),
            "status": j.status.value,
            "total_frames": j.total_frames,
            "duration_seconds": round(duration, 1),
            "fps": round(fps, 2),
            "started_at": j.started_at,
            "completed_at": j.completed_at,
        }
        # Only show clip name to managers
        if can_manage:
            entry["clip_name"] = j.clip_name
        job_list.append(entry)

    return {
        "node_id": node_id,
        "reputation": rep.to_dict(),
        "jobs": job_list,
    }


# --- Management actions (require org admin) ---


class NodeScheduleRequest(BaseModel):
    enabled: bool = False
    start: str = "00:00"
    end: str = "23:59"

    @field_validator("start", "end")
    @classmethod
    def validate_time(cls, v: str) -> str:
        if not re.match(r"^[0-2]\d:[0-5]\d$", v):
            raise ValueError("Must be HH:MM format (00:00-23:59)")
        return v


class AcceptedTypesRequest(BaseModel):
    accepted_types: list[str] = []


@router.post("/{node_id}/pause")
def pause_node(node_id: str, request: Request):
    """Pause a node — requires org admin."""
    node = _require_node_access(request, node_id, manage=True)
    node.paused = True
    _save_node_config(node_id, node)
    _broadcast_node_update(node)
    return {"status": "paused"}


@router.post("/{node_id}/resume")
def resume_node(node_id: str, request: Request):
    """Resume a paused node — requires org admin."""
    node = _require_node_access(request, node_id, manage=True)
    node.paused = False
    _save_node_config(node_id, node)
    _broadcast_node_update(node)
    return {"status": "resumed"}


@router.get("/{node_id}/schedule")
def get_node_schedule(node_id: str, request: Request):
    node = _require_node_access(request, node_id)
    return node.schedule.to_dict()


@router.put("/{node_id}/schedule")
def set_node_schedule(node_id: str, req: NodeScheduleRequest, request: Request):
    """Set a node's active hours schedule — requires org admin."""
    node = _require_node_access(request, node_id, manage=True)
    node.schedule = NodeSchedule(enabled=req.enabled, start=req.start, end=req.end)
    _save_node_config(node_id, node)
    _broadcast_node_update(node)
    return node.schedule.to_dict()


@router.put("/{node_id}/accepted-types")
def set_accepted_types(node_id: str, req: AcceptedTypesRequest, request: Request):
    """Set which job types a node will accept — requires org admin."""
    node = _require_node_access(request, node_id, manage=True)
    node.accepted_types = req.accepted_types
    _save_node_config(node_id, node)
    _broadcast_node_update(node)
    return {"accepted_types": node.accepted_types}


class SetVisibilityRequest(BaseModel):
    visibility: Literal["private", "shared"]


@router.put("/{node_id}/visibility")
def set_node_visibility(node_id: str, req: SetVisibilityRequest, request: Request):
    """Set whether a node is private (org-only) or shared (all users).

    Requires org admin. Shared nodes are visible and usable by all
    authenticated users, not just the owning org.
    """
    node = _require_node_access(request, node_id, manage=True)
    node.visibility = req.visibility
    _save_node_config(node_id, node)
    _broadcast_node_update(node)
    return {"visibility": node.visibility}


@router.delete("/{node_id}")
def unregister_node(node_id: str, request: Request):
    """Remove a node — requires org admin."""
    node = _require_node_access(request, node_id, manage=True)
    _remove_node(node)
    return {"status": "unregistered"}


def _remove_node(node: NodeInfo) -> None:
    """The reaper puts the node's running jobs back in the queue."""
    from ..node_config_store import delete_node_config

    delete_node_config(node.node_id)
    get_node_state().unregister(node.node_id, dismiss=True)
    manager.send_node_offline(node.node_id, org_id=node.org_id)


# --- Node Tokens (per-node auth) ---


class GenerateTokenRequest(BaseModel):
    org_id: str
    label: str


@router.post("/tokens")
def generate_node_token(req: GenerateTokenRequest, request: Request):
    """Generate a per-node auth token. Org admins for any org, members for their personal org."""
    user = _get_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    org_store = get_org_store()
    org = org_store.get_org(req.org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Org not found")
    # Allow: platform admin, org admin/owner, or owner of personal org
    is_personal_owner = org.personal and org.owner_id == user.user_id
    if not user.is_admin and not org_store.is_org_admin(req.org_id, user.user_id) and not is_personal_owner:
        raise HTTPException(status_code=403, detail="Only org admins can generate node tokens")
    token_store = get_node_token_store()
    token = token_store.generate(org_id=req.org_id, label=req.label, created_by=user.user_id)
    # Return the full token only on creation — never again
    return token.to_dict()


@router.get("/tokens")
def list_node_tokens(request: Request, org_id: str | None = None):
    """List node tokens. Org admins see their org's tokens. Platform admins see all."""
    user = _get_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    token_store = get_node_token_store()
    if user.is_admin and not org_id:
        live_orgs = {o.org_id for o in get_org_store().list_orgs()}
        tokens = [t for t in token_store.list_all() if t.org_id in live_orgs]
    elif org_id:
        org_store = get_org_store()
        if not org_store.get_org(org_id):
            raise HTTPException(status_code=404, detail="Org not found")
        if not user.is_admin and not org_store.is_org_admin(org_id, user.user_id):
            raise HTTPException(status_code=403, detail="Only org admins can view tokens")
        tokens = token_store.list_for_org(org_id)
    else:
        # List tokens for orgs the user can manage (admin of, or personal owner)
        org_store = get_org_store()
        user_orgs = org_store.list_user_orgs(user.user_id)
        tokens = []
        for o in user_orgs:
            if org_store.is_org_admin(o.org_id, user.user_id) or (o.personal and o.owner_id == user.user_id):
                tokens.extend(token_store.list_for_org(o.org_id))
    return {"tokens": [t.to_safe_dict(include_ips=user.is_admin) for t in tokens]}


def _signed_in_user(request: Request) -> UserContext:
    user = _get_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def _is_my_token(user: UserContext, token: NodeToken) -> bool:
    """I created it, and its live org is still mine or has me as a member."""
    if not token.created_by or token.created_by != user.user_id:
        return False
    store = get_org_store()
    org = store.get_org(token.org_id)
    if org is None:
        return False
    return (org.personal and org.owner_id == user.user_id) or store.is_member(org.org_id, user.user_id)


def _can_revoke_token(user: UserContext, token: NodeToken) -> bool:
    if user.is_admin:
        return True
    store = get_org_store()
    org = store.get_org(token.org_id, include_deleted=True)
    # The owner of a personal or a deleted org may revoke without a membership check.
    if org is not None and org.owner_id == user.user_id and (org.personal or org.deleted_at is not None):
        return True
    return store.is_org_admin(token.org_id, user.user_id) or _is_my_token(user, token)


def _find_token(token_preview: str, allowed: Callable[[NodeToken], bool]) -> NodeToken:
    """The token with this preview, a live one first. Raises 404.

    A token the user may not touch gives the same 404, so previews cannot be probed.
    """
    wanted = token_preview.encode()
    matches = [t for t in get_node_token_store().list_all() if hmac.compare_digest(t.token_preview.encode(), wanted)]
    for token in sorted(matches, key=lambda t: t.revoked):
        if allowed(token):
            return token
    raise _token_not_found()


def _token_not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Token not found")


def _audit_token(action: str, request: Request, user: UserContext, token: NodeToken, **details: str) -> None:
    from ..audit import audit_log

    client = request.client
    audit_log(
        action,
        actor=user.user_id,
        target_type="node_token",
        target_id=token.token_preview,
        details={
            "label": token.label,
            "org_id": token.org_id,
            "created_by": token.created_by,
            "node_id": token.node_id,
            **details,
        },
        ip_address=client.host if client else "",
    )


def _revoke(token: NodeToken, request: Request, user: UserContext) -> None:
    get_node_token_store().revoke(token.token_hash)
    if not token.revoked:
        _audit_token("node_token.revoked", request, user, token)


def remove_nodes_of_user(user_id: str, request: Request, *, org_id: str | None = None) -> None:
    """Revoke a user's node tokens and remove their nodes, in one org or in all. Safe to repeat."""
    # Tokens first, so that a node cannot register again.
    for token in get_node_token_store().list_for_creator(user_id):
        if not token.revoked and org_id in (None, token.org_id):
            _revoke(token, request, _signed_in_user(request))
    for node in list(get_node_state().list_nodes()):
        if node.owner_user_id == user_id and org_id in (None, node.org_id):
            _remove_node(node)


@router.delete("/tokens/{token_preview}")
def revoke_node_token(token_preview: str, request: Request):
    """Revoke a node token by its preview (first 8 chars). For its creator and org admins."""
    user = _signed_in_user(request)
    target = _find_token(token_preview, lambda t: _can_revoke_token(user, t))
    _revoke(target, request, user)
    return {"status": "revoked"}


@router.post("/tokens/{token_preview}/reroll")
def reroll_node_token(token_preview: str, request: Request):
    """Replace a node token. The old one stops working at once; the new one is shown only here.

    Only for the token's creator: the new token still counts as theirs, so nobody
    else may receive it. Admins revoke it and create their own.
    """
    user = _signed_in_user(request)
    target = _find_token(token_preview, lambda t: not t.revoked and _is_my_token(user, t))
    token = get_node_token_store().reroll(target.token_hash)
    if token is None:
        raise _token_not_found()
    _audit_token("node_token.rerolled", request, user, target, new_token_preview=token.token_preview)
    return token.to_dict()


class DismissAlertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: float | None = None  # the alert's "at" as the user received it


@router.post("/tokens/{token_preview}/alert/dismiss")
def dismiss_node_token_alert(token_preview: str, request: Request, req: DismissAlertRequest | None = None):
    """Close the new-address alert on one of my own tokens ("This was me").

    With an at, the alert stays open and gives 409 if an address was added since.
    """
    user = _signed_in_user(request)
    # Only the creator can vouch for an address; an org admin revokes or re-rolls instead.
    target = _find_token(token_preview, lambda t: not t.revoked and _is_my_token(user, t))
    dismissed = get_node_token_store().dismiss_alert(target.token_hash, req.at if req else None)
    if dismissed is None:
        raise _token_not_found()
    if not dismissed:
        raise HTTPException(
            status_code=409,
            detail="This node was used from another new address in the meantime. Reload the page and check it.",
        )
    return {"status": "dismissed"}


# --- My nodes ---


def _my_orgs(user: UserContext) -> dict[str, Org]:
    store = get_org_store()
    orgs = {o.org_id: o for o in store.list_user_orgs(user.user_id)}
    personal = store.get_personal_org(user.user_id)
    if personal:
        orgs[personal.org_id] = personal
    return orgs


def _node_of_token(token: NodeToken) -> NodeInfo | None:
    """The node registered with this token, unless its id has since moved to someone else."""
    node = get_node_state().get_node(token.node_id) if token.node_id else None
    if node is None or node.org_id != token.org_id or node.owner_user_id not in (None, token.created_by):
        return None
    return node


def _my_node_status(token: NodeToken, node: NodeInfo | None) -> str | None:
    if not token.node_id:
        return None
    # After a re-roll the same node runs on the new token, not on this one.
    if token.revoked or node is None or not node.is_alive:
        return "offline"
    return "busy" if node.status == "busy" else "online"


@router.get("/my-nodes")
def list_my_nodes(request: Request):
    """The node tokens I created, newest first, each with the node that uses it."""
    user = _signed_in_user(request)
    orgs = _my_orgs(user)
    result = []
    for token in get_node_token_store().list_for_creator(user.user_id):
        org = orgs.get(token.org_id)
        if org is None:
            continue
        node = _node_of_token(token)
        result.append(
            {
                "token_preview": token.token_preview,
                "label": token.label,
                "org_id": org.org_id,
                "org_name": org.name,
                "personal": org.personal,
                "created_at": token.created_at,
                "last_used_at": token.last_used_at,
                "node_id": token.node_id,
                "node_name": node.name if node else None,
                "node_status": _my_node_status(token, node),
                "last_ip": token.last_ip,
                "revoked": token.revoked,
                "alert": token.alert_dict(),
            }
        )
    return {"nodes": result}


@router.get("/my-nodes/alerts")
def list_my_node_alerts(request: Request):
    """Open new-address alerts on my live node tokens."""
    user = _signed_in_user(request)
    alerts = []
    for token in get_node_token_store().list_for_creator(user.user_id, open_alerts_only=True):
        if not _is_my_token(user, token):
            continue
        node = _node_of_token(token)
        alerts.append(
            {
                "token_preview": token.token_preview,
                "label": token.label,
                "node_name": node.name if node else None,
                **(token.alert_dict() or {}),
            }
        )
    return {"alerts": alerts}


@router.get("/setup")
def get_node_setup_info(request: Request):
    """Return info needed for the node setup guide.

    Returns the server URL and image tag. The actual auth token
    is generated separately via POST /tokens.
    """
    # Use configured public URL if set, otherwise detect from request headers
    public_url = os.environ.get("CK_PUBLIC_URL", "").strip()
    if public_url:
        main_url = public_url.rstrip("/")
    else:
        # TrustedEdgeHeadersMiddleware rewrites scheme/host on verified edge requests.
        main_url = f"{request.url.scheme}://{request.url.netloc}"

    return {
        "main_url": main_url,
        "image": "ghcr.io/jamesnyevrguy/corridorkey-node:cloud",
        "compose_template": "docker-compose.node-hardened.yml",
        "env_vars": {
            "CK_MAIN_URL": {"required": True, "desc": "Main server URL", "default": main_url},
            "CK_AUTH_TOKEN": {"required": True, "desc": "Per-node token (generate above)"},
            "CK_NODE_NAME": {"required": False, "desc": "Display name for this node"},
            "CK_NODE_GPUS": {"required": False, "desc": "'auto', '0', or '0,1'"},
            "CK_SHARED_STORAGE": {"required": False, "desc": "Shared mount path (skip HTTP transfer)"},
        },
    }
