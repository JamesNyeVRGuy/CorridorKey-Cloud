"""Node management endpoints — registration, heartbeat, job dispatch, file transfer."""

from __future__ import annotations

import hmac
import io
import json
import logging
import os
import tarfile
import threading
from typing import NamedTuple

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from backend.frame_numbers import resolve_frame_numbers, unique_trailing_numbers
from backend.frame_ranges import inclusive_frame_slice
from backend.job_queue import GPUJob, JobStatus, JobType, normalize_job_types
from backend.natural_sort import natsorted
from backend.project import stamp_retention

from .. import result_verification as verification
from ..deps import get_node_state, get_queue, get_service
from ..node_file_names import node_file_aliases
from ..nodes import GPUSlot, NodeInfo, NodeSchedule
from ..org_isolation import resolve_node_clips_dir
from ..path_security import safe_join
from ..rate_limit import _client_ip
from ..routes import clips as _clips_mod
from ..ws import manager

logger = logging.getLogger(__name__)


# Legacy shared secret. Only honoured when CK_AUTH_ENABLED is off (dev and single-user).
_AUTH_TOKEN = os.environ.get("CK_AUTH_TOKEN", "").strip()

# Max upload size for node file transfers (default 10GB)
_MAX_UPLOAD_BYTES = int(os.environ.get("CK_MAX_NODE_UPLOAD_BYTES", str(10 * 1024**3)))

# Agents advertising this get no clip names and use the job-keyed file routes.
_OPAQUE_CAPABILITY = "opaque_job_files_v1"

