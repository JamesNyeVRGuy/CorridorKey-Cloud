"""Clip scanning, detail, and deletion endpoints."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import struct
import tempfile
import threading
import zipfile
import zlib

import cv2
import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile

from backend.clip_state import scan_project_clips
from backend.frame_numbers import FRAME_EXTS, SUPPORTED_FRAMES_TEXT, is_sidecar_file, list_names
from backend.project import (
    clip_places,
    compute_clip_preview_rev,
    is_image_file,
    is_plain_name,
    is_v2_project,
    move_clip_dir,
    project_has_content,
)

from .. import media_sandbox
from ..clip_retention import load_retention_context
from ..deps import get_service
from ..distributed import SharedLock
from ..org_isolation import resolve_clips_dir, resolve_org_id
from ..schemas import (
    AlphaHintInfo,
    ClipAssetSchema,
    ClipListResponse,
    ClipRetentionInfo,
    ClipSchema,
    RetentionPolicyInfo,
)
from ..tier_guard import require_member

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/clips", tags=["clips"], dependencies=[Depends(require_member)])

# Resolved at startup via app.state.clips_dir
_clips_dir: str = ""
_MAX_ZIP_MEMBERS = 20_000
_MAX_ZIP_UNCOMPRESSED = 20 * 1024**3
_MAX_HINT_FRAMES = 100_000
_MAX_IMAGE_PIXELS = 100_000_000


def _validate_image_magic(data: bytes, ext: str) -> None:
    signatures = {
        ".png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        ".jpg": data.startswith(b"\xff\xd8\xff"),
        ".jpeg": data.startswith(b"\xff\xd8\xff"),
        ".exr": data.startswith(b"\x76\x2f\x31\x01"),
    }
    if ext in signatures and not signatures[ext]:
        raise HTTPException(400, "Alpha hint content does not match its image type")


def _clip_lock(root: str) -> SharedLock:
    """Per-clip lock shared by all replicas. Callers must not nest it."""
    digest = hashlib.sha256(os.fsencode(os.path.realpath(root))).hexdigest()[:32]
    return SharedLock(f"clip:{digest}")


def _atomic_replace_directory(staged: str, target: str, backup: str) -> None:
    """Atomically exchange a completed hint tree where the OS supports it."""
    if not os.path.lexists(target):
        os.replace(staged, target)
        return
    if os.name == "posix":
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            renameat2 = libc.renameat2
            renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            renameat2.restype = ctypes.c_int
            result = renameat2(-100, os.fsencode(staged), -100, os.fsencode(target), 2)  # RENAME_EXCHANGE
            if result == 0:
                return
            error = ctypes.get_errno()
            if error not in {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise OSError(error, os.strerror(error), target)
        except AttributeError:
            pass
    moved_old = False
    if os.path.lexists(target):
        os.replace(target, backup)
        moved_old = True
    try:
        os.replace(staged, target)
    except Exception:
        if moved_old and not os.path.lexists(target):
            os.replace(backup, target)
        raise
    if moved_old:
        if os.path.isdir(backup) and not os.path.islink(backup):
            shutil.rmtree(backup)
        else:
            os.unlink(backup)


def _validate_zip_member(info: zipfile.ZipInfo) -> str:
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise HTTPException(400, "Symlinks are not allowed in alpha hint ZIP files")
    name = info.filename
    if "\x00" in name:
        raise HTTPException(400, "NUL bytes are not allowed in alpha hint ZIP paths")
    name = name.replace("\\", "/")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        raise HTTPException(400, "Absolute paths are not allowed in alpha hint ZIP files")
    if ".." in name.split("/"):
        raise HTTPException(400, "Unsafe path in alpha hint ZIP")
    return name


def _extract_alpha_zip(archive: zipfile.ZipFile, destination: str) -> list[str]:
    os.makedirs(destination, exist_ok=True)
    infos = archive.infolist()
    if len(infos) > _MAX_ZIP_MEMBERS:
        raise HTTPException(400, "Alpha hint ZIP contains too many members")
    from backend.natural_sort import natural_sort_key

    validated = [(info, _validate_zip_member(info)) for info in infos]
    files = [(info, name) for info, name in validated if not info.is_dir()]
    files = [(info, name) for info, name in files if not is_sidecar_file(name)]
    bad = [name for _, name in files if os.path.splitext(name)[1].lower() not in FRAME_EXTS]
    if bad:
        raise HTTPException(
            400, f"Alpha hint ZIP may contain image files only, not {list_names(bad)}. {SUPPORTED_FRAMES_TEXT}"
        )
    ordered = sorted(files, key=lambda pair: natural_sort_key(pair[1]))
    total = 0
    extracted = []
    for index, (info, name) in enumerate(ordered):
        ext = os.path.splitext(name)[1].lower()
        target = os.path.join(destination, f"{index:06d}{ext}")
        try:
            with archive.open(info, "r") as source, open(target, "wb") as output:
                while chunk := source.read(1024 * 1024):
                    total += len(chunk)
                    if total > _MAX_ZIP_UNCOMPRESSED:
                        raise HTTPException(413, "Alpha hint ZIP exceeds the uncompressed size limit")
                    output.write(chunk)
        except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, zlib.error) as exc:
            raise HTTPException(400, "Invalid or unreadable alpha hint ZIP member") from exc
        extracted.append(target)
    return extracted


def set_clips_dir(path: str) -> None:
    global _clips_dir
    _clips_dir = path


def _clip_to_schema(clip, *, retention: dict | None = None) -> ClipSchema:
    def _asset(a) -> ClipAssetSchema | None:
        if a is None:
            return None
        return ClipAssetSchema(path=a.path, asset_type=a.asset_type, frame_count=a.frame_count)

    frame_count = 0
    if clip.input_asset:
        frame_count = clip.input_asset.frame_count

    width = height = None
    fps = None
    linear_capable = False
    if clip.input_asset:
        try:
            if clip.input_asset.asset_type == "video":
                video_info = media_sandbox.cached_probe_video(clip.input_asset.path)
                width, height, fps = video_info.get("width"), video_info.get("height"), video_info.get("fps")
            elif os.path.isdir(clip.input_asset.path):
                frame_files = sorted(f for f in os.listdir(clip.input_asset.path) if is_image_file(f))
                linear_capable = bool(frame_files) and all(f.lower().endswith(".exr") for f in frame_files)
                if frame_files:
                    width, height = media_sandbox.image_size(os.path.join(clip.input_asset.path, frame_files[0]))
        except Exception:
            logger.debug("Could not probe clip dimensions for %s", clip.name, exc_info=True)

    output_passes_fn = getattr(clip, "available_output_passes", None)
    available_outputs = output_passes_fn() if callable(output_passes_fn) else []
    has_outputs = bool(available_outputs) if callable(output_passes_fn) else clip.has_outputs

    return ClipSchema(
        name=clip.name,
        root_path=clip.root_path,
        state=clip.state.value,
        input_asset=_asset(clip.input_asset),
        alpha_asset=_asset(clip.alpha_asset),
        mask_asset=_asset(clip.mask_asset),
        frame_count=frame_count,
        completed_frames=clip.completed_frame_count(),
        has_outputs=has_outputs,
        available_outputs=available_outputs,
        warnings=clip.warnings,
        error_message=clip.error_message,
        folder_name=getattr(clip, "folder_name", None),
        project_name=getattr(clip, "project_name", None),
        preview_rev=compute_clip_preview_rev(clip.root_path),
        alpha_hint=_alpha_info(clip.root_path),
        linear_capable=linear_capable,
        width=width,
        height=height,
        fps=fps,
        retention=ClipRetentionInfo(**retention) if retention is not None else None,
    )


def _alpha_info(root: str) -> AlphaHintInfo:
    with _clip_lock(root):
        return _alpha_info_unlocked(root)


def _alpha_info_unlocked(root: str) -> AlphaHintInfo:
    path = os.path.join(root, "AlphaHint")
    if os.path.islink(path):
        return AlphaHintInfo()
    try:
        if os.path.commonpath((os.path.realpath(root), os.path.realpath(path))) != os.path.realpath(root):
            return AlphaHintInfo()
    except ValueError:
        return AlphaHintInfo()
    files = (
        sorted((f for f in os.listdir(path) if f.lower().endswith(".png")), key=str.casefold)
        if os.path.isdir(path)
        else []
    )
    if not files:
        return AlphaHintInfo()
    try:
        w, h = media_sandbox.image_size(os.path.join(path, files[0]))
    except media_sandbox.MediaError:
        w, h = 0, 0
    try:
        stamp = os.path.getmtime(os.path.join(path, files[0]))
    except OSError:
        stamp = None
    kind = "image" if len(files) == 1 else "sequence"
    metadata_path = os.path.join(path, ".alpha_hint.json")
    try:
        with open(metadata_path, encoding="utf-8") as stream:
            metadata = json.load(stream)
        if metadata.get("kind") in {"image", "sequence"}:
            kind = metadata["kind"]
    except (OSError, ValueError):
        pass
    return AlphaHintInfo(
        present=True,
        kind=kind,
        frames=len(files),
        width=w,
        height=h,
        filename=files[0],
        uploaded_at=stamp,
    )


def _find_clip(request: Request, name: str):
    clips_dir = resolve_clips_dir(request)
    clip = next((c for c in get_service().scan_clips(clips_dir) if c.name == name), None)
    if clip is None:
        raise HTTPException(status_code=404, detail=f"Clip '{name}' not found")
    real_clips = os.path.realpath(clips_dir)
    real_clip = os.path.realpath(clip.root_path)
    try:
        contained = real_clip != real_clips and os.path.commonpath((real_clips, real_clip)) == real_clips
    except ValueError:
        contained = False
    if not contained:
        raise HTTPException(403, "Clip path is outside the projects directory")
    return clip


def _stream_upload(file: UploadFile, destination: str, limit: int) -> tuple[int, bytes]:
    total = 0
    header = b""
    stream = file.file
    stream.seek(0)
    with open(destination, "wb") as output:
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if total > limit:
                raise HTTPException(413, f"Alpha hint exceeds maximum upload size ({limit} bytes)")
            if len(header) < 32:
                header += chunk[: 32 - len(header)]
            output.write(chunk)
    return total, header


def _clip_dimensions(clip) -> tuple[int, int] | None:
    asset = getattr(clip, "input_asset", None)
    if not asset:
        return None
    try:
        if asset.asset_type == "video":
            info = media_sandbox.cached_probe_video(asset.path)
            return (int(info.get("width", 0)), int(info.get("height", 0)))
        if asset.asset_type == "sequence":
            names = asset.get_frame_files() if hasattr(asset, "get_frame_files") else sorted(os.listdir(asset.path))
            if names:
                return media_sandbox.image_size(os.path.join(asset.path, names[0]))
    except Exception:
        logger.debug("Could not determine clip dimensions", exc_info=True)
    return None


def set_job_min_vram(job, clip=None) -> float:
    """Compute and assign ``job.min_vram_gb`` using cached/header clip dimensions.

    Only probes dimensions for inference jobs; matte and CPU jobs need no probe.
    """
    from backend.job_queue import JobType
    from backend.vram import job_min_vram_gb

    width = height = None
    if job.job_type == JobType.INFERENCE and clip is not None:
        dims = _clip_dimensions(clip)
        if dims is not None:
            width, height = dims
    job.min_vram_gb = job_min_vram_gb(job.job_type, width, height)
    return job.min_vram_gb


def _check_exr_windows(path: str) -> None:
    try:
        with open(path, "rb") as source:
            source.seek(8)
            boxes = {}
            while True:
                name = bytearray()
                while byte := source.read(1):
                    if byte == b"\x00":
                        break
                    name.extend(byte)
                if not name:
                    break
                attr_type = bytearray()
                while byte := source.read(1):
                    if byte == b"\x00":
                        break
                    attr_type.extend(byte)
                size_bytes = source.read(4)
                if not size_bytes:
                    break
                attr_size = struct.unpack("<I", size_bytes)[0]
                value = source.read(attr_size)
                if attr_type == b"box2i" and bytes(name) in {b"dataWindow", b"displayWindow"} and attr_size == 16:
                    xmin, ymin, xmax, ymax = struct.unpack("<iiii", value)
                    if xmin < 0 or ymin < 0 or xmax < xmin or ymax < ymin:
                        raise HTTPException(400, "Alpha hint EXR has a negative or inverted image window")
                    boxes[bytes(name)] = (xmin, ymin, xmax, ymax)
                if attr_size > 16 * 1024 * 1024:
                    break
            for xmin, ymin, xmax, ymax in boxes.values():
                if (xmax - xmin + 1) * (ymax - ymin + 1) > _MAX_IMAGE_PIXELS:
                    raise HTTPException(413, "Alpha hint image dimensions exceed the maximum pixel count")
    except HTTPException:
        raise
    except (OSError, struct.error):
        pass


def _decode_alpha_frame(path: str, ext: str) -> np.ndarray:
    with open(path, "rb") as source:
        header = source.read(32)
    _validate_image_magic(header, ext)
    if ext == ".exr":
        _check_exr_windows(path)
    return media_sandbox.alpha_frame(path, ext, _MAX_IMAGE_PIXELS)


@router.post("/{name}/alpha-hint", response_model=AlphaHintInfo)
def upload_alpha_hint(name: str, request: Request, file: UploadFile):
    clip = _find_clip(request, name)
    ext = os.path.splitext(os.path.basename(file.filename or "upload"))[1].lower()
    if ext not in FRAME_EXTS | {".mp4", ".mov", ".zip"}:
        raise HTTPException(400, f"Unsupported alpha hint type. {SUPPORTED_FRAMES_TEXT} MP4, MOV and ZIP also work.")
    from ..storage_quota import check_storage_quota, finish_upload
    from .upload import _MAX_UPLOAD_BYTES

    check_storage_quota(request)
    try:
        with tempfile.TemporaryDirectory(prefix=".alpha-upload-", dir=clip.root_path) as tmp:
            source = os.path.join(tmp, "source" + ext)
            size, header = _stream_upload(file, source, _MAX_UPLOAD_BYTES)
            if size < 4:
                raise HTTPException(400, "Invalid or empty alpha hint")
            paths = []
            if ext == ".zip":
                try:
                    with zipfile.ZipFile(source) as archive:
                        paths = _extract_alpha_zip(archive, os.path.join(tmp, "zip_frames"))
                except zipfile.BadZipFile as exc:
                    raise HTTPException(400, "Invalid ZIP alpha hint") from exc
            elif ext in {".mp4", ".mov"}:
                if len(header) < 12 or header[4:8] != b"ftyp":
                    raise HTTPException(400, "Alpha hint video content must be an MP4 or MOV file")
                from backend.ffmpeg_tools import extract_frames, probe_video

                media_sandbox.validate_video(source)

                clip_asset = getattr(clip, "input_asset", None)
                frame_limit = clip_asset.frame_count if clip_asset and clip_asset.frame_count > 0 else _MAX_HINT_FRAMES
                try:
                    info = probe_video(source, input_format="mov", protocol_whitelist="file")
                    probed_count = int(info.get("frame_count", 0) or 0)
                    if probed_count > frame_limit:
                        raise HTTPException(413, f"Alpha hint video exceeds clip frame limit ({frame_limit})")
                    count = extract_frames(
                        source,
                        os.path.join(tmp, "video_frames"),
                        total_frames=max(0, probed_count),
                        max_frames=frame_limit,
                        input_format="mov",
                        timeout=300,
                    )
                    if count > frame_limit:
                        raise HTTPException(413, f"Alpha hint video exceeds clip frame limit ({frame_limit})")
                except HTTPException:
                    raise
                except Exception as exc:
                    raise HTTPException(400, "Invalid alpha hint video") from exc
                paths = [os.path.join(tmp, "video_frames", f) for f in os.listdir(os.path.join(tmp, "video_frames"))]
                if not probed_count:
                    count = len(paths)
            else:
                _validate_image_magic(header, ext)
                paths = [source]
            if not paths:
                raise HTTPException(400, "No image frames found")
            paths.sort(key=lambda path: os.path.basename(path).casefold())
            outdir = os.path.join(tmp, "AlphaHint")
            os.makedirs(outdir)
            expected = _clip_dimensions(clip)
            for i, path in enumerate(paths):
                frame_ext = os.path.splitext(path)[1].lower()
                if frame_ext == ".png" and ext in {".mp4", ".mov"}:
                    frame_ext = ".png"
                image = _decode_alpha_frame(path, frame_ext)
                height, width = image.shape
                if expected and expected[0] > 0 and expected[1] > 0 and (width, height) != expected:
                    raise HTTPException(
                        422,
                        "Alpha hint dimensions "
                        f"{width}x{height} do not match clip dimensions {expected[0]}x{expected[1]}",
                    )
                if not cv2.imwrite(os.path.join(outdir, f"{i:06d}.png"), image):
                    raise HTTPException(400, "Could not normalize alpha hint")
            hint_kind = "image" if ext in FRAME_EXTS else "sequence"
            with open(os.path.join(outdir, ".alpha_hint.json"), "w", encoding="utf-8") as metadata:
                json.dump({"kind": hint_kind}, metadata)
            target = os.path.join(clip.root_path, "AlphaHint")
            backup = os.path.join(clip.root_path, f".AlphaHint-backup-{threading.get_ident()}-{os.urandom(6).hex()}")
            with _clip_lock(clip.root_path) as lock:
                if lock.lost:
                    logger.warning("Clip lock lost for %s before alpha hint replace", clip.root_path)
                    raise HTTPException(
                        status_code=503,
                        detail="Clip lock lost, try again",
                        headers={"Retry-After": "5"},
                    )
                _atomic_replace_directory(outdir, target, backup)
        return _alpha_info(clip.root_path)
    finally:
        finish_upload(request)


@router.get("/{name}/alpha-hint", response_model=AlphaHintInfo)
def get_alpha_hint(name: str, request: Request):
    return _alpha_info(_find_clip(request, name).root_path)


@router.delete("/{name}/alpha-hint", status_code=204)
def delete_alpha_hint(name: str, request: Request):
    clip = _find_clip(request, name)
    path = os.path.join(clip.root_path, "AlphaHint")
    with _clip_lock(clip.root_path) as lock:
        if lock.lost:
            logger.warning("Clip lock lost for %s before alpha hint delete", clip.root_path)
            raise HTTPException(
                status_code=503,
                detail="Clip lock lost, try again",
                headers={"Retry-After": "5"},
            )
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.lexists(path):
            os.unlink(path)
    return Response(status_code=204)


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
    retention_ctx = load_retention_context(resolve_org_id(request))
    raw_policy = retention_ctx.policy_for_org()
    return ClipListResponse(
        clips=[_clip_to_schema(c, retention=retention_ctx.for_clip(c.root_path)) for c in clips],
        clips_dir=clips_dir,
        retention_policy=RetentionPolicyInfo(**raw_policy) if raw_policy is not None else None,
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
            retention_ctx = load_retention_context(resolve_org_id(request))
            return _clip_to_schema(clip, retention=retention_ctx.for_clip(clip.root_path))
    raise HTTPException(status_code=404, detail=f"Clip '{name}' not found")


def _pick_clip(clips_dir: str, name: str, source_project: str | None, source_folder: str | None):
    """The one clip the caller means. Refuses to guess between clips with the same name."""
    service = get_service()
    found = []
    try:
        for item in sorted(os.listdir(clips_dir)):
            path = os.path.join(clips_dir, item)
            if not item.startswith((".", "_")) and os.path.isdir(path) and is_v2_project(path):
                found += [c for c in scan_project_clips(path) if c.name == name]
        if source_project is not None:
            found = [c for c in found if c.project_name == source_project]
        if source_folder is not None:
            found = [c for c in found if (c.folder_name or "") == source_folder]
        if not found and source_project is None and source_folder is None:
            # Older layouts without a clips/ directory
            found = [c for c in service.scan_clips(clips_dir) if c.name == name][:1]
    except Exception as e:
        raise HTTPException(status_code=500, detail="Internal server error") from e

    if not found:
        raise HTTPException(status_code=404, detail=f"Clip '{name}' not found")
    if len(found) > 1:
        raise HTTPException(
            status_code=409,
            detail=f"More than one clip is named '{name}', so nothing was changed. Pick it in the project list.",
        )
    return found[0]


def is_processing(request: Request, name: str) -> bool:
    """True while a job is running on a clip of this name in the caller's org."""
    from ..deps import get_queue

    org_id = resolve_org_id(request)
    return any(
        job.clip_name == name and (not org_id or not job.org_id or job.org_id == org_id)
        for job in get_queue().running_jobs
    )


