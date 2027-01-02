"""Upload endpoints — video files, image sequences (zip), and alpha hints."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import zipfile

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile

from backend.frame_numbers import SUPPORTED_FRAMES_TEXT, is_sidecar_file, list_names, unsupported_images
from backend.job_queue import GPUJob, JobType
from backend.project import (
    create_project,
    is_image_file,
    is_video_file,
    sanitize_stem,
    stamp_retention,
)

from .. import media_sandbox
from ..clip_retention import load_retention_context
from ..deps import get_queue, get_service
from ..org_isolation import resolve_clips_dir, resolve_org_id
from ..path_security import child_dir, safe_extract_zip
from ..routes import clips as _clips_mod
from ..storage_quota import check_storage_quota, finish_upload
from ..tier_guard import require_member

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/upload", tags=["upload"], dependencies=[Depends(require_member)])

# Max upload size in bytes. Default 10 GB. Set CK_MAX_UPLOAD_MB to override.
_MAX_UPLOAD_BYTES = int(os.environ.get("CK_MAX_UPLOAD_MB", "10240").strip()) * 1024 * 1024
_CHUNK_SIZE = int(os.environ.get("CK_CHUNK_SIZE_MB", "10").strip()) * 1024 * 1024


async def _save_upload(file: UploadFile, dest: str) -> None:
    """Save an uploaded file to dest with size limit enforcement."""
    total = 0
    with open(dest, "wb") as f:
        while chunk := await file.read(_CHUNK_SIZE):
            total += len(chunk)
            if total > _MAX_UPLOAD_BYTES:
                f.close()
                os.unlink(dest)
                raise HTTPException(
                    status_code=413,
                    detail=f"Upload exceeds maximum size ({_MAX_UPLOAD_BYTES // (1024 * 1024)} MB)",
                )
            f.write(chunk)


def _is_frame(filename: str) -> bool:
    return is_image_file(filename) and not is_sidecar_file(filename)


def _find_frames(extract_dir: str) -> tuple[str, list[str]]:
    """Return the one folder of an extracted ZIP that holds frames, and the frame names."""
    found: dict[str, list[str]] = {}
    for path, dirs, files in os.walk(extract_dir):  # does not follow symlinked folders
        dirs[:] = sorted(d for d in dirs if not is_sidecar_file(d))
        frames = [f for f in files if _is_frame(f) and not os.path.islink(os.path.join(path, f))]
        if frames:
            found[path] = frames
    if not found:
        raise HTTPException(status_code=400, detail=f"No image files found in zip. {SUPPORTED_FRAMES_TEXT}")
    if len(found) > 1:
        names = ["the top folder" if p == extract_dir else os.path.relpath(p, extract_dir) for p in found]
        raise HTTPException(
            status_code=400,
            detail=f"Frames are in more than one folder: {list_names(names, full_paths=True)}. "
            "Put the frames of one clip in one folder.",
        )
    return found.popitem()


def _refuse_unsupported_frames(names: list[str]) -> None:
    """Reject the whole ZIP, before extraction drops the files without notice."""
    bad = unsupported_images(names)
    if bad:
        raise HTTPException(
            status_code=400,
            detail=f"These files can't be keyed: {list_names(bad)}. {SUPPORTED_FRAMES_TEXT}",
        )


def _scan_created_clips(project_dir: str, clip_dirs: list[str]) -> list:
    """Scan *project_dir* and return only the clips created at *clip_dirs*."""
    wanted = {os.path.realpath(p) for p in clip_dirs}
    clips = get_service().scan_clips(project_dir)
    return [c for c in clips if os.path.realpath(c.root_path) in wanted]


@router.post("/video", summary="Upload video file")
async def upload_video(
    file: UploadFile,
    request: Request,
    name: str | None = None,
    auto_extract: bool = True,
    project: str | None = None,
    folder: str | None = None,
):
    """Upload a video file. Adds to existing project if specified, else creates new.

    When `project` is set, the clip is added to that existing project
    (optionally inside `folder`). Otherwise creates a new project.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")

    safe_name = os.path.basename(file.filename)
    if not is_video_file(safe_name):
        ext = os.path.splitext(safe_name)[1]
        raise HTTPException(
            status_code=400,
            detail=f"Not a supported video format (got {ext}). Supported: .mp4, .mov, .avi, .mkv, .mxf, .webm, .m4v",
        )

    check_storage_quota(request)
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = os.path.join(tmpdir, safe_name)
            try:
                await _save_upload(file, tmp_path)
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(status_code=500, detail="Failed to save upload") from e

            # Validate video resolution, framerate, duration against tier limits (CRKY-146)
            if is_video_file(tmp_path):
                try:
                    from ..tier_limits import check_video_limits

                    video_info = media_sandbox.probe_video(tmp_path)
                    check_video_limits(request, video_info)
                except HTTPException:
                    raise
                except Exception:
                    pass  # ffprobe not available — skip validation

            try:
                clips_dir = resolve_clips_dir(request)
                if project:
                    # Add to existing project
                    project_dir = child_dir(clips_dir, project, "Project")
                    if not os.path.isdir(project_dir):
                        raise HTTPException(status_code=404, detail=f"Project '{project}' not found")
                    if folder:
                        child_dir(os.path.join(project_dir, "folders"), folder, "Folder")
                    from backend.project import add_clips_to_project

                    new_clip_dirs = add_clips_to_project(project_dir, [tmp_path], copy_source=True, folder_name=folder)
                else:
                    project_dir = create_project(
                        tmp_path,
                        copy_source=True,
                        display_name=name,
                        root_dir=clips_dir,
                    )
                    from backend.project import get_clip_dirs

                    new_clip_dirs = get_clip_dirs(project_dir)
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(status_code=500, detail="Failed to create project") from e

        # Scan the new clips
        new_clips = _scan_created_clips(project_dir, new_clip_dirs)

        # Auto-submit extraction jobs for any clip with a video source
        extract_jobs = []
        if auto_extract:
            queue = get_queue()
            for clip in new_clips:
                has_video = clip.input_asset and clip.input_asset.asset_type == "video"
                no_frames = not os.path.isdir(os.path.join(clip.root_path, "Frames"))
                logger.info(
                    f"Upload auto-extract check: clip={clip.name} state={clip.state.value} "
                    f"has_video={has_video} no_frames={no_frames}"
                )
                if has_video or clip.state.value == "EXTRACTING":
                    job = GPUJob(job_type=JobType.VIDEO_EXTRACT, clip_name=clip.name)
                    _clips_mod.set_job_min_vram(job, clip)
                    # Stamp with user/org context so the worker finds the clip in the right org dir
                    from ..auth import get_current_user

                    user = get_current_user(request)
                    if user:
                        job.submitted_by = user.user_id
                        job.org_id = resolve_org_id(request)  # the org the file was just saved in
                    if queue.submit(job):
                        extract_jobs.append(job.id)
                        logger.info(f"Auto-queued extraction job {job.id} for '{clip.name}'")

        retention_ctx = load_retention_context(resolve_org_id(request))
        return {
            "status": "ok",
            "clips": [_clips_mod._clip_to_schema(c, retention=retention_ctx.for_clip(c.root_path)) for c in new_clips],
            "extract_jobs": extract_jobs,
        }
    finally:
        finish_upload(request)


