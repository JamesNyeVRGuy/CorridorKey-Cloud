"""Job submission, listing, and cancellation endpoints."""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from backend.job_queue import OWN_NODES_ONLY, GPUJob, JobType

from ..auth import get_current_user
from ..credit_guard import (
    check_credit_balance,
    check_credit_balance_by_org,
    estimate_wall_clock_seconds,
    job_price,
    job_price_for_job,
    owner_credit_lock,
    restrict_to_own_nodes,
)
from ..deps import get_node_state, get_queue, get_service
from ..replica_liveness import is_local_claimer
from ..schemas import (
    EngineChoice,
    ExtractJobRequest,
    GVMJobRequest,
    InferenceJobRequest,
    InferenceParamsSchema,
    JobBatchResponse,
    JobListResponse,
    JobSchema,
    OutputConfigSchema,
    PipelineJobRequest,
    VideoMaMaJobRequest,
)
from ..tier_guard import require_admin, require_member

logger = logging.getLogger(__name__)

# Max shards created by auto-sharding (when num_shards=0 / pipeline chaining).
# Explicit num_shards requests from users are still capped at 64 by the Pydantic field.

router = APIRouter(prefix="/api/jobs", tags=["jobs"], dependencies=[Depends(require_member)])


def _resolve_preset(preset_id: str | None, request: Request) -> tuple[InferenceParamsSchema, OutputConfigSchema] | None:
    if not preset_id:
        return None
    from ..org_isolation import resolve_org_id
    from ..presets import get_preset

    preset = get_preset(preset_id, resolve_org_id(request))
    if not preset:
        raise HTTPException(status_code=404, detail=f"Preset '{preset_id}' not found")
    return preset.params, preset.output_config


def _check_maintenance() -> None:
    """Reject job submissions during maintenance mode."""
    from .admin import is_maintenance_active

    if is_maintenance_active():
        raise HTTPException(status_code=503, detail="Server is in maintenance mode. Please try again later.")


def _maybe_set_waiting_for_vram(job: GPUJob) -> None:
    """Tag a job when connected nodes exist but none has enough VRAM to run it."""
    if job.min_vram_gb <= 0 or job.error_message:
        return
    if job.job_type in (JobType.VIDEO_EXTRACT, JobType.VIDEO_STITCH):
        return
    from backend.job_queue import _WAITING_ENGINE_PREFIX
    from backend.vram import vram_meets_requirement

    nodes = [
        n
        for n in get_node_state().list_nodes()
        if n.can_accept_jobs
        and n.version_ok
        and n.accepts_job_type(job.job_type.value)
        and (not job.org_id or n.visibility == "shared" or n.org_id == job.org_id)
    ]
    if not nodes:
        return
    from ..worker import get_local_gpu_enabled, local_gpu_capable

    if get_local_gpu_enabled() and local_gpu_capable()[0]:
        return
    for node in nodes:
        positive = [g.vram_total_gb for g in node.gpus if g.vram_total_gb > 0]
        max_vram = max(positive) if positive else node.vram_total_gb
        if max_vram <= 0 or vram_meets_requirement(max_vram, job.min_vram_gb):
            return
    job.error_message = f"{_WAITING_ENGINE_PREFIX}at least {job.min_vram_gb:g} GB VRAM"