_PASS_DIRS = {
    "input": ["Frames", "Input"],
    "alpha": ["AlphaHint"],
    "mask": ["VideoMamaMaskHint"],
    "source": ["Source"],
}
_OUTPUT_DIRS = {
    "fg": "Output/FG",
    "matte": "Output/Matte",
    "comp": "Output/Comp",
    "processed": "Output/Processed",
    "alpha": "AlphaHint",
}
_OUTPUT_FRAME_EXTS = frozenset({".png", ".exr", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"})
_UPLOAD_TRACK_TTL = 7 * 86400
_SHARED_FALLBACK_SKEW_SECONDS = 300.0
_uploaded_frames_local: dict[tuple[str, str], dict[str, set[str]]] = {}
_shared_snapshots_local: dict[tuple[str, str], dict[str, dict[str, list[int]]]] = {}
_claim_info_local: dict[tuple[str, str], dict] = {}
_uploaded_frames_lock = threading.Lock()


def _claim_token(job: GPUJob) -> str:
    return f"{job.claimed_by or ''}:{job.started_at}"


def _is_frame_filename(name: str) -> bool:
    return os.path.splitext(os.path.basename(name))[1].lower() in _OUTPUT_FRAME_EXTS


def _enabled_output_passes(job: GPUJob) -> list[str]:
    # In v2 GPU inference writes the standard output_config passes, never AlphaHint.
    out_cfg = (job.params or {}).get("output_config") or {}
    passes = [
        name
        for name, enabled in (
            ("fg", out_cfg.get("fg_enabled", False)),
            ("matte", out_cfg.get("matte_enabled", False)),
            ("comp", out_cfg.get("comp_enabled", True)),
            ("processed", out_cfg.get("processed_enabled", True)),
        )
        if enabled
    ]
    return passes or ["comp", "processed"]


def _upload_key(job_id: str, token: str, pass_name: str) -> str:
    return f"ck:job:{job_id}:out:{token}:{pass_name}"


def _snapshot_key(job_id: str, token: str) -> str:
    return f"ck:job:{job_id}:snap:{token}"


def _transfer_key(job_id: str, token: str) -> str:
    return f"ck:job:{job_id}:xfer:{token}"


class ClaimInfo(NamedTuple):
    mode: str  # "shared" or "http"
    frames: set[int] | None
    node_org: str | None
    own_gpu: bool


def _record_claim_info(job: GPUJob, use_shared: bool, expected_indices: set[int] | None, node: NodeInfo) -> None:
    """Remember what was decided when the job was claimed: transfer, frames that count, and whose GPU it is.

    The clip can change while the job runs (an extraction may turn a video into
    a growing frame folder), and the node can be removed or registered again by
    another account, so the result must not be judged by their later state.
    """
    from ..credit_guard import is_own_gpu

    try:
        own_gpu = is_own_gpu(job, node)
    except Exception:
        logger.exception("Could not compare the owners of job %s and its node", job.id)
        own_gpu = False
    runs: list[list[int]] | None = None
    if expected_indices is not None:
        runs = []
        for index in sorted(expected_indices):
            if runs and index == runs[-1][1] + 1:
                runs[-1][1] = index
            else:
                runs.append([index, index])
    info = {
        "mode": "shared" if use_shared else "http",
        "frames": runs,
        "node_org": node.org_id,
        "own_gpu": own_gpu,
    }
    token = _claim_token(job)
    from .. import distributed

    client = distributed.shared_client()
    if client is not None:
        client.set(_transfer_key(job.id, token), json.dumps(info), ex=_UPLOAD_TRACK_TTL)
        return
    with _uploaded_frames_lock:
        _claim_info_local[(job.id, token)] = info


def _get_claim_info(job: GPUJob) -> ClaimInfo | None:
    """Return what was stored when the job was claimed, or None (local jobs, and claims from before an upgrade)."""
    token = _claim_token(job)
    from .. import distributed

    client = distributed.shared_client()
    if client is not None:
        raw = client.get(_transfer_key(job.id, token))
        info = json.loads(raw) if raw else None
    else:
        with _uploaded_frames_lock:
            info = _claim_info_local.get((job.id, token))
    if info is None:
        return None
    runs = info["frames"]
    frames = None if runs is None else {i for first, last in runs for i in range(first, last + 1)}
    return ClaimInfo(info["mode"], frames, info["node_org"], info["own_gpu"])


def _take_output_snapshot(clip, passes: list[str]) -> dict[str, dict[str, list[int]]]:
    """Capture {pass_name: {filename: [mtime_ns, size]}} for existing output files."""
    snapshot: dict[str, dict[str, list[int]]] = {}
    if not clip:
        return snapshot
    for p in passes:
        subdir = _OUTPUT_DIRS.get(p)
        if not subdir:
            continue
        target = os.path.join(clip.root_path, subdir)
        if not os.path.isdir(target):
            snapshot[p] = {}
            continue
        entries: dict[str, list[int]] = {}
        for entry in os.listdir(target):
            if not _is_frame_filename(entry):
                continue
            fpath = os.path.join(target, entry)
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            if os.path.isfile(fpath) and st.st_size > 0:
                entries[entry] = [st.st_mtime_ns, st.st_size]
        snapshot[p] = entries
    return snapshot


def _record_output_snapshot(job: GPUJob, clip, passes: list[str]) -> None:
    snapshot = _take_output_snapshot(clip, passes)
    token = _claim_token(job)
    from .. import distributed

    client = distributed.shared_client()
    if client is not None:
        client.set(_snapshot_key(job.id, token), json.dumps(snapshot), ex=_UPLOAD_TRACK_TTL)
        return
    with _uploaded_frames_lock:
        _shared_snapshots_local[(job.id, token)] = snapshot


def _load_output_snapshot(job: GPUJob) -> dict[str, dict[str, list[int]]] | None:
    token = _claim_token(job)
    from .. import distributed

    client = distributed.shared_client()
    if client is not None:
        raw = client.get(_snapshot_key(job.id, token))
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None
    with _uploaded_frames_lock:
        return _shared_snapshots_local.get((job.id, token))


def _expected_frame_indices(job: GPUJob, clip) -> set[int] | None:
    """Valid integer output frame indices for *job*, or None if names cannot be mapped with certainty."""
    input_asset = getattr(clip, "input_asset", None) if clip is not None else None
    if input_asset is None:
        return None
    fr = (job.params or {}).get("frame_range")
    if isinstance(fr, (list, tuple)) and len(fr) == 2:
        try:
            start, end = int(fr[0]), int(fr[1])
            if start < 0 or end < start:
                return None
        except (TypeError, ValueError):
            return None
    else:
        start, end = 0, None

    if input_asset.asset_type == "video":
        count = int(input_asset.frame_count or 0)
        if count <= 0:
            return None
        stop = min(end + 1, count) if end is not None else count
        return set(range(start, max(start, stop)))

    get_files = getattr(input_asset, "get_frame_files", None)
    frame_files = get_files() if callable(get_files) else []
    if not frame_files:
        return None
    numbers = resolve_frame_numbers(frame_files)
    if end is not None:
        numbers = numbers[start : end + 1]
    return set(numbers) or None


def _frame_numbering(clip) -> str | None:
    """Return 'trailing' or 'position' for a sequence clip, or None otherwise."""
    input_asset = getattr(clip, "input_asset", None) if clip is not None else None
    if input_asset is None or input_asset.asset_type == "video":
        return None
    get_files = getattr(input_asset, "get_frame_files", None)
    frame_files = get_files() if callable(get_files) else []
    if not frame_files:
        return None
    return "trailing" if unique_trailing_numbers(frame_files) is not None else "position"


def _matches_expected_frame(filename: str, expected_indices: set[int] | None) -> bool:
    if expected_indices is None:
        return True
    stem = os.path.splitext(os.path.basename(filename))[0]
    if not stem.isdigit():
        return False
    return int(stem) in expected_indices


def _record_uploaded_frames(job: GPUJob, pass_name: str, filenames: list[str]) -> None:
    frames = [os.path.basename(f) for f in filenames if _is_frame_filename(f)]
    if not frames:
        return
    token = _claim_token(job)
    from .. import distributed

    client = distributed.shared_client()
    if client is not None:
        key = _upload_key(job.id, token, pass_name)
        pipe = client.pipeline()
        pipe.sadd(key, *frames)
        pipe.expire(key, _UPLOAD_TRACK_TTL)
        pipe.execute()
        return
    with _uploaded_frames_lock:
        by_pass = _uploaded_frames_local.setdefault((job.id, token), {})
        by_pass.setdefault(pass_name, set()).update(frames)


def _count_uploaded_frames(job: GPUJob, passes: list[str], expected_indices: set[int] | None = None) -> int:
    if not passes:
        return 0
    token = _claim_token(job)
    from .. import distributed

    client = distributed.shared_client()
    if client is not None:
        if expected_indices is None:
            return min(int(client.scard(_upload_key(job.id, token, p)) or 0) for p in passes)
        return min(
            sum(
                1
                for name in client.smembers(_upload_key(job.id, token, p))
                if _matches_expected_frame(name, expected_indices)
            )
            for p in passes
        )
    with _uploaded_frames_lock:
        by_pass = _uploaded_frames_local.get((job.id, token), {})
        return min(
            sum(1 for name in by_pass.get(p, ()) if _matches_expected_frame(name, expected_indices)) for p in passes
        )


def clear_uploaded_frames(job: GPUJob) -> None:
    """Clear recorded upload frame counts, snapshot, and transfer mode for this claim."""
    token = _claim_token(job)
    from .. import distributed

    client = distributed.shared_client()
    if client is not None:
        keys = [
            *(_upload_key(job.id, token, p) for p in _OUTPUT_DIRS),
            _snapshot_key(job.id, token),
            _transfer_key(job.id, token),
        ]
        try:
            client.delete(*keys)
        except Exception:
            logger.debug("Failed to clear uploaded frame tracking for job %s", job.id, exc_info=True)
        return
    with _uploaded_frames_lock:
        _uploaded_frames_local.pop((job.id, token), None)
        _shared_snapshots_local.pop((job.id, token), None)
        _claim_info_local.pop((job.id, token), None)


def _count_disk_frames(
    job: GPUJob,
    clip,
    passes: list[str],
    expected_indices: set[int] | None = None,
) -> int:
    if not clip or not passes:
        return 0
    snapshot = _load_output_snapshot(job)
    fallback_cutoff = (job.started_at - _SHARED_FALLBACK_SKEW_SECONDS) if job.started_at > 0 else 0.0
    counts: list[int] = []
    for p in passes:
        subdir = _OUTPUT_DIRS.get(p)
        if not subdir:
            counts.append(0)
            continue
        target = os.path.join(clip.root_path, subdir)
        if not os.path.isdir(target):
            counts.append(0)
            continue
        prev = snapshot.get(p, {}) if snapshot is not None else None
        count = 0
        for entry in os.listdir(target):
            if not _is_frame_filename(entry) or not _matches_expected_frame(entry, expected_indices):
                continue
            fpath = os.path.join(target, entry)
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            if not os.path.isfile(fpath) or st.st_size <= 0:
                continue
            if prev is not None:
                if prev.get(entry) != [st.st_mtime_ns, st.st_size]:
                    count += 1
            elif st.st_mtime > fallback_cutoff:
                count += 1
        counts.append(count)
    return min(counts) if counts else 0


_PER_NODE_TOKEN_REQUIRED = "Create a per-node token under Nodes → Add Node and set it as CK_AUTH_TOKEN on the node."


def _set_node_identity(request: Request, record=None) -> None:
    """Attach the authenticated token to the request (all None without a per-node token)."""
    request.state.node_org_id = record.org_id if record else None
    request.state.node_token_hash = record.token_hash if record else None
    request.state.node_token_owner_id = record.created_by if record else None
    request.state.node_token_node_id = record.node_id if record else None  # None before registration


def _check_node_auth(request: Request) -> None:
    """Verify node auth.

    With CK_AUTH_ENABLED every request needs a valid per-node token.

    With auth disabled, checks in order:
    1. Per-node token (from node_tokens store) — sets request.state.node_org_id
    2. Legacy CK_AUTH_TOKEN shared secret
    3. If neither is configured, allow all (backward compat)

    When a bearer token is provided but is invalid, auth always fails —
    even if no auth is configured. This prevents revoked tokens from
    granting access.
    """
    from .. import auth as server_auth

    header = request.headers.get("Authorization", "")
    bearer = header[7:] if header.startswith("Bearer ") else ""

    if bearer:
        # Check per-node tokens first
        from ..node_tokens import get_node_token_store

        node_token = get_node_token_store().validate(bearer, client_ip=_node_client_ip(request))
        if node_token:
            # A banned owner cannot run nodes. The ban is read live on every
            # request, so unbanning restores the same token without re-issue.
            if node_token.created_by and _is_user_banned(node_token.created_by):
                raise HTTPException(
                    status_code=403,
                    detail="Node token owner is suspended",
                )
            _set_node_identity(request, node_token)
            return

        # Check legacy shared secret
        if _AUTH_TOKEN and hmac.compare_digest(bearer.encode(), _AUTH_TOKEN.encode()):
            if server_auth.AUTH_ENABLED:
                raise HTTPException(
                    status_code=401,
                    detail=f"The shared node secret is not accepted when login is enabled. {_PER_NODE_TOKEN_REQUIRED}",
                )
            _set_node_identity(request)
            return

        # Token was provided but didn't match anything — always reject
        raise HTTPException(status_code=401, detail="Invalid or revoked node auth token")

    # No bearer token at all
    if server_auth.AUTH_ENABLED:
        raise HTTPException(status_code=401, detail=f"Authentication required. {_PER_NODE_TOKEN_REQUIRED}")
    if not _AUTH_TOKEN:
        # Check if per-node tokens have been created — if so, require auth
        from ..node_tokens import get_node_token_store

        if get_node_token_store().list_all():
            raise HTTPException(status_code=401, detail="Authentication required")
        _set_node_identity(request)
        return  # no auth configured, allow all

    raise HTTPException(status_code=401, detail="Invalid or missing node auth token")


def _node_client_ip(request: Request) -> str | None:
    ip = _client_ip(request)
    return None if ip == "unknown" else ip


def _check_node_identity(request: Request, node_id: str) -> None:
    """Verify the authenticated token is bound to this node_id.

    Skipped for legacy shared-secret auth and no-auth mode (node_token_hash is None).
    Registration binds the token to the node, so this check runs on all
    subsequent requests (heartbeat, job dispatch, file transfer, etc.).
    """
    bound_node_id = getattr(request.state, "node_token_node_id", None)
    if getattr(request.state, "node_token_hash", None) is not None and bound_node_id is None:
        # A per-node token is only bound by /register; until then it can't act as any node.
        raise HTTPException(status_code=403, detail="Register this node before using its token")
    if bound_node_id is not None and bound_node_id != node_id:
        raise HTTPException(status_code=403, detail="Token not authorized for this node")
    owner_id = _get_node_owner_id(request, node_id)
    if owner_id and _is_user_banned(owner_id):
        raise HTTPException(status_code=403, detail="Node token owner is suspended")


def _reject_node_takeover(request: Request, node_id: str) -> None:
    """Stop a per-node token from registering as a node that belongs to someone else.

    Registration overwrites the node's org and owner, so without this any user
    with a fresh token could claim another org's node id and receive its jobs.
    """
    token_hash = getattr(request.state, "node_token_hash", None)
    if token_hash is None:
        return  # legacy shared secret / no-auth mode: operator-controlled
    from ..node_tokens import get_node_token_store
    from ..orgs import get_org_store

    deleted_orgs = {o.org_id for o in get_org_store().list_deleted_orgs()}
    if any(
        t.node_id == node_id
        and not t.revoked
        and t.org_id not in deleted_orgs
        and not hmac.compare_digest(t.token_hash, token_hash)
        for t in get_node_token_store().list_all()
    ):
        raise HTTPException(
            status_code=403,
            detail="This node id is registered with another token. Revoke that token first.",
        )
    existing = get_node_state().get_node(node_id)
    if existing is None:
        return
    token_org = getattr(request.state, "node_org_id", None)
    token_owner = getattr(request.state, "node_token_owner_id", None)
    if (existing.org_id and existing.org_id != token_org) or (
        existing.owner_user_id and token_owner and existing.owner_user_id != token_owner
    ):
        raise HTTPException(status_code=403, detail="This node id belongs to another owner")
    if not existing.org_id and not existing.owner_user_id and existing.is_alive:
        # An online node on the legacy shared secret; it can move to a token once offline.
        raise HTTPException(status_code=403, detail="This node id is in use by another node")


def _is_user_banned(owner_id: str) -> bool:
    from ..auth import AccountStoreUnavailable, is_banned

    try:
        return is_banned(owner_id)
    except AccountStoreUnavailable as e:
        # Nodes retry after a 503. After a 403 they drop the result of a finished job.
        raise HTTPException(status_code=503, detail="Service temporarily unavailable. Please try again.") from e


def _get_node_owner_id(request: Request, node_id: str) -> str | None:
    """Resolve registered ownership; ownerless legacy nodes keep legacy access."""
    token_owner = getattr(request.state, "node_token_owner_id", None)
    if token_owner:
        return token_owner
    node = get_node_state().get_node(node_id)
    if node and node.owner_user_id:
        return node.owner_user_id
    # Older registrations may have only a token-to-node binding in storage.
    from ..node_tokens import get_node_token_store

    return next(
        (
            record.created_by
            for record in get_node_token_store().list_all()
            if record.node_id == node_id and record.created_by
        ),
        None,
    )


def _may_use_shared_storage(node: NodeInfo, owner_id: str | None, job) -> bool:
    """True if the node can genuinely be on the server's own storage for this job.

    ``shared_storage`` is self-reported and the clip path carries clip and
    project names, so it is only trusted for the node's own org or for nodes
    run by a platform admin.
    """
    if job.org_id == node.org_id:
        return True
    if not owner_id:
        return False
    try:
        from ..users import get_user_store

        owner = get_user_store().get_user(owner_id)
    except Exception:
        logger.warning("Could not look up the owner of node %s", node.node_id, exc_info=True)
        return False
    return owner is not None and owner.tier == "platform_admin"


def _restore_clip_name(message: str, job) -> str:
    """Put the clip name back into a node message that quotes the job id in its place."""
    return message.replace(f"'{job.id}'", f"'{job.clip_name}'")


router = APIRouter(prefix="/api/nodes", tags=["nodes"], dependencies=[Depends(_check_node_auth)])


def _node_clips_dir(node_id: str, org_id: str | None = None) -> str:
    """Resolve org-scoped clips dir. Tries: explicit org_id > node's current job > node's org."""
    if not org_id:
        node = get_node_state().get_node(node_id)
        if node and node.current_job_id:
            queue = get_queue()
            job = queue.find_job_by_id(node.current_job_id)
            if job and job.org_id:
                return resolve_node_clips_dir(job.org_id)
        org_id = node.org_id if node else None
    return resolve_node_clips_dir(org_id)


def _running_job(node_id: str, job_id: str | None, not_found: HTTPException):
    """Return the job this node is running, or raise *not_found*.

    File transfer is only allowed for a job the scheduler dispatched to this
    node: it must be running and claimed by this node.
    """
    if not job_id:
        raise not_found
    job = get_queue().find_job_by_id(job_id)
    if job is None or job.claimed_by != node_id or job.status != JobStatus.RUNNING:
        raise not_found
    return job


def _clip_for_job(job, not_found: HTTPException):
    """Return the job's clip. The clips dir comes from the job's own org, never from caller input."""
    try:
        clips_dir = resolve_node_clips_dir(job.org_id)
    except ValueError:
        raise not_found from None
    clips = get_service().scan_clips(clips_dir)
    clip = next((c for c in clips if c.name == job.clip_name), None)
    if not clip:
        raise not_found
    return clip


def _claimed_job_clip(node_id: str, clip_name: str, job_id: str | None):
    """Clip-name routes (agents without the opaque capability): the name must match the job."""
    not_found = HTTPException(status_code=404, detail=f"Clip '{clip_name}' not found")
    job = _running_job(node_id, job_id, not_found)
    if job.clip_name != clip_name:
        raise not_found
    return job, _clip_for_job(job, not_found)


def _job_keyed_clip(node_id: str, job_id: str):
    """Job-keyed routes: resolve (job, clip) without the node ever naming the clip."""
    not_found = HTTPException(status_code=404, detail="Job not found")
    job = _running_job(node_id, job_id, not_found)
    return job, _clip_for_job(job, not_found)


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
    get_node_state().update_node(node_id, node)


def _restore_node_config(node: NodeInfo) -> None:
    """Restore persisted settings when a node re-registers."""
    from ..node_config_store import load_node_config

    cfg = load_node_config(node.node_id)
    if cfg:
        node.paused = cfg.get("paused", False)
        node.visibility = cfg.get("visibility", "private")
        sched = cfg.get("schedule", {})
        if sched:
            node.schedule = NodeSchedule(
                enabled=sched.get("enabled", False),
                start=sched.get("start", "00:00"),
                end=sched.get("end", "23:59"),
            )
        node.accepted_types = normalize_job_types(cfg.get("accepted_types", []))


# --- Schemas ---


class GPUSlotSchema(BaseModel):
    index: int
    name: str
    vram_total_gb: float = 0.0
    vram_free_gb: float = 0.0


class NodeSecurityInfo(BaseModel):
    """Self-reported security posture from the node agent."""

    running_as_root: bool = True  # default unsafe until proven otherwise
    hardened: bool = False
    uid: int = 0
    read_only_fs: bool = False
    agent_version: str = ""
    build_number: int = 0  # Unix timestamp of the git commit — higher = newer


class NodeRegisterRequest(BaseModel):
    node_id: str
    name: str
    host: str
    gpus: list[GPUSlotSchema] = []
    gpu_name: str = ""
    vram_total_gb: float = 0.0
    vram_free_gb: float = 0.0
    capabilities: list[str] = []
    engines: list[str] | None = None
    model_compiled: bool = False
    shared_storage: str | None = None
    org_id: str | None = None
    accepted_types: list[str] = []
    security: NodeSecurityInfo = NodeSecurityInfo()
    restarted: bool = False  # the node process just started, so it holds no jobs


class NodeHeartbeatRequest(BaseModel):
    vram_free_gb: float = 0.0
    status: str = "online"
    logs: list[str] = []
    cpu_stats: dict = {}
    engines: list[str] | None = None


class JobResultRequest(BaseModel):
    job_id: str
    status: str  # "completed", "cancelled" or "failed"
    error_message: str | None = None
    download_mbps: float | None = None
    upload_mbps: float | None = None


class JobWarningRequest(BaseModel):
    job_id: str
    message: str


# --- Registration ---


def _release_jobs_of_restarted_node(node_id: str) -> None:
    """Free jobs a node was running when its process went away.

    The node is alive again under the same id, so the reaper would only notice
    once the job had made no progress for the whole stall timeout.
    """
    from ..reaper import release_job

    queue = get_queue()
    for job in list(queue.running_jobs):
        if job.status == JobStatus.RUNNING and job.claimed_by == node_id:
            outcome = release_job(queue, job)
            if outcome is not None:
                logger.warning("Node %s restarted while running job %s; job is now %s", node_id, job.id, outcome.value)
    get_node_state().set_idle(node_id)


@router.post("/register")
def register_node(req: NodeRegisterRequest, request: Request):
    """Register a new worker node or update an existing one."""
    import os as _os

    # --- Security posture checks ---
    security_warnings: list[str] = []
    require_hardened = _os.environ.get("CK_REQUIRE_HARDENED", "").strip().lower() in ("true", "1", "yes")

    # Server-verifiable: is the node using a per-node token (not legacy shared secret)?
    has_per_node_token = getattr(request.state, "node_token_hash", None) is not None
    if not has_per_node_token:
        security_warnings.append("using legacy shared secret instead of per-node token")

    # Server-verifiable: is the connection over HTTPS? (TrustedEdgeHeadersMiddleware
    # rewrites request.url.scheme from verified edge headers and strips X-Forwarded-*.)
    if request.url.scheme != "https" and request.url.hostname not in ("localhost", "127.0.0.1"):
        security_warnings.append("connecting over plain HTTP (tokens in cleartext)")

    # Self-reported: running as root?
    if req.security.running_as_root:
        security_warnings.append("running as root (uid 0)")

    # Note: read_only_fs and hardened mode are informational only.
    # The default Docker image runs as non-root (nodeuser, uid 1000)
    # which is sufficient for the default security posture.

    # Reject if CK_REQUIRE_HARDENED and node doesn't meet requirements
    if require_hardened:
        if req.security.running_as_root or not has_per_node_token:
            raise HTTPException(
                status_code=403,
                detail=f"Node rejected: server requires hardened nodes. Issues: {', '.join(security_warnings)}",
            )

    if security_warnings:
        logger.warning(f"Node {req.name} ({req.node_id}) security: {', '.join(security_warnings)}")

    # Update security reputation (clears penalty if no warnings)
    from ..node_reputation import record_security_warning

    record_security_warning(req.node_id, security_warnings)

    # --- VRAM check ---
    from backend.vram import get_min_node_vram_gb, vram_meets_requirement

    min_vram = get_min_node_vram_gb()
    node_vram = max((g.vram_total_gb for g in req.gpus), default=0.0) if req.gpus else req.vram_total_gb
    if min_vram > 0 and not vram_meets_requirement(node_vram, min_vram):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Node rejected: GPU has {node_vram:.1f}GB VRAM, minimum {min_vram:g}GB required. "
                "CorridorKey 2.0 requires at least 4GB VRAM for inference (6GB for 4K)."
            ),
        )

    # --- Registration ---
    _reject_node_takeover(request, req.node_id)
    owner_id = _get_node_owner_id(request, req.node_id)
    if owner_id and _is_user_banned(owner_id):
        raise HTTPException(status_code=403, detail="Node token owner is suspended")
    # Org from per-node token takes precedence; legacy auth cannot self-assign org
    org_id = getattr(request.state, "node_org_id", None)
    if not org_id and req.org_id:
        logger.warning(
            f"Node {req.name} ({req.node_id}) attempted org_id override ({req.org_id}) without per-node token — ignored"
        )
    gpu_slots = [
        GPUSlot(index=g.index, name=g.name, vram_total_gb=g.vram_total_gb, vram_free_gb=g.vram_free_gb)
        for g in req.gpus
    ]
    from ..version import MIN_NODE_BUILD, VERSION_STRING, node_version_ok

    version_ok = node_version_ok(req.security.build_number, req.security.agent_version)
    info = NodeInfo(
        node_id=req.node_id,
        name=req.name,
        host=req.host,
        gpus=gpu_slots,
        gpu_name=req.gpu_name,
        vram_total_gb=req.vram_total_gb,
        vram_free_gb=req.vram_free_gb,
        capabilities=req.capabilities,
        model_compiled=req.model_compiled,
        shared_storage=req.shared_storage,
        org_id=org_id,
        owner_user_id=getattr(request.state, "node_token_owner_id", None) or owner_id,
        accepted_types=req.accepted_types,
        agent_version=req.security.agent_version,
        build_number=req.security.build_number,
        version_ok=version_ok,
    )
    # Bind per-node token to this node_id (reject if already bound to different node)
    token_hash = getattr(request.state, "node_token_hash", None)
    bound_node_id = getattr(request.state, "node_token_node_id", None)
    if token_hash and bound_node_id and bound_node_id != req.node_id:
        raise HTTPException(status_code=403, detail="This token is already bound to a different node")

    get_node_state().register(info)
    if req.restarted:
        _release_jobs_of_restarted_node(req.node_id)
    # Associate the per-node token with this node_id
    if token_hash:
        from ..node_tokens import get_node_token_store

        get_node_token_store().mark_used_by_node(token_hash, req.node_id)
    # Re-fetch to get the merged state (register preserves UI-set fields on re-register)
    node = get_node_state().get_node(req.node_id)
    if node:
        _restore_node_config(node)
        # Write the restored fields back — required on Redis-backed state where
        # get_node() returns a deserialized copy and mutations don't round-trip
        # automatically (CRKY-197). In-memory state is a no-op here.
        get_node_state().update_node(req.node_id, node)
        manager.send_node_update(node.to_safe_dict(), org_id=node.org_id)
    if not version_ok:
        logger.info(
            f"Node {req.name} outdated: build {req.security.build_number} < minimum {MIN_NODE_BUILD} "
            f"(node: {req.security.agent_version}, server: {VERSION_STRING})"
        )

    return {
        "status": "registered",
        "node_id": req.node_id,
        "security_warnings": security_warnings,
        "server_version": VERSION_STRING,
        "version_match": version_ok,
    }