@router.post("/frames", summary="Upload image sequence (ZIP)")
async def upload_frames(file: UploadFile, request: Request, name: str | None = None):
    """Upload a zip of image frames to create a new clip.

    The zip should contain image files (PNG, EXR, JPG, etc.) in one
    folder, at any depth. They'll be placed into a new project's
    Frames/ directory.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")

    safe_name = os.path.basename(file.filename)
    if not safe_name.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Expected a .zip file containing image frames")

    check_storage_quota(request)
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, safe_name)
            try:
                await _save_upload(file, zip_path)
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(status_code=500, detail="Failed to save upload") from e

            # Extract zip
            extract_dir = os.path.join(tmpdir, "extracted")
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    _refuse_unsupported_frames(zf.namelist())
                    safe_extract_zip(zf, extract_dir)
            except zipfile.BadZipFile:
                raise HTTPException(status_code=400, detail="Invalid zip file") from None

            frame_dir, image_files = _find_frames(extract_dir)

            # Create project structure manually (create_project expects video)
            from datetime import datetime

            from backend.project import _dedupe_path, write_clip_json, write_project_json

            clip_name = sanitize_stem(name or safe_name)
            timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
            folder_name = f"{timestamp}_{clip_name}"

            root = resolve_clips_dir(request)
            project_dir, _ = _dedupe_path(root, folder_name)
            clips_dir = os.path.join(project_dir, "clips")
            clip_dir, clip_name = _dedupe_path(clips_dir, clip_name)
            frames_dir = os.path.join(clip_dir, "Frames")
            os.makedirs(frames_dir, exist_ok=True)
            stamp_retention(clip_dir)  # before the copy, so a cleanup cannot take a half-uploaded clip

            for fname in sorted(image_files):
                src = os.path.join(frame_dir, fname)
                dst = os.path.join(frames_dir, fname)
                shutil.copy2(src, dst)

            write_clip_json(clip_dir, {"source": {"type": "uploaded_frames", "original_filename": safe_name}})
            write_project_json(
                project_dir,
                {
                    "version": 2,
                    "created": datetime.now().isoformat(),
                    "display_name": clip_name.replace("_", " "),
                    "clips": [clip_name],
                },
            )

        new_clips = _scan_created_clips(project_dir, [clip_dir])

        retention_ctx = load_retention_context(resolve_org_id(request))
        return {
            "status": "ok",
            "clips": [_clips_mod._clip_to_schema(c, retention=retention_ctx.for_clip(c.root_path)) for c in new_clips],
            "frame_count": len(image_files),
        }
    finally:
        finish_upload(request)


@router.post("/images", summary="Upload image files")
async def upload_images(
    request: Request,
    files: list[UploadFile],
    name: str | None = None,
    project: str | None = None,
    folder: str | None = None,
):
    """Upload one or more image files directly (no zip required).

    Accepts PNG, JPG and EXR files. When `project` is set,
    adds to that existing project. Otherwise creates a new project.
    """
    if not files:
        raise HTTPException(status_code=400, detail="No files provided")

    # Validate all files are images
    if any(not f.filename for f in files):
        raise HTTPException(status_code=400, detail="File missing filename")
    files = [f for f in files if not is_sidecar_file(os.path.basename(f.filename))]
    if not files:
        raise HTTPException(status_code=400, detail=f"No image files to upload. {SUPPORTED_FRAMES_TEXT}")
    bad = [os.path.basename(f.filename) for f in files if not is_image_file(f.filename)]
    if bad:
        raise HTTPException(
            status_code=400,
            detail=f"Not a supported image format: {list_names(bad)}. {SUPPORTED_FRAMES_TEXT}",
        )

    check_storage_quota(request)
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            # Save all uploaded images to temp dir
            saved_files: list[str] = []
            for f in files:
                safe_name = os.path.basename(f.filename or "frame.png")
                tmp_path = os.path.join(tmpdir, safe_name)
                try:
                    await _save_upload(f, tmp_path)
                    saved_files.append(safe_name)
                except HTTPException:
                    raise
                except Exception as e:
                    raise HTTPException(status_code=500, detail="Failed to save upload") from e

            if not saved_files:
                raise HTTPException(status_code=400, detail="No valid image files")

            root = resolve_clips_dir(request)

            if project:
                # Add to existing project
                project_dir = child_dir(root, project, "Project")
                if not os.path.isdir(project_dir):
                    raise HTTPException(status_code=404, detail=f"Project '{project}' not found")

                from backend.project import _dedupe_path, write_clip_json

                first_name = name or os.path.splitext(saved_files[0])[0]
                clip_name = sanitize_stem(first_name)
                parent = os.path.join(project_dir, "clips")
                if folder:
                    parent = child_dir(os.path.join(project_dir, "folders"), folder, "Folder")
                clip_dir, clip_name = _dedupe_path(parent, clip_name)
                frames_dir = os.path.join(clip_dir, "Frames")
                os.makedirs(frames_dir, exist_ok=True)
                stamp_retention(clip_dir)  # before the copy, as above

                for fname in sorted(saved_files):
                    shutil.copy2(os.path.join(tmpdir, fname), os.path.join(frames_dir, fname))

                source_type = "uploaded_image" if len(saved_files) == 1 else "uploaded_frames"
                write_clip_json(clip_dir, {"source": {"type": source_type, "file_count": len(saved_files)}})
            else:
                # Create new project
                from datetime import datetime

                from backend.project import _dedupe_path, write_clip_json, write_project_json

                first_name = name or os.path.splitext(saved_files[0])[0]
                clip_name = sanitize_stem(first_name)
                timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
                folder_name = f"{timestamp}_{clip_name}"

                project_dir, _ = _dedupe_path(root, folder_name)
                clips_subdir = os.path.join(project_dir, "clips")
                clip_dir, clip_name = _dedupe_path(clips_subdir, clip_name)
                frames_dir = os.path.join(clip_dir, "Frames")
                os.makedirs(frames_dir, exist_ok=True)
                stamp_retention(clip_dir)  # before the copy, as above

                for fname in sorted(saved_files):
                    shutil.copy2(os.path.join(tmpdir, fname), os.path.join(frames_dir, fname))

                source_type = "uploaded_image" if len(saved_files) == 1 else "uploaded_frames"
                write_clip_json(clip_dir, {"source": {"type": source_type, "file_count": len(saved_files)}})
                write_project_json(
                    project_dir,
                    {
                        "version": 2,
                        "created": datetime.now().isoformat(),
                        "display_name": clip_name.replace("_", " "),
                        "clips": [clip_name],
                    },
                )

        new_clips = _scan_created_clips(project_dir, [clip_dir])

        retention_ctx = load_retention_context(resolve_org_id(request))
        return {
            "status": "ok",
            "clips": [_clips_mod._clip_to_schema(c, retention=retention_ctx.for_clip(c.root_path)) for c in new_clips],
            "frame_count": len(saved_files),
        }
    finally:
        finish_upload(request)


@router.post("/alpha/{clip_name}", summary="Upload alpha hint frames (legacy path)")
def upload_alpha_hint_legacy(clip_name: str, file: UploadFile, request: Request):
    """Compatibility alias for the normalized, secured clip-scoped endpoint."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")
    safe_name = os.path.basename(file.filename)
    if not safe_name.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Expected a .zip file containing alpha hint frames")

    from .clips import _clip_to_schema, _find_clip, upload_alpha_hint

    info = upload_alpha_hint(clip_name, request, file)
    clip = _find_clip(request, clip_name)
    retention_ctx = load_retention_context(resolve_org_id(request))
    return {
        "status": "ok",
        "clip": _clip_to_schema(clip, retention=retention_ctx.for_clip(clip.root_path)),
        "alpha_frames": info.frames,
    }