def _stamp_job(
    job: GPUJob,
    request: Request | None,
    estimated_seconds: float = 0,
    frame_count: int = 0,
    clip=None,
) -> GPUJob:
    """Set VRAM requirement, submitted_by, and org_id from the authenticated user (CRKY-66).

    Also checks tier limits and GPU credit balance before allowing submission.
    """
    from .clips import set_job_min_vram

    set_job_min_vram(job, clip)
    if request is None:
        _maybe_set_waiting_for_vram(job)
        return job
    # Check tier limits (frame count + concurrent jobs) — CRKY-114
    from ..tier_limits import check_tier_limits

    check_tier_limits(request, frame_count=frame_count)
    # Check credit balance with projected cost (CRKY-37)
    from ..org_isolation import resolve_org_id

    if not job.params.get(OWN_NODES_ONLY):
        try:
            check_credit_balance(request, estimated_seconds=estimated_seconds)
        except HTTPException as exc:
            if exc.status_code != 402 or not restrict_to_own_nodes(job, resolve_org_id(request)):
                raise
    user = get_current_user(request)
    if user:
        job.submitted_by = user.user_id
        # Same org rules as resolve_clips_dir, so the job's org is the one whose
        # clips folder the clip was found in.
        job.org_id = resolve_org_id(request)
    _maybe_set_waiting_for_vram(job)
    return job


def _submit_jobs(jobs: list[GPUJob], request: Request) -> list[GPUJob]:
    """Stamp and submit a list of jobs to the queue."""
    queue = get_queue()
    for job in jobs:
        _stamp_job(job, request)
        queue.submit(job)
    return jobs


def _stamp_or_leave_out(job: GPUJob, request: Request, left_out: list[dict], **stamp_kwargs) -> bool:
    """Stamp a job of a batch; a clip there are no credits for is left out instead of failing the batch."""
    try:
        _stamp_job(job, request, **stamp_kwargs)
    except HTTPException as exc:
        if exc.status_code != 402:
            raise
        left_out.append({"clip_name": job.clip_name, "reason": str(exc.detail)})
        return False
    return True


def _batch_result(queued: list[JobSchema], left_out: list[dict], nothing_queued: str) -> dict:
    if queued:
        return {"queued": queued, "left_out": left_out}
    if left_out:
        raise HTTPException(status_code=402, detail=left_out[0]["reason"])
    raise HTTPException(status_code=409, detail=nothing_queued)


def _job_to_schema(job: GPUJob, is_admin: bool = False) -> JobSchema:
    # Resolve node ID to display name
    claimed = job.claimed_by
    if is_local_claimer(claimed):
        claimed = "local"
    elif claimed:
        node = get_node_state().get_node(claimed)
        claimed = node.name if node else claimed

    # Compute duration and fps
    duration = 0.0
    fps = 0.0
    if job.started_at > 0:
        import time

        end = job.completed_at if job.completed_at > job.started_at else time.time()
        duration = round(end - job.started_at, 1)
        if job.current_frame > 0 and duration > 0:
            fps = round(job.current_frame / duration, 2)

    return JobSchema(
        id=job.id,
        job_type=job.job_type.value,
        clip_name=job.clip_name,
        status=job.status.value,
        current_frame=job.current_frame,
        total_frames=job.total_frames,
        phase=job.phase,
        phase_current=job.phase_current,
        phase_total=job.phase_total,
        error_message=job.error_message,
        claimed_by=claimed,
        started_at=job.started_at,
        completed_at=job.completed_at,
        duration_seconds=duration,
        fps=fps,
        priority=job.priority,
        shard_group=job.shard_group,
        shard_index=job.shard_index,
        shard_total=job.shard_total,
        org_id=job.org_id if is_admin else None,
        submitted_by=job.submitted_by if is_admin else None,
    )


@router.get("/estimate", summary="Estimate GPU cost")
def estimate_job_cost(job_type: str = "inference", frame_count: int = 0, num_shards: int = 1):
    """Price a job at the fixed per-frame rate and estimate wall-clock time from history."""
    from ..credit_guard import _DEFAULT_SPF

    if job_type not in _DEFAULT_SPF:
        raise HTTPException(status_code=400, detail=f"Unknown job type: {job_type}")

    price_seconds = job_price(job_type, frame_count)
    wall_seconds = estimate_wall_clock_seconds(job_type, frame_count)
    avg_spf = wall_seconds / max(1, frame_count)
    wall_clock = wall_seconds / max(1, num_shards)

    return {
        "job_type": job_type,
        "frame_count": frame_count,
        "num_shards": num_shards,
        "avg_seconds_per_frame": round(avg_spf, 3),
        "estimated_gpu_seconds": round(price_seconds, 1),
        "estimated_gpu_minutes": round(price_seconds / 60, 1),
        "estimated_wall_clock_seconds": round(wall_clock, 1),
    }