@router.post("/{node_id}/heartbeat")
def node_heartbeat(node_id: str, req: NodeHeartbeatRequest, request: Request):
    """Update node heartbeat and VRAM status."""
    _check_node_identity(request, node_id)
    # 410 Gone = node was explicitly removed via UI, agent should shut down
    if get_node_state().is_dismissed(node_id):
        raise HTTPException(status_code=410, detail="Node was removed — shutting down")
    if not get_node_state().heartbeat(node_id, req.vram_free_gb, req.status):
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not registered")
    node = get_node_state().get_node(node_id)
    if node:
        if req.logs:
            node.append_logs(req.logs)
        if req.cpu_stats:
            node.cpu_stats = req.cpu_stats
            node.record_health()
        # Write mutations back to state backend (required for Redis)
        if req.logs or req.cpu_stats:
            get_node_state().update_node(node_id, node)
        # Note: GPU credit contribution is tracked on job COMPLETION,
        # not heartbeat. See report_job_result below. This prevents
        # nodes from faking "busy" status to earn credits.
        manager.send_node_update(node.to_safe_dict(), org_id=node.org_id)
    return {"status": "ok"}


@router.delete("/{node_id}")
def unregister_node(node_id: str, request: Request):
    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    get_node_state().unregister(node_id, dismiss=True)
    manager.send_node_offline(node_id, org_id=node.org_id if node else None)
    return {"status": "unregistered"}