@router.post("/mask/{clip_name}", summary="Upload mask frames")
async def upload_videomama_mask(clip_name: str, file: UploadFile, request: Request):
    """Upload mask hint frames (zip) for an existing clip.

    Extracts images into the clip's VideoMamaMaskHint/ directory.
    Transitions clip to MASKED state.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")

    safe_name = os.path.basename(file.filename)
    if not safe_name.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Expected a .zip file containing mask frames")

    service = get_service()
    clips = service.scan_clips(resolve_clips_dir(request))
    clip = next((c for c in clips if c.name == clip_name), None)
    if clip is None:
        raise HTTPException(status_code=404, detail=f"Clip '{clip_name}' not found")

    check_storage_quota(request)
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, safe_name)
            try:
                await _save_upload(file, zip_path)
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(status_code=500, detail="Failed to save upload") from e

            extract_dir = os.path.join(tmpdir, "extracted")
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    _refuse_unsupported_frames(zf.namelist())
                    safe_extract_zip(zf, extract_dir)
            except zipfile.BadZipFile:
                raise HTTPException(status_code=400, detail="Invalid zip file") from None

            frame_dir, image_files = _find_frames(extract_dir)

            mask_dir = os.path.join(clip.root_path, "VideoMamaMaskHint")
            os.makedirs(mask_dir, exist_ok=True)

            for fname in sorted(image_files):
                src = os.path.join(frame_dir, fname)
                dst = os.path.join(mask_dir, fname)
                shutil.copy2(src, dst)

        clips = service.scan_clips(resolve_clips_dir(request))
        updated = next((c for c in clips if c.name == clip_name), None)

        retention_ctx = load_retention_context(resolve_org_id(request))
        return {
            "status": "ok",
            "clip": (
                _clips_mod._clip_to_schema(updated, retention=retention_ctx.for_clip(updated.root_path))
                if updated
                else None
            ),
            "mask_frames": len(image_files),
        }
    finally:
        finish_upload(request)