@router.get("", response_model=JobListResponse, summary="List all jobs")
def list_jobs(request: Request):
    """Return running, queued, and completed jobs filtered by the user's org membership."""
    queue = get_queue()
    user = get_current_user(request)

    # Look up user's org_ids from org store (JWT org_ids may be empty)
    user_org_ids: set[str] = set()
    if user and not user.is_admin:
        from ..orgs import get_org_store

        user_org_ids = {o.org_id for o in get_org_store().list_user_orgs(user.user_id)}

    def _visible(job):
        """Filter jobs by org — admins see all, members see their org's jobs only."""
        if not user or user.is_admin:
            return True
        if not job.org_id:
            return False  # Jobs without an org are hidden from non-admins
        return job.org_id in user_org_ids

    admin = user.is_admin if user else False
    running = [j for j in queue.running_jobs if _visible(j)]
    queued = [j for j in queue.queue_snapshot if _visible(j)]
    history = [j for j in queue.history_snapshot if _visible(j)]

    # Compute queue wait estimates
    import time as _time

    # Average job duration from recent history
    recent = [
        j
        for j in history
        if j.status.value == "completed"
        and j.started_at > 0
        and j.completed_at > j.started_at
        and j.completed_at > _time.time() - 7200
    ]
    avg_duration = (sum(j.completed_at - j.started_at for j in recent) / len(recent)) if recent else 300.0

    # Available GPU slots (running jobs = occupied slots)
    gpu_slots = max(1, len(running) + len(_get_available_gpus("inference")))

    queued_schemas = []
    for i, j in enumerate(queued):
        schema = _job_to_schema(j, is_admin=admin)
        schema.queue_position = i + 1
        # Estimate: (position / gpu_slots) * avg_duration
        schema.estimated_wait_seconds = round(((i + 1) / gpu_slots) * avg_duration, 0)
        queued_schemas.append(schema)

    return JobListResponse(
        current=_job_to_schema(running[0], is_admin=admin) if running else None,
        running=[_job_to_schema(j, is_admin=admin) for j in running],
        queued=queued_schemas,
        history=[_job_to_schema(j, is_admin=admin) for j in reversed(history)],
    )


def _require_clip_with_frames(clip, clip_name: str) -> int:
    if clip is None:
        raise HTTPException(status_code=404, detail=f"Clip '{clip_name}' not found")
    frame_count = int(clip.input_asset.frame_count or 0) if clip.input_asset else 0
    if frame_count <= 0:
        raise HTTPException(status_code=422, detail=f"Clip '{clip_name}' has no frames")
    return frame_count


def _submit_lock(request: Request):
    from ..auth import AUTH_ENABLED
    from ..org_isolation import resolve_org_id

    if not AUTH_ENABLED:
        return owner_credit_lock(None)
    user = get_current_user(request)
    if not user:
        return owner_credit_lock(None)
    return owner_credit_lock(resolve_org_id(request))