@router.get("")
def list_nodes(request: Request):
    """List registered nodes, filtered to the caller's org."""
    caller_org = getattr(request.state, "node_org_id", None)
    nodes = get_node_state().list_nodes()
    if caller_org:
        nodes = [n for n in nodes if n.org_id == caller_org or n.visibility == "shared"]
    return [n.to_safe_dict() for n in nodes]


@router.get("/{node_id}/health")
def get_node_health(node_id: str, request: Request):
    """Get health history for a node (last 60 snapshots, ~10 min at 10s intervals)."""
    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    return {"history": node.health_history}


@router.get("/{node_id}/logs")
def get_node_logs(node_id: str, request: Request):
    """Get recent log lines from a node."""
    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    return {"logs": node.recent_logs}


# --- Pause / Schedule ---


class NodeScheduleRequest(BaseModel):
    enabled: bool = False
    start: str = "00:00"
    end: str = "23:59"


@router.post("/{node_id}/pause")
def pause_node(node_id: str, request: Request):
    """Pause a node — it won't receive new jobs until resumed."""
    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    node.paused = True
    _save_node_config(node_id, node)
    manager.send_node_update(node.to_safe_dict(), org_id=node.org_id)
    return {"status": "paused"}


@router.post("/{node_id}/resume")
def resume_node(node_id: str, request: Request):
    """Resume a paused node."""
    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    node.paused = False
    _save_node_config(node_id, node)
    manager.send_node_update(node.to_safe_dict(), org_id=node.org_id)
    return {"status": "resumed"}


@router.get("/{node_id}/schedule")
def get_node_schedule(node_id: str, request: Request):
    """Get a node's active hours schedule."""
    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    return node.schedule.to_dict()