@router.delete("/{name}")
def delete_clip(name: str, request: Request, source_project: str | None = None, source_folder: str | None = None):
    """Delete a clip and its entire project directory.

    Removes the clip's root_path. If this was the only clip in a v2 project,
    removes the entire project folder too.
    """
    clips_dir = resolve_clips_dir(request)
    clip = _pick_clip(clips_dir, name, source_project, source_folder)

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

        # If that was the last clip in the project, remove the project too
        clips_parent = os.path.dirname(clip_root)  # .../clips/
        if os.path.basename(clips_parent) == "clips" and os.path.isdir(clips_parent):
            project_dir = os.path.dirname(clips_parent)
            if os.path.realpath(project_dir).startswith(abs_clips + os.sep) and not project_has_content(project_dir):
                shutil.rmtree(project_dir)
                logger.info(f"Deleted empty project directory: {project_dir}")
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to delete") from e

    return {"status": "deleted", "name": name}


@router.post("/{name}/move")
def move_clip(
    name: str,
    target_project: str,
    request: Request,
    target_folder: str | None = None,
    source_project: str | None = None,
    source_folder: str | None = None,
):
    """Move a clip to a project, optionally into a folder.

    The clip directory is physically moved into the target project's clips/ dir
    (or folders/{target_folder}/ if specified).
    source_project and source_folder ("" for no folder) say which clip is meant
    when several have the same name.
    Updates project.json in both source and target projects.
    """
    from backend.project import read_project_json, write_project_json

    clips_dir = resolve_clips_dir(request)
    clip = _pick_clip(clips_dir, name, source_project, source_folder)

    # Find target project
    target_dir = os.path.join(clips_dir, target_project)
    if not is_plain_name(target_project) or not os.path.isdir(target_dir) or not is_v2_project(target_dir):
        raise HTTPException(status_code=404, detail=f"Target project '{target_project}' not found")

    target_clips_dir = os.path.join(target_dir, "clips")
    if target_folder:
        target_clips_dir = os.path.join(target_dir, "folders", target_folder)
        if not is_plain_name(target_folder) or os.path.islink(target_clips_dir) or not os.path.isdir(target_clips_dir):
            raise HTTPException(status_code=404, detail=f"Folder '{target_folder}' not found")
    clip_basename = os.path.basename(clip.root_path)
    dest = os.path.join(target_clips_dir, clip_basename)

    # The project the clip is in now (None for older layouts)
    parent = os.path.dirname(clip.root_path)
    old_project = None
    if clip.folder_name:
        old_project = os.path.dirname(os.path.dirname(parent))
    elif os.path.basename(parent) == "clips" and os.path.realpath(parent) != os.path.realpath(clips_dir):
        old_project = os.path.dirname(parent)
    same_project = old_project is not None and os.path.realpath(old_project) == os.path.realpath(target_dir)

    if os.path.realpath(dest) == os.path.realpath(clip.root_path):
        return {"status": "moved", "name": name, "target_project": target_project}
    if os.path.lexists(dest) or (not same_project and clip_places(target_dir, clip_basename)):
        raise HTTPException(status_code=409, detail=f"A clip named '{name}' is already there. Nothing was moved.")
    if is_processing(request, name):
        raise HTTPException(status_code=409, detail=f"'{name}' is being processed. Move it when the job is done.")

    # Safety checks (realpath follows symlinks to prevent symlink-based escape)
    abs_root = os.path.realpath(clips_dir)
    abs_src = os.path.realpath(clip.root_path)
    abs_dst = os.path.realpath(os.path.dirname(dest)) + os.sep + os.path.basename(dest)
    if not abs_src.startswith(abs_root + os.sep) or not abs_dst.startswith(abs_root + os.sep):
        raise HTTPException(status_code=403, detail="Path outside projects directory")

    try:
        # Move the clip directory
        move_clip_dir(clip.root_path, dest)
        logger.info(f"Moved clip '{name}': {clip.root_path} → {dest}")

        # Update target project.json
        target_data = read_project_json(target_dir) or {}
        target_clips = target_data.get("clips", [])
        if clip_basename not in target_clips:
            target_clips.append(clip_basename)
            target_data["clips"] = target_clips
            write_project_json(target_dir, target_data)

        # Clean up source project
        if old_project is not None and not same_project:
            source_data = read_project_json(old_project) or {}
            source_data["clips"] = [c for c in source_data.get("clips", []) if c != clip_basename]
            # Only moving the last loose clip away removes a project, and never one with clips in folders.
            if clip.folder_name or project_has_content(old_project):
                write_project_json(old_project, source_data)
            else:
                shutil.rmtree(old_project)
                logger.info(f"Deleted empty source project: {old_project}")

    except HTTPException:
        raise
    except FileExistsError as e:
        raise HTTPException(
            status_code=409, detail=f"A clip named '{name}' is already there. Nothing was moved."
        ) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to move clip") from e

    return {"status": "moved", "name": name, "target_project": target_project}