@router.post("/inference", response_model=JobBatchResponse, summary="Submit inference job")
def submit_inference(req: InferenceJobRequest, request: Request):
    """Submit CorridorKey inference for one or more clips. Requires alpha hints to be ready."""
    _check_maintenance()
    from ..org_isolation import resolve_clips_dir

    resolved = _resolve_preset(req.preset_id, request)
    params = resolved[0] if resolved else req.params
    output_config = resolved[1] if resolved else req.output_config
    if req.frame_range is not None:
        raise HTTPException(
            status_code=422,
            detail="v2 does not support frame_range here; use params.frame_start and params.frame_end",
        )
    queue = get_queue()
    service = get_service()
    clips = service.scan_clips(resolve_clips_dir(request))
    clip_map = {c.name: c for c in clips}

    prepared = []
    for clip_name in req.clip_names:
        clip = clip_map.get(clip_name)
        frame_count = _require_clip_with_frames(clip, clip_name)
        _validate_linear_source(params, clip)
        frame_range = _validated_frame_range(params, frame_count)
        _validate_alpha_hint_for_clip(clip_name, clip.root_path, params, frame_count, frame_range)
        selected_frames = _selected_count(frame_count, frame_range)
        est = job_price("inference", selected_frames)

        job = GPUJob(
            job_type=JobType.INFERENCE,
            clip_name=clip_name,
            billable_frames=selected_frames,
            params={
                "inference_params": _inference_params_dict(params, req.engine),
                "output_config": output_config.model_dump(),
                "frame_range": list(frame_range) if frame_range else None,
                "_clip_frame_count": frame_count,
            },
        )
        prepared.append((job, est, selected_frames, clip))

    submitted = []
    left_out = []
    with _submit_lock(request):
        for job, est, selected_frames, clip in prepared:
            if not _stamp_or_leave_out(
                job, request, left_out, estimated_seconds=est, frame_count=selected_frames, clip=clip
            ):
                continue
            if queue.submit(job):
                submitted.append(_job_to_schema(job))
    return _batch_result(submitted, left_out, "All jobs rejected (duplicates)")


def _inference_params_dict(params: InferenceParamsSchema, engine: str | None) -> dict:
    """Serialize inference params while ignoring the legacy engine override."""
    d = params.model_dump()
    d.pop("engine", None)
    return d


def _validated_frame_range(params: InferenceParamsSchema, frame_count: int) -> tuple[int, int] | None:
    start, end = params.frame_start, params.frame_end
    if start is None and end is None:
        return None
    start = 0 if start is None else start
    end = frame_count - 1 if end is None else end
    if frame_count <= 0 or start > end or end >= frame_count:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid frame range {start}..{end} for clip with {frame_count} frames",
        )
    return start, end


def _validate_alpha_hint_for_clip(
    clip_name: str, clip_root: str, params: InferenceParamsSchema, frame_count: int, frame_range
):
    alpha = params.alpha_hint
    if not alpha or not alpha.enabled:
        return
    from .clips import _alpha_info

    info = _alpha_info(clip_root)
    if not info.present:
        raise HTTPException(422, f"Clip '{clip_name}' has alpha hint enabled but no uploaded hint")
    start = frame_range[0] if frame_range else 0
    if info.kind == "image" and alpha.reference_frame != start:
        raise HTTPException(422, f"Single-image alpha hints must reference the first processed frame ({start})")
    if info.kind == "sequence" and info.frames not in {
        frame_count,
        (frame_range[1] - start + 1) if frame_range else frame_count,
    }:
        raise HTTPException(422, "Alpha hint sequence frame count must match the clip or selected frame range")


def _validate_linear_source(params: InferenceParamsSchema, clip) -> None:
    if not params.input_is_linear or not clip.input_asset:
        return
    asset = clip.input_asset
    if asset.asset_type == "video":
        raise HTTPException(
            status_code=422,
            detail="Linear controls require a linear EXR frame sequence; video input is display-coded",
        )
    frame_files = asset.get_frame_files() if hasattr(asset, "get_frame_files") else []
    if frame_files and any(Path(filename).suffix.lower() != ".exr" for filename in frame_files):
        raise HTTPException(
            status_code=422,
            detail="Linear controls require a linear EXR frame sequence; PNG and JPEG frames are display-coded",
        )


def _selected_count(frame_count: int, frame_range: tuple[int, int] | None) -> int:
    return frame_count if frame_range is None else frame_range[1] - frame_range[0] + 1