@router.put("/{node_id}/schedule")
def set_node_schedule(node_id: str, req: NodeScheduleRequest, request: Request):
    """Set a node's active hours schedule."""
    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    node.schedule = NodeSchedule(enabled=req.enabled, start=req.start, end=req.end)
    _save_node_config(node_id, node)
    manager.send_node_update(node.to_safe_dict(), org_id=node.org_id)
    return node.schedule.to_dict()


class AcceptedTypesRequest(BaseModel):
    accepted_types: list[str] = []  # empty = all types


@router.put("/{node_id}/accepted-types")
def set_accepted_types(node_id: str, req: AcceptedTypesRequest, request: Request):
    """Set which job types a node will accept. Empty list = all types."""
    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    node.accepted_types = req.accepted_types
    _save_node_config(node_id, node)
    manager.send_node_update(node.to_safe_dict(), org_id=node.org_id)
    return {"accepted_types": node.accepted_types}


# --- Job dispatch ---


@router.get("/{node_id}/next-job")
async def get_next_job(node_id: str, request: Request, gpu_index: int | None = Query(default=None)):
    """Get the next available job for a node to process.

    Uses reputation-weighted dispatch: low-reputation nodes are delayed
    slightly so higher-reputation nodes claim jobs first. This naturally
    routes work to faster, more reliable nodes without a complex scheduler.
    """
    import asyncio as _asyncio

    _check_node_identity(request, node_id)
    node = get_node_state().get_node(node_id)
    if not node or not node.is_alive:
        raise HTTPException(status_code=404, detail="Node not registered or offline")
    # Defense in depth: the live ban check must precede every remote claim.
    owner_id = node.owner_user_id or _get_node_owner_id(request, node_id)
    if owner_id and _is_user_banned(owner_id):
        raise HTTPException(status_code=403, detail="Node token owner is suspended")

    if not node.can_accept_jobs:
        return {"job": None, "reason": "paused" if node.paused else "outside_schedule"}

    # Block during maintenance mode (CRKY-149)
    from .admin import is_maintenance_active

    if is_maintenance_active():
        return {"job": None, "reason": "maintenance"}

    # Block outdated nodes from picking up jobs
    if not node.version_ok:
        return {"job": None, "reason": "outdated"}

    # Reputation-weighted delay: high-rep nodes claim immediately,
    # low-rep nodes wait up to 1 second. Score 100 = 0s, score 0 = 1s.
    from ..node_reputation import get_reputation

    rep = get_reputation(node_id)
    if rep.completed_jobs + rep.failed_jobs >= 3:
        # Only apply delay after enough history to judge
        score = rep.score
        # Compiled nodes get a dispatch boost (claim jobs faster)
        if node.model_compiled:
            score = min(100, score + 10)
        delay = max(0.0, (100 - score) / 100.0)  # 0-1 second
        if delay > 0.05:
            await _asyncio.sleep(delay)

    queue = get_queue()
    # Org isolation (CRKY-19): private nodes only claim jobs from their org.
    # Shared nodes (visibility=shared) can claim from any org.
    # Org-less nodes in multi-tenant mode cannot claim any jobs.
    from ..auth import AUTH_ENABLED

    if AUTH_ENABLED and not node.org_id and node.visibility != "shared":
        return {"job": None, "reason": "no_org"}
    # Shared nodes: build exclusion list of orgs that opted out
    exclude_orgs: set[str] = set()
    if node.visibility == "shared":
        from ..org_prefs import get_orgs_disallowing_shared_nodes

        exclude_orgs.update(get_orgs_disallowing_shared_nodes())
        # Opting out is about other people's nodes, not the org's own.
        exclude_orgs.discard(node.org_id)

    claim_org = node.org_id if node.visibility != "shared" else None
    owner_id = node.owner_user_id or _get_node_owner_id(request, node_id)
    if owner_id and _is_user_banned(owner_id):
        raise HTTPException(status_code=403, detail="Node token owner is suspended")
    from backend.vram import node_vram_for_gpu

    job = queue.claim_job(
        node_id,
        accepted_types=node.accepted_types or None,
        org_id=claim_org,
        exclude_orgs=exclude_orgs or None,
        vram_gb=node_vram_for_gpu(node, gpu_index),
        claimer_tags=verification.claimer_tags(node_id, owner_id, node.org_id),
        claimer_org=node.org_id or None,
    )
    if job is None:
        return {"job": None}

    # Build job payload with file info
    clip = None
    service = get_service()
    try:
        job_clips_dir = _node_clips_dir(node_id, org_id=job.org_id)
    except ValueError:
        logger.info("Cancelling claimed job %s: org %s is deleted or missing", job.id, job.org_id)
        queue.cancel_job(job)
        queue.mark_cancelled(job)
        if verification.is_verification(job):
            verification.abandon(job, "the organization was deleted")
        return {"job": None}
    clips = service.scan_clips(job_clips_dir)
    for c in clips:
        if c.name == job.clip_name:
            clip = c
            break

    from ..worker import verify_clip_frame_count

    mismatch = verify_clip_frame_count(job, clip)
    if mismatch:
        if queue.fail_job(job, mismatch) is not False:
            manager.send_job_status(
                job.id, JobStatus.FAILED.value, error=mismatch, org_id=job.org_id, clip_name=job.clip_name
            )
        get_node_state().set_idle(node_id)
        return {"job": None}

    # Assign the job to this node
    get_node_state().set_busy(node_id, job.id)
    if not verification.is_verification(job):
        manager.send_job_status(job.id, JobStatus.RUNNING.value, org_id=job.org_id, clip_name=job.clip_name)

    # Shared storage skips file transfer, but only for nodes allowed to see the path.
    # A check always uploads, so it can't touch the outputs it is compared with.
    use_shared = node.shared_storage is not None and not verification.is_verification(job)
    if use_shared and not _may_use_shared_storage(node, owner_id, job):
        use_shared = False
        logger.info("Node %s: job %s uses file transfer, shared storage is not allowed for it", node_id, job.id)
    _record_claim_info(job, use_shared, _expected_frame_indices(job, clip), node)
    if use_shared and clip is not None:
        _record_output_snapshot(job, clip, _enabled_output_passes(job))

    payload = {
        "id": job.id,
        "job_type": verification.public_job_type(job),
        "params": verification.public_params(job),
        "use_shared_storage": use_shared,
        # A shared-storage node reads the clip folder directly, so it needs the path.
        "shared_clip_root": clip.root_path if clip and use_shared else None,
    }
    frame_numbering = _frame_numbering(clip)
    if frame_numbering is not None and not use_shared:
        payload["frame_numbering"] = frame_numbering
    # Clip names often carry client or project names, and the node owner may be
    # another org. Only agents that predate the job-keyed routes get them.
    if _OPAQUE_CAPABILITY not in node.capabilities:
        payload["clip_name"] = job.clip_name
        payload["clip"] = _clips_mod._clip_to_schema(clip).__dict__ if clip else None

    return {"job": payload}


_VALID_JOB_PHASES = {"", "downloading", "first_pass", "keying", "uploading"}


