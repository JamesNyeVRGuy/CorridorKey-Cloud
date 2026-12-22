"""Clip scanning, detail, and deletion endpoints."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import zipfile

import cv2
import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, UploadFile

from backend.project import compute_clip_preview_rev

from ..deps import get_service
from ..org_isolation import resolve_clips_dir
from ..schemas import AlphaHintInfo, ClipAssetSchema, ClipListResponse, ClipSchema
from ..tier_guard import require_member

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/clips", tags=["clips"], dependencies=[Depends(require_member)])

# Resolved at startup via app.state.clips_dir
_clips_dir: str = ""


def set_clips_dir(path: str) -> None:
    global _clips_dir
    _clips_dir = path


def _clip_to_schema(clip) -> ClipSchema:
    def _asset(a) -> ClipAssetSchema | None:
        if a is None:
            return None
        return ClipAssetSchema(path=a.path, asset_type=a.asset_type, frame_count=a.frame_count)

    frame_count = 0
    if clip.input_asset:
        frame_count = clip.input_asset.frame_count

    return ClipSchema(
        name=clip.name,
        root_path=clip.root_path,
        state=clip.state.value,
        input_asset=_asset(clip.input_asset),
        alpha_asset=_asset(clip.alpha_asset),
        mask_asset=_asset(clip.mask_asset),
        frame_count=frame_count,
        completed_frames=clip.completed_frame_count(),
        has_outputs=clip.has_outputs,
        warnings=clip.warnings,
        error_message=clip.error_message,
        folder_name=getattr(clip, "folder_name", None),
        project_name=getattr(clip, "project_name", None),
        preview_rev=compute_clip_preview_rev(clip.root_path),
        alpha_hint=_alpha_info(clip.root_path),
    )


def _alpha_info(root: str) -> AlphaHintInfo:
    path = os.path.join(root, "AlphaHint")
    files = (
        sorted((f for f in os.listdir(path) if f.lower().endswith(".png")), key=str.casefold)
        if os.path.isdir(path)
        else []
    )
    if not files:
        return AlphaHintInfo()
    image = cv2.imread(os.path.join(path, files[0]), cv2.IMREAD_UNCHANGED)
    h, w = image.shape[:2] if image is not None else (0, 0)
    try:
        stamp = os.path.getmtime(os.path.join(path, files[0]))
    except OSError:
        stamp = None
    return AlphaHintInfo(
        present=True,
        kind="image" if len(files) == 1 else "sequence",
        frames=len(files),
        width=w,
        height=h,
        filename=files[0],
        uploaded_at=stamp,
    )


def _find_clip(request: Request, name: str):
    clip = next((c for c in get_service().scan_clips(resolve_clips_dir(request)) if c.name == name), None)
    if clip is None:
        raise HTTPException(status_code=404, detail=f"Clip '{name}' not found")
    return clip


@router.post("/{name}/alpha-hint", response_model=AlphaHintInfo)
async def upload_alpha_hint(name: str, request: Request, file: UploadFile):
    clip = _find_clip(request, name)
    filename = os.path.basename(file.filename or "upload")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".exr", ".mp4", ".mov", ".zip"}:
        raise HTTPException(400, "Unsupported alpha hint type")
    from .upload import _MAX_UPLOAD_BYTES

    chunks = []
    total = 0
    while chunk := await file.read(1024 * 1024):
        total += len(chunk)
        if total > _MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Alpha hint exceeds maximum upload size")
        chunks.append(chunk)
    data = b"".join(chunks)
    if len(data) < 4:
        raise HTTPException(400, "Invalid or empty alpha hint")
    with tempfile.TemporaryDirectory(dir=clip.root_path) as tmp:
        source = os.path.join(tmp, "source" + ext)
        with open(source, "wb") as out:
            out.write(data)
        paths = []
        if ext == ".zip":
            try:
                with zipfile.ZipFile(source) as archive:
                    for info in archive.infolist():
                        dest = os.path.realpath(os.path.join(tmp, "zip", info.filename))
                        if not dest.startswith(os.path.realpath(os.path.join(tmp, "zip")) + os.sep):
                            raise HTTPException(400, "Unsafe path in alpha hint archive")
                    archive.extractall(os.path.join(tmp, "zip"))
                for base, _, names in os.walk(os.path.join(tmp, "zip")):
                    paths.extend(
                        os.path.join(base, f)
                        for f in names
                        if os.path.splitext(f)[1].lower() in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".exr"}
                    )
            except zipfile.BadZipFile as exc:
                raise HTTPException(400, "Invalid ZIP alpha hint") from exc
        elif ext in {".mp4", ".mov"}:
            from backend.ffmpeg_tools import extract_frames

            try:
                extract_frames(source, os.path.join(tmp, "frames"))
            except Exception as exc:
                raise HTTPException(400, "Invalid alpha hint video") from exc
            paths = [os.path.join(tmp, "frames", f) for f in os.listdir(os.path.join(tmp, "frames"))]
        else:
            paths = [source]
        if not paths:
            raise HTTPException(400, "No image frames found")
        paths.sort()
        outdir = os.path.join(tmp, "AlphaHint")
        os.makedirs(outdir)
        for i, path in enumerate(paths):
            raw = np.fromfile(path, dtype=np.uint8)
            image = cv2.imdecode(raw, cv2.IMREAD_UNCHANGED)
            if image is None:
                raise HTTPException(400, "Alpha hint content is not a supported image")
            if image.ndim == 3:
                image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            if image.ndim != 2:
                raise HTTPException(400, "Alpha hint must contain grayscale or color images")
            if image.dtype != np.uint8:
                image = np.clip(image / (65535 if image.dtype == np.uint16 else 1), 0, 1) * 255
                image = image.astype(np.uint8)
            if not cv2.imwrite(os.path.join(outdir, f"{i:06d}.png"), image):
                raise HTTPException(400, "Could not normalize alpha hint")
        target = os.path.join(clip.root_path, "AlphaHint")
        old = target + ".old"
        if os.path.exists(old):
            shutil.rmtree(old)
        if os.path.exists(target):
            os.replace(target, old)
        os.replace(outdir, target)
        if os.path.exists(old):
            shutil.rmtree(old)
    return _alpha_info(clip.root_path)


@router.get("/{name}/alpha-hint", response_model=AlphaHintInfo)
def get_alpha_hint(name: str, request: Request):
    return _alpha_info(_find_clip(request, name).root_path)


@router.delete("/{name}/alpha-hint", status_code=204)
def delete_alpha_hint(name: str, request: Request):
    path = os.path.join(_find_clip(request, name).root_path, "AlphaHint")
    shutil.rmtree(path, ignore_errors=True)
    return Response(status_code=204)


@router.get("/{name}/alpha-hint/preview")
def preview_alpha_hint(name: str, request: Request, frame: int = Query(0, ge=0)):
    root = _find_clip(request, name).root_path
    info = _alpha_info(root)
    if not info.present or frame >= info.frames:
        raise HTTPException(404, "Alpha hint frame not found")
    path = os.path.join(
        root, "AlphaHint", sorted(f for f in os.listdir(os.path.join(root, "AlphaHint")) if f.endswith(".png"))[frame]
    )
    return Response(open(path, "rb").read(), media_type="image/png", headers={"Cache-Control": "private, max-age=60"})


@router.get("", response_model=ClipListResponse, summary="List all clips")
def list_clips(request: Request):
    """Scan the project directory and return all clips with their state, assets, and frame counts."""
    clips_dir = resolve_clips_dir(request)
    service = get_service()
    try:
        clips = service.scan_clips(clips_dir)
    except Exception as e:
        logger.error(f"Clip scan failed: {e}")
        raise HTTPException(status_code=500, detail="Internal server error") from e
    return ClipListResponse(
        clips=[_clip_to_schema(c) for c in clips],
        clips_dir=clips_dir,
    )


@router.get("/{name}", response_model=ClipSchema, summary="Get clip details")
def get_clip(name: str, request: Request):
    """Return detailed info for a single clip including assets, frame count, and output state."""
    clips_dir = resolve_clips_dir(request)
    service = get_service()
    try:
        clips = service.scan_clips(clips_dir)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Internal server error") from e
    for clip in clips:
        if clip.name == name:
            return _clip_to_schema(clip)
    raise HTTPException(status_code=404, detail=f"Clip '{name}' not found")


@router.delete("/{name}")
def delete_clip(name: str, request: Request):
    """Delete a clip and its entire project directory.

    Removes the clip's root_path. If this was the only clip in a v2 project,
    removes the entire project folder too.
    """
    clips_dir = resolve_clips_dir(request)
    service = get_service()
    try:
        clips = service.scan_clips(clips_dir)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Internal server error") from e

    clip = next((c for c in clips if c.name == name), None)
    if clip is None:
        raise HTTPException(status_code=404, detail=f"Clip '{name}' not found")

    clip_root = clip.root_path
    if not os.path.isdir(clip_root):
        raise HTTPException(status_code=404, detail="Clip directory not found on disk")

    # Safety: ensure the resolved path is inside the clips dir (realpath follows symlinks)
    abs_clips = os.path.realpath(clips_dir)
    abs_clip = os.path.realpath(clip_root)
    if not abs_clip.startswith(abs_clips + os.sep):
        raise HTTPException(status_code=403, detail="Clip path is outside the projects directory")

    try:
        shutil.rmtree(clip_root)
        logger.info(f"Deleted clip directory: {clip_root}")

        # If the parent project's clips/ dir is now empty, remove the project too
        clips_parent = os.path.dirname(clip_root)  # .../clips/
        if os.path.basename(clips_parent) == "clips" and os.path.isdir(clips_parent):
            remaining = [d for d in os.listdir(clips_parent) if not d.startswith(".")]
            if not remaining:
                project_dir = os.path.dirname(clips_parent)
                shutil.rmtree(project_dir)
                logger.info(f"Deleted empty project directory: {project_dir}")
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to delete") from e

    return {"status": "deleted", "name": name}


@router.post("/{name}/move")
def move_clip(name: str, target_project: str, request: Request, target_folder: str | None = None):
    """Move a clip to a different project, optionally into a folder.

    The clip directory is physically moved into the target project's clips/ dir
    (or folders/{target_folder}/ if specified).
    Updates project.json in both source and target projects.
    """
    from backend.project import is_v2_project, read_project_json, write_project_json

    clips_dir = resolve_clips_dir(request)
    service = get_service()
    try:
        clips = service.scan_clips(clips_dir)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Internal server error") from e

    clip = next((c for c in clips if c.name == name), None)
    if clip is None:
        raise HTTPException(status_code=404, detail=f"Clip '{name}' not found")

    # Find target project
    target_dir = os.path.join(clips_dir, target_project)
    if not os.path.isdir(target_dir) or not is_v2_project(target_dir):
        raise HTTPException(status_code=404, detail=f"Target project '{target_project}' not found")

    target_clips_dir = os.path.join(target_dir, "clips")
    dest = os.path.join(target_clips_dir, os.path.basename(clip.root_path))

    if os.path.exists(dest):
        raise HTTPException(status_code=409, detail=f"A clip named '{name}' already exists in the target project")

    # Safety checks (realpath follows symlinks to prevent symlink-based escape)
    abs_root = os.path.realpath(clips_dir)
    abs_src = os.path.realpath(clip.root_path)
    abs_dst = os.path.realpath(os.path.dirname(dest)) + os.sep + os.path.basename(dest)
    if not abs_src.startswith(abs_root + os.sep) or not abs_dst.startswith(abs_root + os.sep):
        raise HTTPException(status_code=403, detail="Path outside projects directory")

    try:
        # Move the clip directory
        shutil.move(clip.root_path, dest)
        logger.info(f"Moved clip '{name}': {clip.root_path} → {dest}")

        # Update target project.json
        target_data = read_project_json(target_dir) or {}
        target_clips = target_data.get("clips", [])
        clip_basename = os.path.basename(dest)
        if clip_basename not in target_clips:
            target_clips.append(clip_basename)
            target_data["clips"] = target_clips
            write_project_json(target_dir, target_data)

        # Clean up source project — use saved path since clip.root_path was moved
        source_clips_parent = os.path.dirname(abs_src)  # use pre-move absolute path
        if os.path.basename(source_clips_parent) == "clips" and os.path.isdir(source_clips_parent):
            remaining = [d for d in os.listdir(source_clips_parent) if not d.startswith(".")]
            source_project = os.path.dirname(source_clips_parent)
            source_data = read_project_json(source_project) or {}
            source_clip_list = source_data.get("clips", [])
            source_clip_list = [c for c in source_clip_list if c != clip_basename]
            source_data["clips"] = source_clip_list
            if remaining:
                write_project_json(source_project, source_data)
            else:
                shutil.rmtree(source_project)
                logger.info(f"Deleted empty source project: {source_project}")

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to move clip") from e

    return {"status": "moved", "name": name, "target_project": target_project}