class ShardedInferenceRequest(BaseModel):
    clip_names: list[str] = Field(max_length=100)
    params: InferenceParamsSchema = InferenceParamsSchema()
    engine: EngineChoice | None = None
    output_config: OutputConfigSchema = OutputConfigSchema()
    num_shards: int = Field(0, ge=0, le=64)
    min_shard_size: int = Field(50, ge=1)


@router.post("/inference/sharded", response_model=list[JobSchema])
def submit_sharded_inference(req: ShardedInferenceRequest, request: Request):
    """Legacy endpoint; v2 submits one whole-clip inference job per clip."""
    _check_maintenance()
    queue = get_queue()
    service = get_service()
    submitted = []

    from ..org_isolation import resolve_clips_dir

    clips = service.scan_clips(resolve_clips_dir(request))
    clip_map = {c.name: c for c in clips}

    prepared = []
    for clip_name in req.clip_names:
        clip = clip_map.get(clip_name)
        if clip is None:
            continue

        frame_count = clip.input_asset.frame_count if clip.input_asset else 0
        if frame_count == 0:
            continue
        _validate_linear_source(req.params, clip)
        frame_range = _validated_frame_range(req.params, frame_count)
        if req.params.alpha_hint and req.params.alpha_hint.enabled:
            _validate_alpha_hint_for_clip(clip_name, clip.root_path, req.params, frame_count, frame_range)

        selected_frames = _selected_count(frame_count, frame_range)
        est = job_price("inference", selected_frames)
        job = GPUJob(
            job_type=JobType.INFERENCE,
            clip_name=clip_name,
            billable_frames=selected_frames,
            params={
                "inference_params": _inference_params_dict(req.params, req.engine),
                "output_config": req.output_config.model_dump(),
                "frame_range": list(frame_range) if frame_range else None,
                "_clip_frame_count": frame_count,
            },
        )
        prepared.append((job, est, selected_frames, clip))

    with _submit_lock(request):
        for job, est, selected_frames, clip in prepared:
            _stamp_job(job, request, estimated_seconds=est, frame_count=selected_frames, clip=clip)
            if queue.submit(job):
                submitted.append(_job_to_schema(job))

    if not submitted:
        raise HTTPException(status_code=409, detail="No jobs submitted")
    return submitted


@router.get("/shard-group/{group_id}")
def get_shard_group_progress(group_id: str, request: Request):
    """Get combined progress for all shards in a group."""
    queue = get_queue()
    # Verify the requesting user owns at least one shard in the group
    _check_shard_group_ownership(queue, group_id, request)
    return queue.shard_group_progress(group_id)


@router.delete("/shard-group/{group_id}")
def cancel_shard_group(group_id: str, request: Request):
    """Cancel all shards in a group. Only the submitter or platform admin."""
    queue = get_queue()
    _check_shard_group_ownership(queue, group_id, request)
    count = queue.cancel_shard_group(group_id)
    return {"status": "cancelled", "shard_group": group_id, "cancelled": count}


@router.post("/shard-group/{group_id}/retry")
def retry_shard_group(group_id: str, request: Request):
    """Re-submit failed shards from a group. Only the submitter or platform admin."""
    queue = get_queue()
    _check_shard_group_ownership(queue, group_id, request)
    all_jobs = list(queue.queue_snapshot) + queue.running_jobs + list(queue.history_snapshot)
    group_org_id = next((j.org_id for j in all_jobs if j.shard_group == group_id and j.org_id), None)
    if group_org_id:
        from ..orgs import get_org_store

        if get_org_store().get_org(group_org_id) is None:
            raise HTTPException(status_code=404, detail="Organization not found")
    with owner_credit_lock(group_org_id) if group_org_id else _submit_lock(request):
        failed_shards = [j for j in queue.history_snapshot if j.shard_group == group_id and j.status.value == "failed"]
        retry_price = sum(
            job_price_for_job(j, status="queued") for j in failed_shards if not j.params.get(OWN_NODES_ONLY)
        )
        if group_org_id:
            from ..auth import AUTH_ENABLED

            user = get_current_user(request)
            own_only = bool(failed_shards) and all(j.params.get(OWN_NODES_ONLY) for j in failed_shards)
            if AUTH_ENABLED and not own_only and (not user or not user.is_admin):
                try:
                    check_credit_balance_by_org(group_org_id, retry_price)
                except ValueError as e:
                    raise HTTPException(status_code=402, detail=str(e)) from None
        else:
            check_credit_balance(request, estimated_seconds=retry_price)
        new_jobs = queue.retry_failed_shards(group_id)
    return {
        "status": "retried",
        "shard_group": group_id,
        "resubmitted": len(new_jobs),
        "jobs": [_job_to_schema(j) for j in new_jobs],
    }