@router.post("/{node_id}/job-progress")
def report_job_progress(
    node_id: str,
    job_id: str,
    current: int,
    total: int,
    request: Request,
    phase: str | None = None,
    phase_current: int | None = None,
    phase_total: int | None = None,
):
    """Node reports job progress."""
    _check_node_identity(request, node_id)
    if phase is not None and phase not in _VALID_JOB_PHASES:
        raise HTTPException(status_code=422, detail=f"Invalid phase: {phase!r}")
    if phase_current is not None and phase_current < 0:
        raise HTTPException(status_code=422, detail="phase_current must be non-negative")
    if phase_total is not None and phase_total < 0:
        raise HTTPException(status_code=422, detail="phase_total must be non-negative")
    if phase_current is not None and phase_total is not None and phase_total > 0 and phase_current > phase_total:
        raise HTTPException(status_code=422, detail="phase_current cannot exceed phase_total")
    queue = get_queue()
    job = queue.find_job_by_id(job_id)
    has_phase = phase is not None or phase_current is not None or phase_total is not None
    if job and job.claimed_by != node_id:
        # Only the claiming node may update a job. A reaped (unclaimed) job
        # gets no updates; another node's or the local worker's job is refused.
        if job.claimed_by is None:
            return {"status": "ok"}
        raise HTTPException(status_code=403, detail="Job is assigned to a different node")
    if not job and (current > 0 or total > 0 or has_phase):
        # Unknown job id: nothing to update and no org to scope a broadcast to.
        return {"status": "ok"}
    if job:
        # Don't overwrite real frame counts with zeros (cancel check sends 0,0)
        if current > 0 or total > 0 or has_phase:
            import time as _time

            if current > 0 or total > 0:
                job.current_frame = current
                job.total_frames = total
            if phase is not None:
                job.phase = phase
            elif current > 0 and job.phase in ("", "downloading", "first_pass"):
                # Multi-GPU nodes may omit phase once frames arrive.
                job.phase = "keying"
            if phase_current is not None:
                job.phase_current = phase_current
            if phase_total is not None:
                job.phase_total = phase_total
            job.last_progress_at = _time.time()
            # Persist the mutation — on Redis-backed state, find_job_by_id
            # returns a deserialized copy, so mutating the local variable
            # alone doesn't round-trip. No-op on in-memory state.
            queue.update_job(job)
    oid = job.org_id if job else None
    # A cancelled job stays RUNNING until its node stops, so the request itself
    # is what tells the node to stop.
    cancelled = job is not None and (
        job.status == JobStatus.CANCELLED or (job.status == JobStatus.RUNNING and queue.is_cancel_requested(job))
    )
    if (current > 0 or total > 0 or has_phase) and not (job and verification.is_verification(job)):
        ws_current = job.current_frame if job else current
        ws_total = job.total_frames if job else total
        ws_phase = job.phase if (job and has_phase) else phase
        ws_phase_current = job.phase_current if (job and has_phase) else phase_current
        ws_phase_total = job.phase_total if (job and has_phase) else phase_total
        manager.send_job_progress(
            job_id,
            "",
            ws_current,
            ws_total,
            org_id=oid,
            phase=ws_phase,
            phase_current=ws_phase_current,
            phase_total=ws_phase_total,
        )
    return {"status": "cancelled" if cancelled else "ok"}