def _get_available_gpus(job_type: str, org_id: str | None = None) -> list[str]:
    """Get list of GPU model names for available workers (local + remote nodes).

    When org_id is provided, only counts nodes visible to that org
    (shared nodes + private nodes belonging to that org).
    """
    from ..worker import get_local_gpu_enabled, local_gpu_capable

    gpu_names: list[str] = []

    if get_local_gpu_enabled() and local_gpu_capable()[0]:
        try:
            import torch

            if torch.cuda.is_available():
                gpu_names.append(torch.cuda.get_device_name(0))
        except Exception:
            pass

    online_nodes = [
        n
        for n in get_node_state().list_nodes()
        if n.can_accept_jobs
        and n.accepts_job_type(job_type)
        and n.status != "busy"
        and (not org_id or n.visibility == "shared" or n.org_id == org_id)
    ]
    for node in online_nodes:
        if node.gpus:
            for g in node.gpus:
                if g.status != "busy":
                    gpu_names.append(g.name or "unknown")
        else:
            gpu_names.append(node.gpu_name or "unknown")

    return gpu_names


@router.post("/gvm", response_model=list[JobSchema], summary="Submit GVM alpha generation")
def submit_gvm(req: GVMJobRequest, request: Request):
    """Generate alpha hints using Generative Video Matting."""
    _check_maintenance()
    queue = get_queue()
    service = get_service()
    submitted = []

    from ..org_isolation import resolve_clips_dir

    clips = service.scan_clips(resolve_clips_dir(request))
    clip_map = {c.name: c for c in clips}

    prepared = []
    for clip_name in req.clip_names:
        clip = clip_map.get(clip_name)
        frame_count = _require_clip_with_frames(clip, clip_name)
        est = job_price("gvm_alpha", frame_count)
        job = GPUJob(
            job_type=JobType.GVM_ALPHA,
            clip_name=clip_name,
            billable_frames=frame_count,
            params={"_clip_frame_count": frame_count},
        )
        prepared.append((job, est, frame_count, clip))

    with _submit_lock(request):
        for job, est, frame_count, clip in prepared:
            _stamp_job(job, request, estimated_seconds=est, frame_count=frame_count, clip=clip)
            if queue.submit(job):
                submitted.append(_job_to_schema(job))

    if not submitted:
        raise HTTPException(status_code=409, detail="All jobs rejected (duplicates)")
    return submitted


@router.post("/videomama", response_model=list[JobSchema], summary="Submit VideoMaMa alpha generation")
def submit_videomama(req: VideoMaMaJobRequest, request: Request):
    """Generate alpha hints using VideoMaMa mask-driven matting for one or more clips."""
    _check_maintenance()
    from ..org_isolation import resolve_clips_dir

    queue = get_queue()
    service = get_service()
    clips = service.scan_clips(resolve_clips_dir(request))
    clip_map = {c.name: c for c in clips}

    prepared = []
    for clip_name in req.clip_names:
        clip = clip_map.get(clip_name)
        frame_count = _require_clip_with_frames(clip, clip_name)
        est = job_price("videomama_alpha", frame_count)

        job = GPUJob(
            job_type=JobType.VIDEOMAMA_ALPHA,
            clip_name=clip_name,
            billable_frames=frame_count,
            params={"chunk_size": req.chunk_size, "_clip_frame_count": frame_count},
        )
        prepared.append((job, est, frame_count, clip))

    submitted = []
    with _submit_lock(request):
        for job, est, frame_count, clip in prepared:
            _stamp_job(job, request, estimated_seconds=est, frame_count=frame_count, clip=clip)
            if queue.submit(job):
                submitted.append(_job_to_schema(job))
    if not submitted:
        raise HTTPException(status_code=409, detail="All jobs rejected (duplicates)")
    return submitted


@router.post("/pipeline", response_model=JobBatchResponse)
def submit_pipeline(req: PipelineJobRequest, request: Request):
    """Submit the first step of a full pipeline.

    Only queues the NEXT needed step for each clip. When that step
    completes, the worker auto-chains the following step (via the
    pipeline params stored on the job). This ensures each step finishes
    before the next begins.
    """
    _check_maintenance()
    from ..org_isolation import resolve_clips_dir

    resolved = _resolve_preset(req.preset_id, request)
    params = resolved[0] if resolved else req.params
    output_config = resolved[1] if resolved else req.output_config

    queue = get_queue()
    service = get_service()
    clips = service.scan_clips(resolve_clips_dir(request))
    clip_map = {c.name: c for c in clips}

    # Pipeline params stored on each job so the worker can chain the next step
    pipeline_params = {
        "pipeline": True,
        "alpha_method": req.alpha_method,
        "inference_params": _inference_params_dict(params, req.engine),
        "output_config": output_config.model_dump(),
    }
    prepared = []
    for clip_name in req.clip_names:
        clip = clip_map.get(clip_name)
        if not clip:
            continue

        state = clip.state.value
        frame_count = clip.input_asset.frame_count if clip.input_asset else 0
        _validate_linear_source(params, clip)
        frame_range = None if state == "EXTRACTING" else _validated_frame_range(params, frame_count)
        if params.alpha_hint and params.alpha_hint.enabled:
            _validate_alpha_hint_for_clip(clip_name, clip.root_path, params, frame_count, frame_range)
        selected_frames = _selected_count(frame_count, frame_range)
        clip_pipeline_params = {**pipeline_params, "frame_range": list(frame_range) if frame_range else None}

        if state == "EXTRACTING":
            clip_pipeline_params["_estimated_billable_frames"] = selected_frames
            jobs = [
                GPUJob(
                    job_type=JobType.VIDEO_EXTRACT,
                    clip_name=clip_name,
                    billable_frames=0,
                    params=clip_pipeline_params,
                )
            ]
        elif state in ("RAW", "MASKED", "READY", "COMPLETE"):
            clip_pipeline_params["_clip_frame_count"] = frame_count
            jobs = [
                GPUJob(
                    job_type=JobType.INFERENCE,
                    clip_name=clip_name,
                    billable_frames=selected_frames,
                    params=clip_pipeline_params,
                )
            ]
        else:
            continue

        # Check the GPU step price once for this clip's pipeline.
        step_price = job_price("inference", selected_frames)
        prepared.append((jobs, step_price, selected_frames, clip))

    submitted = []
    left_out = []
    with _submit_lock(request):
        for jobs, step_price, selected_frames, clip in prepared:
            est = step_price
            for job in jobs:
                if not _stamp_or_leave_out(
                    job,
                    request,
                    left_out,
                    estimated_seconds=est,
                    frame_count=selected_frames,
                    clip=clip,
                ):
                    continue
                est = 0  # only charge once for the whole pipeline
                if queue.submit(job):
                    submitted.append(_job_to_schema(job))

    return _batch_result(submitted, left_out, "No jobs submitted (clips may already be complete or duplicates)")