@router.post("/{node_id}/job-warning")
def report_job_warning(node_id: str, req: JobWarningRequest, request: Request):
    """Forward a remote node warning to the job's subscribers and server log."""
    _check_node_identity(request, node_id)
    job = get_queue().find_job_by_id(req.job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.claimed_by != node_id:
        if job.claimed_by is None:
            return {"status": "ignored"}
        raise HTTPException(status_code=403, detail="Job is assigned to a different node")
    message = _restore_clip_name(req.message, job)
    logger.warning("Job %s warning from node %s: %s", req.job_id, node_id, message)
    if not verification.is_verification(job):
        manager.send_job_warning(req.job_id, message, org_id=job.org_id, clip_name=job.clip_name)
    return {"status": "ok"}


def _ignore_lost_claim(node_id: str, job: GPUJob) -> dict[str, str]:
    """The job was requeued or finished elsewhere after the claim check: no credits, no next step."""
    logger.warning("Node %s lost its claim on job %s while reporting; ignoring", node_id, job.id)
    get_node_state().set_idle(node_id)
    return {"status": "ignored"}


@router.post("/{node_id}/job-result")
def report_job_result(node_id: str, req: JobResultRequest, request: Request, background: BackgroundTasks):
    """Node reports job completion or failure."""
    _check_node_identity(request, node_id)
    queue = get_queue()
    job = queue.find_job_by_id(req.job_id)
    if not job:
        # Job may have been reaped and re-completed by another worker.
        # The node still did valid work (files already uploaded), so accept gracefully.
        logger.warning(f"Node {node_id} reported result for unknown job {req.job_id} (may have been reaped)")
        get_node_state().set_idle(node_id)
        return {"status": "ok"}

    # Only the node holding the claim may report on a job. Anything else would
    # let one node complete, cancel or fail other orgs' queued jobs (or jobs on
    # the local worker) and move GPU credits between orgs.
    if job.claimed_by is None or job.status != JobStatus.RUNNING:
        # Reaped and requeued, or already finished: the result no longer
        # applies. Don't touch the job or credits; a replay can't double-charge.
        if job.claimed_by not in (None, node_id):
            raise HTTPException(status_code=403, detail="Job is assigned to a different node")
        logger.warning(
            "Node %s reported %s for job %s which is %s; ignoring", node_id, req.status, req.job_id, job.status.value
        )
        get_node_state().set_idle(node_id)
        return {"status": "ignored"}
    if job.claimed_by != node_id:
        raise HTTPException(status_code=403, detail="Job is assigned to a different node")

    oid = job.org_id

    import time

    node = get_node_state().get_node(node_id)
    elapsed = time.time() - job.started_at if job.started_at else 0

    # Read cancel request before finishing, because Redis finish clears the cancel key.
    cancel_requested = queue.is_cancel_requested(job) if hasattr(queue, "is_cancel_requested") else job.is_cancelled
    error_detail = _restore_clip_name(req.error_message or "Unknown error", job)
    effective_status = req.status
    if effective_status == "cancelled" and not cancel_requested:
        effective_status = "failed"
        error_detail = "Node reported cancelled without a cancel request"
    elif effective_status not in ("completed", "cancelled") and cancel_requested:
        # Older nodes report a job they stopped on request as failed.
        effective_status = "cancelled"

    if verification.is_verification(job):
        return _finish_verification(node_id, node, job, req, elapsed, background)

    def _lookup_clip():
        service = get_service()
        if service is None:
            return None
        try:
            clips_dir = _node_clips_dir(node_id, org_id=job.org_id)
        except ValueError:
            return None  # the org was deleted while the job ran
        clips = service.scan_clips(clips_dir)
        return next((c for c in clips if c.name == job.clip_name), None)

    clip = None
    clip_frame_count: int | None = None
    max_frames: int | None = None
    if effective_status == "completed":
        from ..credit_guard import _effective_billable_frames, job_price

        claim_info = _get_claim_info(job)
        if claim_info is not None:
            use_shared = claim_info.mode == "shared"
        else:
            owner_id = (
                (node.owner_user_id or (_get_node_owner_id(request, node_id) if request is not None else None))
                if node
                else None
            )
            use_shared = bool(node and node.shared_storage is not None and _may_use_shared_storage(node, owner_id, job))
        clip = _lookup_clip()
        input_asset = getattr(clip, "input_asset", None) if clip else None
        if input_asset:
            clip_frame_count = int(input_asset.frame_count or 0)
        billable = _effective_billable_frames(job, clip_frame_count=clip_frame_count)
        if job_price(job.job_type.value, 1) > 0 and billable > 0:
            passes = _enabled_output_passes(job)
            expected_indices = claim_info.frames if claim_info is not None else _expected_frame_indices(job, clip)
            received = (
                _count_disk_frames(job, clip, passes, expected_indices)
                if use_shared
                else _count_uploaded_frames(job, passes, expected_indices)
            )
            received = min(received, billable)
            if received <= 0:
                effective_status = "failed"
                error_detail = "Node reported completion but no output frames were received"
            else:
                max_frames = received

    # Saved while the job still counts as running, so no cleanup can slip in between.
    if effective_status == "completed" and job.job_type == JobType.INFERENCE and clip is not None:
        stamp_retention(clip.root_path)

    if effective_status in ("completed", "cancelled"):
        from ..credit_guard import decide_charge, settle_charge

        if effective_status == "cancelled" and job.billable_frames is None:
            clip = _lookup_clip()
            input_asset = getattr(clip, "input_asset", None) if clip else None
            if input_asset:
                clip_frame_count = int(input_asset.frame_count or 0)
        settlement = decide_charge(
            job,
            status=effective_status,
            node=node,
            node_id=node_id,
            clip_frame_count=clip_frame_count,
            max_frames=max_frames,
        )
        finished = (
            queue.complete_job(job, settlement=settlement)
            if effective_status == "completed"
            else queue.mark_cancelled(job, settlement=settlement)
        )
        if finished is False:
            return _ignore_lost_claim(node_id, job)
        status_val = JobStatus.COMPLETED.value if effective_status == "completed" else JobStatus.CANCELLED.value
        manager.send_job_status(job.id, status_val, org_id=oid, clip_name=job.clip_name)

        settle_charge(queue, settlement)
        clear_uploaded_frames(job)

        if effective_status == "completed":
            from ..node_reputation import record_job_completed

            record_job_completed(
                node_id,
                job.total_frames,
                elapsed,
                download_mbps=req.download_mbps,
                upload_mbps=req.upload_mbps,
            )
    else:
        # Failed — no credit charge (system fault)
        if queue.fail_job(job, error_detail) is False:
            return _ignore_lost_claim(node_id, job)
        clear_uploaded_frames(job)
        manager.send_job_status(
            job.id, JobStatus.FAILED.value, error="Remote processing error", org_id=oid, clip_name=job.clip_name
        )
        from ..node_reputation import record_job_failed

        record_job_failed(node_id)
        from ..usage_log import record_failed_job

        record_failed_job(job.org_id, elapsed)

    get_node_state().set_idle(node_id)

    # Trigger pipeline chaining if applicable
    from ..worker import _chain_next_pipeline_step

    if effective_status == "completed":
        service = get_service()
        try:
            result_clips_dir = _node_clips_dir(node_id, org_id=job.org_id)
        except ValueError:
            logger.info("Pipeline chain skipped for '%s': org %s is deleted or missing", job.clip_name, job.org_id)
        else:
            _chain_next_pipeline_step(job, queue, result_clips_dir, service)

        owner_id = _get_node_owner_id(request, node_id)
        from ..credit_guard import is_own_gpu

        # Trusted: nodes of the same owner, and those that may use shared storage (a platform admin's).
        if (
            node
            and verification.eligible(job)
            and not is_own_gpu(job, node)
            and not _may_use_shared_storage(node, owner_id, job)
        ):
            background.add_task(_start_verification, job, node_id, owner_id, node.org_id)

    return {"status": "ok"}


def _start_verification(job: GPUJob, node_id: str, owner_id: str | None, node_org: str | None) -> None:
    clips = get_service().scan_clips(resolve_node_clips_dir(job.org_id))
    clip = next((c for c in clips if c.name == job.clip_name), None)
    if clip:
        tags = verification.claimer_tags(node_id, owner_id, node_org)
        verification.start(job, node_id, tags, clip.root_path, get_queue())


def _finish_verification(node_id, node, job, req: JobResultRequest, elapsed: float, background: BackgroundTasks):
    """A check finished: pay the node, compare in the background, never bill or notify the job's org."""
    queue = get_queue()
    settlement = None
    if req.status == "completed":
        claim = _get_claim_info(job)
        frames = _count_uploaded_frames(job, _enabled_output_passes(job), claim.frames if claim else None)
        if job.billable_frames is not None:
            frames = min(frames, job.billable_frames)
        # Same rule as decide_charge: nothing for your own jobs, or if the node changed org since the claim.
        if claim and not claim.own_gpu and node and node.org_id and node.org_id == claim.node_org and frames > 0:
            from ..credit_guard import job_price, make_settlement

            amount = job_price(verification.public_job_type(job), frames)
            if amount > 0:
                settlement = make_settlement(job.id, credit_org=node.org_id, credit_seconds=amount)
        finished = queue.complete_job(job, settlement=settlement)
    elif req.status == "cancelled":
        finished = queue.mark_cancelled(job)
    else:
        finished = queue.fail_job(job, req.error_message or "Unknown error")
    if finished is False:
        return _ignore_lost_claim(node_id, job)
    if req.status == "completed":
        if settlement:
            from ..credit_guard import settle_charge

            settle_charge(queue, settlement)
        from ..node_reputation import record_job_completed

        record_job_completed(
            node_id, job.total_frames, elapsed, download_mbps=req.download_mbps, upload_mbps=req.upload_mbps
        )
    clear_uploaded_frames(job)
    get_node_state().set_idle(node_id)
    background.add_task(verification.finish, job, node_id, req.status == "completed")
    return {"status": "ok"}


# --- File transfer (for nodes without shared storage) ---
#
# Two route families share one implementation. ``/jobs/{job_id}/files`` never
# names the clip and aliases input filenames. ``/files/{clip_name}`` remains for
# agents without the opaque capability and can be removed after one release.


def _pass_dirs(pass_name: str) -> list[str]:
    dirs = _PASS_DIRS.get(pass_name)
    if not dirs:
        raise HTTPException(status_code=400, detail=f"Unknown pass: {pass_name}")
    return dirs


def _output_subdir(pass_name: str) -> str:
    subdir = _OUTPUT_DIRS.get(pass_name)
    if not subdir:
        raise HTTPException(status_code=400, detail=f"Unknown output pass: {pass_name}")
    return subdir


def _find_pass_dir(clip, dirs: list[str]) -> tuple[str | None, str | None]:
    """Return (directory_name, path) of the first pass directory that exists."""
    for d in dirs:
        candidate = os.path.join(clip.root_path, d)
        if os.path.isdir(candidate):
            return d, candidate
    return None, None


def _pass_listing(path: str, opaque: bool) -> dict[str, str]:
    """Ordered {name shown to the node: name on disk}."""
    names = natsorted(os.listdir(path))
    return node_file_aliases(names) if opaque else {n: n for n in names}


def _list_response(clip, dirs: list[str], opaque: bool) -> dict:
    directory, path = _find_pass_dir(clip, dirs)
    if path is None:
        return {"directory": None, "files": []}
    return {"directory": directory, "files": list(_pass_listing(path, opaque))}


def _bundle_response(clip, pass_name: str, dirs: list[str], start: int, end: int, opaque: bool):
    directory, target_dir = _find_pass_dir(clip, dirs)
    if target_dir is None:
        raise HTTPException(status_code=404, detail=f"No files for pass {pass_name}")

    listing = _pass_listing(target_dir, opaque)
    names = inclusive_frame_slice(list(listing), (start, end) if end >= 0 else None)

    def anonymize(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        return info

    # Opaque mode follows symlinks, so a link target (a real path) is never sent.
    tar_filter = anonymize if opaque else None
    entries: list[tuple[str, str]] = []
    tar_bytes = 0
    with tarfile.open(fileobj=io.BytesIO(), mode="w|", dereference=opaque) as sizer:
        for name in names:
            fpath = os.path.join(target_dir, listing[name])
            if not os.path.isfile(fpath):
                continue
            arcname = os.path.join(directory, name)
            info = sizer.gettarinfo(fpath, arcname=arcname)
            if tar_filter is not None:
                info = tar_filter(info)
            if info is None:
                continue
            tar_bytes += len(info.tobuf(sizer.format, sizer.encoding, sizer.errors))
            if info.isreg():
                tar_bytes += ((info.size + tarfile.BLOCKSIZE - 1) // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
            entries.append((fpath, arcname))
    tar_bytes += 2 * tarfile.BLOCKSIZE
    remainder = tar_bytes % tarfile.RECORDSIZE
    if remainder:
        tar_bytes += tarfile.RECORDSIZE - remainder

    def generate_tar():
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w|", dereference=opaque) as tar:
            for fpath, arcname in entries:
                tar.add(fpath, arcname=arcname, filter=tar_filter)
                buf.seek(0)
                data = buf.read()
                buf.seek(0)
                buf.truncate()
                if data:
                    yield data
        buf.seek(0)
        remaining = buf.read()
        if remaining:
            yield remaining

    return StreamingResponse(
        generate_tar(),
        media_type="application/x-tar",
        headers={
            "X-Tar-Directory": directory,
            "X-Tar-Count": str(len(names)),
            "X-Tar-Bytes": str(tar_bytes),
        },
    )


def _upload_root(job, clip) -> str:
    """Folder a job's results go under. A check never writes into the clip's own outputs."""
    return verification.result_dir(job) if verification.is_verification(job) else clip.root_path


async def _receive_bundle(node_id: str, root: str, subdir: str, request: Request) -> tuple[int, int, list[str]]:
    """Extract an uploaded tar into *root*'s output dir. Returns (file_count, bytes_received, filenames)."""
    target_dir = os.path.join(root, subdir)
    os.makedirs(target_dir, exist_ok=True)

    # Stream the request body to a temp file to avoid holding the entire tar in memory.
    import tempfile as _tempfile

    _MAX_TAR_MEMBER = 500 * 1024 * 1024  # 500MB per extracted file

    count = 0
    saved_names: list[str] = []
    is_gzip = request.headers.get("Content-Encoding", "").strip().lower() == "gzip"
    try:
        with _tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024) as tmp:
            total_bytes = 0
            async for chunk in request.stream():
                total_bytes += len(chunk)
                if total_bytes > _MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Upload exceeds maximum size")
                tmp.write(chunk)
            tmp.seek(0)

            # Decompress gzip if node sent compressed bundle
            if is_gzip:
                import gzip as _gzip

                decompressed = _tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
                with _gzip.open(tmp, "rb") as gz:
                    while True:
                        block = gz.read(8 * 1024 * 1024)
                        if not block:
                            break
                        decompressed.write(block)
                decompressed.seek(0)
                tmp = decompressed

            with tarfile.open(fileobj=tmp, mode="r|") as tar:
                for member in tar:
                    if member.isfile():
                        if member.size > _MAX_TAR_MEMBER:
                            logger.warning(f"Skipping oversized tar member: {member.name} ({member.size} bytes)")
                            continue
                        fname = os.path.basename(member.name)
                        dest = safe_join(target_dir, fname)
                        extracted = tar.extractfile(member)
                        if extracted:
                            data = extracted.read()
                            with open(dest, "wb") as f:
                                f.write(data)
                            if data:
                                count += 1
                                saved_names.append(fname)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"Invalid tar upload from node {node_id}: {e}")
        raise HTTPException(status_code=400, detail="Invalid tar stream") from e

    return count, total_bytes, saved_names


async def _receive_file(root: str, subdir: str, filename: str, file: UploadFile) -> int:
    """Save one uploaded result file. Returns bytes received."""
    target_dir = os.path.join(root, subdir)
    os.makedirs(target_dir, exist_ok=True)

    fpath = safe_join(target_dir, filename)
    try:
        total_bytes = 0
        with open(fpath, "wb") as f:
            while chunk := await file.read(8 * 1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > _MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Upload exceeds maximum size")
                f.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to save file") from e
    return total_bytes


def _send_upload_progress(job_id: str, clip_name: str, pass_name: str, total_bytes: int, count: int) -> None:
    """Broadcast upload progress for a pass (CRKY-96)."""
    job = get_queue().find_job_by_id(job_id)
    if job and verification.is_verification(job):
        verification.discard_unsampled(job)
        return
    oid = job.org_id if job else None
    manager.send_upload_progress(job_id, clip_name, pass_name, total_bytes, count, org_id=oid)


# --- Job-keyed file routes ---


@router.get("/{node_id}/jobs/{job_id}/files/{pass_name}")
def list_job_files(node_id: str, job_id: str, pass_name: str, request: Request):
    """List input files of a claimed job's clip, under opaque names."""
    _check_node_identity(request, node_id)
    dirs = _pass_dirs(pass_name)
    _job, clip = _job_keyed_clip(node_id, job_id)
    return _list_response(clip, dirs, opaque=True)


@router.get("/{node_id}/jobs/{job_id}/files/{pass_name}/bundle")
def download_job_bundle(
    node_id: str,
    job_id: str,
    pass_name: str,
    request: Request,
    start: int = Query(0),
    end: int = Query(-1),
):
    """Download a claimed job's input pass as a tar stream."""
    _check_node_identity(request, node_id)
    dirs = _pass_dirs(pass_name)
    _job, clip = _job_keyed_clip(node_id, job_id)
    return _bundle_response(clip, pass_name, dirs, start, end, opaque=True)


@router.get("/{node_id}/jobs/{job_id}/files/{pass_name}/{filename}")
def download_job_file(node_id: str, job_id: str, pass_name: str, filename: str, request: Request):
    """Download one input file of a claimed job by its opaque name."""
    _check_node_identity(request, node_id)
    dirs = _pass_dirs(pass_name)
    _job, clip = _job_keyed_clip(node_id, job_id)
    _directory, path = _find_pass_dir(clip, dirs)
    real_name = _pass_listing(path, opaque=True).get(filename) if path else None
    if real_name is not None:
        fpath = safe_join(path, real_name)
        if os.path.isfile(fpath):
            return FileResponse(fpath)
    raise HTTPException(status_code=404, detail="File not found")


@router.post("/{node_id}/jobs/{job_id}/files/{pass_name}/bundle")
async def upload_job_bundle(node_id: str, job_id: str, pass_name: str, request: Request):
    """Upload a claimed job's result files as a tar stream."""
    _check_node_identity(request, node_id)
    subdir = _output_subdir(pass_name)
    job, clip = _job_keyed_clip(node_id, job_id)
    count, total_bytes, saved_names = await _receive_bundle(node_id, _upload_root(job, clip), subdir, request)
    if saved_names:
        _record_uploaded_frames(job, pass_name, saved_names)
    if count > 0:
        _send_upload_progress(job_id, job.clip_name, pass_name, total_bytes, count)
    return {"status": "ok", "count": count}


@router.post("/{node_id}/jobs/{job_id}/files/{pass_name}/{filename}")
async def upload_job_file(node_id: str, job_id: str, pass_name: str, filename: str, file: UploadFile, request: Request):
    """Upload one result file of a claimed job."""
    _check_node_identity(request, node_id)
    subdir = _output_subdir(pass_name)
    job, clip = _job_keyed_clip(node_id, job_id)
    total_bytes = await _receive_file(_upload_root(job, clip), subdir, filename, file)
    if total_bytes > 0:
        _record_uploaded_frames(job, pass_name, [filename])
    _send_upload_progress(job_id, job.clip_name, pass_name, total_bytes, 1)
    return {"status": "ok"}


# --- Clip-name file routes (agents without the opaque capability) ---


@router.get("/{node_id}/files/{clip_name}/{pass_name}")
def list_clip_files(node_id: str, clip_name: str, pass_name: str, request: Request, job_id: str | None = Query(None)):
    """List files available for download for a specific clip pass."""
    _check_node_identity(request, node_id)
    dirs = _pass_dirs(pass_name)
    _job, clip = _claimed_job_clip(node_id, clip_name, job_id)
    return _list_response(clip, dirs, opaque=False)


@router.get("/{node_id}/files/{clip_name}/{pass_name}/bundle")
def download_clip_bundle(
    node_id: str,
    clip_name: str,
    pass_name: str,
    request: Request,
    start: int = Query(0),
    end: int = Query(-1),
    job_id: str | None = Query(None),
):
    """Download multiple files as a tar stream. Much faster than one-per-file."""
    _check_node_identity(request, node_id)
    dirs = _pass_dirs(pass_name)
    _job, clip = _claimed_job_clip(node_id, clip_name, job_id)
    return _bundle_response(clip, pass_name, dirs, start, end, opaque=False)


@router.get("/{node_id}/files/{clip_name}/{pass_name}/{filename}")
def download_clip_file(
    node_id: str, clip_name: str, pass_name: str, filename: str, request: Request, job_id: str | None = Query(None)
):
    """Download a single file from a clip pass. Used by nodes without shared storage."""
    _check_node_identity(request, node_id)
    dirs = _pass_dirs(pass_name)
    _job, clip = _claimed_job_clip(node_id, clip_name, job_id)

    for d in dirs:
        fpath = safe_join(clip.root_path, d, filename)
        if os.path.isfile(fpath):
            return FileResponse(fpath)

    raise HTTPException(status_code=404, detail=f"File not found: {filename}")


@router.post("/{node_id}/files/{clip_name}/{pass_name}/bundle")
async def upload_result_bundle(
    node_id: str, clip_name: str, pass_name: str, request: Request, job_id: str | None = Query(None)
):
    """Upload multiple result files as a tar stream. Much faster than one-per-file."""
    _check_node_identity(request, node_id)
    subdir = _output_subdir(pass_name)
    job, clip = _claimed_job_clip(node_id, clip_name, job_id)
    count, total_bytes, saved_names = await _receive_bundle(node_id, _upload_root(job, clip), subdir, request)
    if saved_names:
        _record_uploaded_frames(job, pass_name, saved_names)
    if job_id and count > 0:
        _send_upload_progress(job_id, clip_name, pass_name, total_bytes, count)
    return {"status": "ok", "count": count}


@router.post("/{node_id}/files/{clip_name}/{pass_name}/{filename}")
async def upload_result_file(
    node_id: str,
    clip_name: str,
    pass_name: str,
    filename: str,
    file: UploadFile,
    request: Request,
    job_id: str | None = Query(None),
):
    """Upload a result file from a node. Used by nodes without shared storage."""
    _check_node_identity(request, node_id)
    subdir = _output_subdir(pass_name)
    job, clip = _claimed_job_clip(node_id, clip_name, job_id)
    total_bytes = await _receive_file(_upload_root(job, clip), subdir, filename, file)
    if total_bytes > 0:
        _record_uploaded_frames(job, pass_name, [filename])
    if job_id:
        _send_upload_progress(job_id, clip_name, pass_name, total_bytes, 1)
    return {"status": "ok"}