@router.post("/extract", response_model=JobBatchResponse, summary="Submit frame extraction")
def submit_extract(req: ExtractJobRequest, request: Request):
    """Extract frames from video source files for one or more clips."""
    _check_maintenance()
    queue = get_queue()
    submitted = []
    left_out = []
    for clip_name in req.clip_names:
        job = GPUJob(job_type=JobType.VIDEO_EXTRACT, clip_name=clip_name, billable_frames=0)
        if not _stamp_or_leave_out(job, request, left_out):
            continue
        if queue.submit(job):
            submitted.append(_job_to_schema(job))
    return _batch_result(submitted, left_out, "All jobs rejected (duplicates)")


def _check_job_ownership(job: GPUJob, request: Request) -> None:
    """Verify the requesting user owns the job or is a platform admin (CRKY-66)."""
    user = get_current_user(request)
    if not user:
        return  # Auth disabled
    if user.is_admin:
        return  # Platform admins bypass
    # Deny by default — user must be the submitter
    if not job.submitted_by or job.submitted_by != user.user_id:
        raise HTTPException(status_code=403, detail="You can only manage your own jobs")


def _check_shard_group_ownership(queue, group_id: str, request: Request) -> None:
    """Verify the requesting user owns the shard group or is a platform admin."""
    user = get_current_user(request)
    if not user:
        return  # Auth disabled
    if user.is_admin:
        return
    all_jobs = list(queue.queue_snapshot) + queue.running_jobs + list(queue.history_snapshot)
    group_jobs = [j for j in all_jobs if j.shard_group == group_id]
    if not group_jobs:
        raise HTTPException(status_code=404, detail="Shard group not found")
    # Deny if ANY shard in the group belongs to another user
    for j in group_jobs:
        if not j.submitted_by or j.submitted_by != user.user_id:
            raise HTTPException(status_code=403, detail="You can only manage your own shard groups")


@router.delete("/{job_id}", summary="Cancel a job")
def cancel_job(job_id: str, request: Request):
    """Cancel a running or queued job. Only the submitter or platform admin can cancel."""
    queue = get_queue()
    job = queue.find_job_by_id(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    _check_job_ownership(job, request)
    queue.cancel_job(job)
    return {"status": "cancelled", "job_id": job_id}


@router.post("/{job_id}/move")
def move_job(job_id: str, position: int, request: Request):
    """Move a queued job to a specific position (0 = front of queue)."""
    queue = get_queue()
    job = queue.find_job_by_id(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found in queue")
    _check_job_ownership(job, request)
    if not queue.move_job(job_id, position):
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found in queue")
    return {"status": "moved", "job_id": job_id, "position": position}


@router.post("/{job_id}/priority")
def set_job_priority(job_id: str, priority: int, request: Request):
    """Set priority for a queued job. Higher = processed first."""
    queue = get_queue()
    job = queue.find_job_by_id(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    _check_job_ownership(job, request)
    if job.status.value != "queued":
        raise HTTPException(status_code=409, detail="Can only set priority on queued jobs")
    job.priority = priority
    return {"status": "ok", "job_id": job_id, "priority": priority}


@router.get("/{job_id}/log")
def get_job_log(job_id: str, request: Request):
    """Get detailed error/log info for a job. Only the submitter or platform admin."""
    queue = get_queue()
    job = queue.find_job_by_id(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    _check_job_ownership(job, request)
    return {
        "id": job.id,
        "job_type": job.job_type.value,
        "clip_name": job.clip_name,
        "status": job.status.value,
        "error_message": job.error_message,
        "current_frame": job.current_frame,
        "total_frames": job.total_frames,
    }


@router.delete("", summary="Cancel all jobs", dependencies=[Depends(require_admin)])
def cancel_all():
    """Cancel all running and queued jobs. Requires platform_admin."""
    queue = get_queue()
    queue.cancel_all()
    return {"status": "all_cancelled"}
