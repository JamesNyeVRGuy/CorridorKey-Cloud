"""Preview endpoint — serves frames as PNG, preview videos as MP4, and downloads as ZIP."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile

import cv2
import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from starlette.responses import StreamingResponse

from backend.frame_io import read_image_frame
from backend.natural_sort import natsorted
from backend.project import compute_pass_preview_rev, is_image_file

from ..deps import get_service
from ..distributed import SharedLock, SharedSemaphore, shared_client
from ..org_isolation import resolve_clips_dir
from ..preview_cache import PREVIEW_CACHE_DIRNAME, THUMBS_DIRNAME, touch_cache_file
from ..tier_guard import require_member

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/preview", tags=["preview"], dependencies=[Depends(require_member)])

_clips_dir: str = ""
# Cache dir for stitched preview videos and temporary download ZIPs
_cache_dir: str = ""

_PREVIEW_CACHE_CONTROL = "private, max-age=3600, stale-while-revalidate=86400"


@router.get("/{clip_name}/alpha-hint")
def preview_alpha_hint(clip_name: str, request: Request, frame: int = Query(0, ge=0)):
    """Serve normalized alpha hints through the narrowly scoped media-cookie path."""
    from .clips import _alpha_info_unlocked, _clip_lock, _find_clip

    clip = _find_clip(request, clip_name)
    root = clip.root_path
    with _clip_lock(root):
        info = _alpha_info_unlocked(root)
        if not info.present or frame >= info.frames:
            raise HTTPException(404, "Alpha hint frame not found")
        files = sorted(f for f in os.listdir(os.path.join(root, "AlphaHint")) if f.lower().endswith(".png"))
        path = os.path.join(root, "AlphaHint", files[frame])
        try:
            with open(path, "rb") as source:
                data = source.read()
        except OSError as exc:
            raise HTTPException(404, "Alpha hint frame not found") from exc
        etag = '"' + hashlib.sha256(data).hexdigest() + '"'
    headers = {
        "Cache-Control": "private, max-age=60",
        "Cloudflare-CDN-Cache-Control": "no-store",
        "Vary": "Cookie",
        "X-Content-Type-Options": "nosniff",
        "ETag": etag,
    }
    if _etag_matches(request.headers.get("If-None-Match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(data, media_type="image/png", headers=headers)


_PREVIEW_IMMUTABLE_CACHE_CONTROL = "private, max-age=31536000, immutable"
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_ALLOWED_MAX_EDGES = (512, 720, 1280)
_ALLOWED_FORMATS = ("webp", "jpg", "png")
_FORMAT_META: dict[str, tuple[str, str]] = {
    "webp": ("webp", "image/webp"),
    "jpg": ("jpg", "image/jpeg"),
    "png": ("png", "image/png"),
}
_REV_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# Track video encode progress: key -> {status, current, total, error}
_MAX_ENCODE_PROGRESS_ENTRIES = 128
_ENCODE_PROGRESS_ERROR_TTL = 300.0
_ENCODE_PROGRESS_ACTIVE_TTL = 3600.0
_ENCODE_WAIT_TIMEOUT = 900.0
_encode_progress: dict[str, dict] = {}
_encode_progress_ts: dict[str, float] = {}
_encode_progress_lock = threading.Lock()


def _prune_encode_progress_locked(now: float) -> None:
    stale = [
        k
        for k, v in _encode_progress.items()
        if v.get("status") == "error" and now - _encode_progress_ts.get(k, 0.0) >= _ENCODE_PROGRESS_ERROR_TTL
    ]
    for k in stale:
        _encode_progress.pop(k, None)
        _encode_progress_ts.pop(k, None)
    while len(_encode_progress) >= _MAX_ENCODE_PROGRESS_ENTRIES:
        oldest = min(_encode_progress_ts, key=_encode_progress_ts.get, default=None)
        if oldest is None:
            break
        _encode_progress.pop(oldest, None)
        _encode_progress_ts.pop(oldest, None)


def _progress_key(key: str) -> str:
    return f"ck:encode:progress:{key}"


def _set_encode_progress(key: str, value: dict) -> None:
    client = shared_client()
    if client is not None:
        ttl = _ENCODE_PROGRESS_ERROR_TTL if value.get("status") == "error" else _ENCODE_PROGRESS_ACTIVE_TTL
        client.set(_progress_key(key), json.dumps(value), px=int(ttl * 1000))
        return
    now = time.monotonic()
    with _encode_progress_lock:
        _prune_encode_progress_locked(now)
        _encode_progress[key] = value
        _encode_progress_ts[key] = now


def _get_encode_progress(key: str) -> dict | None:
    client = shared_client()
    if client is not None:
        raw = client.get(_progress_key(key))
        if raw is None:
            return None
        progress = json.loads(raw)
        # An active status with no lock holder was left behind by a dead replica.
        if progress.get("status") != "error" and not _encode_lock(key).locked():
            return None
        return progress
    with _encode_progress_lock:
        _prune_encode_progress_locked(time.monotonic())
        return _encode_progress.get(key)


def _pop_encode_progress(key: str) -> None:
    client = shared_client()
    if client is not None:
        client.delete(_progress_key(key))
        return
    with _encode_progress_lock:
        _encode_progress.pop(key, None)
        _encode_progress_ts.pop(key, None)


def set_clips_dir(path: str) -> None:
    global _clips_dir, _cache_dir
    _clips_dir = path
    _cache_dir = os.path.join(path, ".cache", "preview_videos")
    os.makedirs(_cache_dir, exist_ok=True)


_PASS_MAP = {
    "input": "Input",
    "frames": "Frames",
    "alpha": "AlphaHint",
    "fg": "Output/FG",
    "matte": "Output/Matte",
    "comp": "Output/Comp",
    "processed": "Output/Processed",
}


def _find_clip_root(clip_name: str, clips_dir: str | None = None) -> str | None:
    service = get_service()
    clips = service.scan_clips(clips_dir or _clips_dir)
    for clip in clips:
        if clip.name == clip_name:
            return clip.root_path
    return None


def _resolve_pass_dir(clip_root: str, pass_name: str) -> str:
    """Resolve the directory for a pass, handling input/frames fallback."""
    if pass_name == "input":
        frames_dir = os.path.join(clip_root, "Frames")
        input_dir = os.path.join(clip_root, "Input")
        if os.path.isdir(frames_dir) and os.listdir(frames_dir):
            return frames_dir
        elif os.path.isdir(input_dir):
            return input_dir
        raise HTTPException(status_code=404, detail="No input frames directory found")
    target = os.path.join(clip_root, _PASS_MAP[pass_name])
    if not os.path.isdir(target):
        raise HTTPException(status_code=404, detail=f"Directory not found: {_PASS_MAP[pass_name]}")
    return target


def _is_8bit_png(fpath: str, *, require_gray: bool = False) -> bool:
    """Return True if *fpath* is an 8-bit PNG that can be streamed without decoding."""
    if not fpath.lower().endswith(".png"):
        return False
    try:
        with open(fpath, "rb") as f:
            header = f.read(26)
    except OSError:
        return False
    if len(header) < 26 or header[:8] != _PNG_SIG or header[12:16] != b"IHDR":
        return False
    bit_depth, color_type = struct.unpack(">BB", header[24:26])
    if bit_depth != 8:
        return False
    if require_gray:
        return color_type == 0
    return color_type in (0, 2, 3, 4, 6)


def _compute_etag(fpath: str, variant: str = "") -> str:
    """Compute a strong ETag from file identity, size, mtime_ns, and variant."""
    st = os.stat(fpath)
    raw = f"{os.path.realpath(fpath)}:{st.st_size}:{st.st_mtime_ns}:{variant}"
    digest = hashlib.sha256(raw.encode()).hexdigest()[:24]
    return f'"{digest}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Return True when If-None-Match matches *etag* (RFC 9110 weak comparison)."""
    if not if_none_match:
        return False
    target = etag.removeprefix("W/").strip()
    for part in if_none_match.split(","):
        token = part.strip()
        if token == "*":
            return True
        if token.removeprefix("W/").strip() == target:
            return True
    return False


def _preview_headers(etag: str, cache_control: str = _PREVIEW_CACHE_CONTROL) -> dict[str, str]:
    return {
        "Cache-Control": cache_control,
        "Cloudflare-CDN-Cache-Control": "no-store",
        "ETag": etag,
        "Vary": "Cookie",
        "X-Content-Type-Options": "nosniff",
    }


def _not_modified(etag: str, cache_control: str = _PREVIEW_CACHE_CONTROL) -> Response:
    return Response(status_code=304, headers=_preview_headers(etag, cache_control))


def _frame_to_png_bytes(img: np.ndarray) -> bytes:
    if img.dtype == np.float32 or img.dtype == np.float64:
        img = (np.clip(img, 0.0, 1.0) * 255.0).astype(np.uint8)
    if img.ndim == 3 and img.shape[2] == 4:
        img_bgr = cv2.cvtColor(img, cv2.COLOR_RGBA2BGRA)
    elif img.ndim == 3 and img.shape[2] >= 3:
        img_bgr = cv2.cvtColor(img[:, :, :3], cv2.COLOR_RGB2BGR)
    elif img.ndim == 2:
        img_bgr = img
    else:
        img_bgr = img
    success, buf = cv2.imencode(".png", img_bgr)
    if not success:
        raise RuntimeError("PNG encode failed")
    return buf.tobytes()


def _to_display_uint8(img: np.ndarray) -> np.ndarray:
    """Scale an integer frame to 8 bits for display (16-bit PNG/TIFF -> uint8).

    Float frames (EXR, 0-1) are left for the callers' clip-and-scale. Without
    this, 16-bit frames reached the encoders as-is: WebP/JPEG saturate them to
    white, and the matte path's clip(0, 1) * 255 made every non-zero pixel 255.
    """
    if img.dtype == np.uint8 or img.dtype.kind == "f":
        return img
    if img.dtype == np.uint16:
        # 65535 / 257 == 255, rounding like a proper rescale
        return ((img.astype(np.uint32) + 128) // 257).astype(np.uint8)
    info = np.iinfo(img.dtype)
    scaled = (img.astype(np.float64) - info.min) / float(info.max - info.min)
    return (np.clip(scaled, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def _read_preview_image(fpath: str) -> np.ndarray | None:
    """Read an image frame as RGB or RGBA (preserving alpha on 4-channel EXR/PNG)."""
    if fpath.lower().endswith(".exr"):
        os.environ["OPENCV_IO_ENABLE_OPENEXR"] = "1"
        img = cv2.imread(fpath, cv2.IMREAD_UNCHANGED)
        if img is None:
            return None
        if img.ndim == 3 and img.shape[2] == 4:
            return np.maximum(cv2.cvtColor(img, cv2.COLOR_BGRA2RGBA), 0.0).astype(np.float32)
        if img.ndim == 3 and img.shape[2] >= 3:
            return np.maximum(cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2RGB), 0.0).astype(np.float32)
        return np.maximum(img, 0.0).astype(np.float32)
    if fpath.lower().endswith(".png"):
        img = cv2.imread(fpath, cv2.IMREAD_UNCHANGED)
        if img is None:
            return None
        img = _to_display_uint8(img)
        if img.ndim == 3 and img.shape[2] == 4:
            return cv2.cvtColor(img, cv2.COLOR_BGRA2RGBA)
        if img.ndim == 3 and img.shape[2] >= 3:
            return cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2RGB)
        return img
    return read_image_frame(fpath)


# --- Single frame preview ---


def _nearest_allowed_size(size: int) -> int:
    return min(_ALLOWED_MAX_EDGES, key=lambda s: abs(s - size))


def _resolve_tier_and_format(
    max_edge: int | None,
    width: int | None,
    fmt: str | None,
) -> tuple[int | None, str]:
    """Validate and normalize multi-res query parameters."""
    if fmt is not None:
        norm_fmt = fmt.strip().lower()
        if norm_fmt == "jpeg":
            norm_fmt = "jpg"
        if norm_fmt not in _ALLOWED_FORMATS:
            raise HTTPException(status_code=400, detail=f"Unsupported fmt '{fmt}'. Valid: {list(_ALLOWED_FORMATS)}")
    else:
        norm_fmt = ""

    resolved_max: int | None = None
    if max_edge is not None:
        if max_edge not in _ALLOWED_MAX_EDGES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported max '{max_edge}'. Valid: {list(_ALLOWED_MAX_EDGES)}",
            )
        resolved_max = max_edge
    elif width is not None and width > 0:
        resolved_max = _nearest_allowed_size(width)

    if not norm_fmt:
        norm_fmt = "webp" if resolved_max is not None else "png"
    return resolved_max, norm_fmt


def _resize_max_edge(img: np.ndarray, max_edge: int | None) -> np.ndarray:
    """Downscale image so its longest edge is at most *max_edge*. No-op if larger than image."""
    if max_edge is None or max_edge <= 0:
        return img
    h, w = img.shape[:2]
    longest = max(h, w)
    if max_edge >= longest:
        return img
    scale = max_edge / longest
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    return cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)


def _encode_preview_bytes(img: np.ndarray, fmt: str, *, max_edge: int | None = None, is_matte: bool = False) -> bytes:
    """Encode an RGB/RGBA/gray image array to WebP, JPEG, or PNG bytes."""
    if img.dtype == np.float32 or img.dtype == np.float64:
        img = (np.clip(img, 0.0, 1.0) * 255.0).astype(np.uint8)
    if fmt == "png" and not is_matte:
        return _frame_to_png_bytes(img)

    if is_matte:
        cv_img = img
    elif img.ndim == 3 and img.shape[2] == 4:
        cv_img = cv2.cvtColor(img, cv2.COLOR_RGBA2BGRA)
    elif img.ndim == 3 and img.shape[2] >= 3:
        cv_img = cv2.cvtColor(img[:, :, :3], cv2.COLOR_RGB2BGR)
    else:
        cv_img = img

    if fmt == "webp":
        quality = 85 if is_matte or max_edge is None else (80 if max_edge >= 1280 else 78)
        ok, buf = cv2.imencode(".webp", cv_img, [cv2.IMWRITE_WEBP_QUALITY, quality])
    elif fmt == "jpg":
        bgr = cv_img[:, :, :3] if cv_img.ndim == 3 and cv_img.shape[2] == 4 else cv_img
        ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 82])
    else:
        ok, buf = cv2.imencode(".png", cv_img)
    if not ok:
        raise RuntimeError(f"{fmt.upper()} encode failed")
    return buf.tobytes()


def _compute_video_etag(fpath: str, size: int, key: str) -> str:
    """Compute a video ETag independent of mtime so LRU touch never busts 304."""
    # The cache key already changes when source inputs change.
    raw = f"{os.path.realpath(fpath)}:{size}:video:{key}"
    digest = hashlib.sha256(raw.encode()).hexdigest()[:24]
    return f'"{digest}"'


def _prune_stale_thumbs(thumb_pass_dir: str, keep_rev: str) -> None:
    """Remove cached thumbnails from previous revisions of the same pass."""
    try:
        for entry in os.listdir(thumb_pass_dir):
            if entry.startswith("."):
                continue
            stem, _ = os.path.splitext(entry)
            if stem == keep_rev:
                continue
            stale = os.path.join(thumb_pass_dir, entry)
            if os.path.isfile(stale):
                _remove_file_quiet(stale)
    except OSError:
        logger.debug("Failed to prune stale thumbnails under %s", thumb_pass_dir, exc_info=True)


def _prune_stale_revs(pass_cache_dir: str, keep_rev: str) -> None:
    """Remove cached preview directories from previous revisions of the same pass."""
    try:
        for entry in os.listdir(pass_cache_dir):
            if entry == keep_rev or entry.startswith("."):
                continue
            stale = os.path.join(pass_cache_dir, entry)
            if os.path.isdir(stale):
                shutil.rmtree(stale, ignore_errors=True)
    except OSError:
        logger.debug("Failed to prune stale preview cache under %s", pass_cache_dir, exc_info=True)


def _is_thumbnail_request(frame: int, max_edge: int | None) -> bool:
    return frame == 0 and max_edge == 512


def _thumb_cache_path(clip_root: str, pass_name: str, rev: str, fmt: str) -> str:
    ext, _ = _FORMAT_META[fmt]
    return os.path.join(clip_root, PREVIEW_CACHE_DIRNAME, THUMBS_DIRNAME, pass_name, f"{rev}.{ext}")


def _preview_cache_path(clip_root: str, pass_name: str, rev: str, max_edge: int | None, frame: int, fmt: str) -> str:
    tier = str(max_edge) if max_edge is not None else "full"
    ext, _ = _FORMAT_META[fmt]
    return os.path.join(clip_root, PREVIEW_CACHE_DIRNAME, pass_name, rev, tier, f"{frame:06d}.{ext}")


def _write_cache_atomic(
    cache_path: str,
    data: bytes,
    prune_dir: str,
    rev: str,
    *,
    is_thumb: bool = False,
) -> None:
    target_dir = os.path.dirname(cache_path)
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=os.path.splitext(cache_path)[1], dir=target_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_path, cache_path)
    except Exception:
        _remove_file_quiet(tmp_path)
        raise
    if is_thumb:
        _prune_stale_thumbs(prune_dir, rev)
    else:
        _prune_stale_revs(prune_dir, rev)


def _render_frame_bytes(fpath: str, pass_name: str, max_edge: int | None, fmt: str) -> bytes:
    is_matte = pass_name == "matte"
    if is_matte:
        os.environ["OPENCV_IO_ENABLE_OPENEXR"] = "1"
        img = cv2.imread(fpath, cv2.IMREAD_ANYDEPTH | cv2.IMREAD_UNCHANGED)
        if img is None:
            raise HTTPException(status_code=500, detail="Failed to read matte frame")
        if img.ndim == 3:
            img = img[:, :, 0]
        img = _to_display_uint8(img)
        if img.dtype != np.uint8:
            img = (np.clip(img, 0.0, 1.0) * 255.0).astype(np.uint8)
        img = _resize_max_edge(img, max_edge)
        return _encode_preview_bytes(img, fmt, max_edge=max_edge, is_matte=True)

    img = _read_preview_image(fpath)
    if img is None:
        raise HTTPException(status_code=500, detail="Failed to read frame")
    img = _resize_max_edge(img, max_edge)
    return _encode_preview_bytes(img, fmt, max_edge=max_edge, is_matte=False)


def generate_clip_thumbnail(clip_root: str, pass_name: str = "input", frame: int = 0) -> str | None:
    """Generate and cache the 512px max-edge WebP thumbnail for *clip_root*."""
    try:
        target_dir = _resolve_pass_dir(clip_root, pass_name)
    except HTTPException:
        return None
    files = natsorted([f for f in os.listdir(target_dir) if is_image_file(f)])
    if not files or frame < 0 or frame >= len(files):
        return None
    rev = compute_pass_preview_rev(target_dir)
    if not rev:
        return None
    is_thumb = _is_thumbnail_request(frame, 512)
    if is_thumb:
        cache_path = _thumb_cache_path(clip_root, pass_name, rev, "webp")
        prune_dir = os.path.join(clip_root, PREVIEW_CACHE_DIRNAME, THUMBS_DIRNAME, pass_name)
    else:
        cache_path = _preview_cache_path(clip_root, pass_name, rev, 512, frame, "webp")
        prune_dir = os.path.join(clip_root, PREVIEW_CACHE_DIRNAME, pass_name)
    if os.path.isfile(cache_path):
        return cache_path
    fpath = os.path.join(target_dir, files[frame])
    data = _render_frame_bytes(fpath, pass_name, 512, "webp")
    _write_cache_atomic(cache_path, data, prune_dir, rev, is_thumb=is_thumb)
    return cache_path


@router.get("/{clip_name}/{pass_name}/{frame:int}")
def get_preview_frame(
    clip_name: str,
    pass_name: str,
    frame: int,
    request: Request,
    width: int | None = None,
    max: int | None = Query(None, alias="max"),
    fmt: str | None = None,
    rev: str | None = None,
):
    if pass_name not in _PASS_MAP:
        raise HTTPException(status_code=400, detail=f"Unknown pass: {pass_name}. Valid: {list(_PASS_MAP.keys())}")
    if rev is not None and not _REV_RE.match(rev):
        raise HTTPException(status_code=400, detail="Invalid rev parameter")

    max_edge, norm_fmt = _resolve_tier_and_format(max, width, fmt)
    _, media_type = _FORMAT_META[norm_fmt]

    clip_root = _find_clip_root(clip_name, resolve_clips_dir(request))
    if clip_root is None:
        raise HTTPException(status_code=404, detail=f"Clip '{clip_name}' not found")

    target_dir = _resolve_pass_dir(clip_root, pass_name)
    files = natsorted([f for f in os.listdir(target_dir) if is_image_file(f)])
    if not files:
        raise HTTPException(status_code=404, detail=f"No frames in {pass_name}")
    if frame < 0 or frame >= len(files):
        raise HTTPException(status_code=404, detail=f"Frame {frame} out of range (0-{len(files) - 1})")

    fpath = os.path.join(target_dir, files[frame])
    current_rev = compute_pass_preview_rev(target_dir)
    cache_control = (
        _PREVIEW_IMMUTABLE_CACHE_CONTROL if (rev and current_rev and rev == current_rev) else _PREVIEW_CACHE_CONTROL
    )
    tier_label = str(max_edge) if max_edge is not None else "full"
    variant = f"{pass_name}:{current_rev}:{tier_label}:{norm_fmt}"
    try:
        etag = _compute_etag(fpath, variant)
    except OSError as e:
        raise HTTPException(status_code=404, detail="Frame not found") from e
    headers = _preview_headers(etag, cache_control)

    if _etag_matches(request.headers.get("if-none-match"), etag):
        return _not_modified(etag, cache_control)

    # Fast path: stream stored 8-bit PNGs directly when full-res PNG is requested.
    if max_edge is None and norm_fmt == "png" and _is_8bit_png(fpath, require_gray=(pass_name == "matte")):
        return FileResponse(fpath, media_type="image/png", headers=headers)

    # Skip caching full-res EXR/transcoded renders on disk to avoid doubling storage.
    if max_edge is None:
        data = _render_frame_bytes(fpath, pass_name, None, norm_fmt)
        return Response(content=data, media_type=media_type, headers=headers)

    # Disk cache path for resized previews (thumbnails stored outside eviction).
    is_thumb = _is_thumbnail_request(frame, max_edge)
    if is_thumb:
        cache_path = _thumb_cache_path(clip_root, pass_name, current_rev, norm_fmt)
        prune_dir = os.path.join(clip_root, PREVIEW_CACHE_DIRNAME, THUMBS_DIRNAME, pass_name)
    else:
        cache_path = _preview_cache_path(clip_root, pass_name, current_rev, max_edge, frame, norm_fmt)
        prune_dir = os.path.join(clip_root, PREVIEW_CACHE_DIRNAME, pass_name)

    if current_rev:
        try:
            with open(cache_path, "rb") as f:
                cached = f.read()
        except FileNotFoundError:
            cached = None
        except OSError:
            logger.debug("Failed to read preview cache %s", cache_path, exc_info=True)
            cached = None
        if cached is not None:
            if not is_thumb:
                touch_cache_file(cache_path)
            return Response(content=cached, media_type=media_type, headers=headers)

    data = _render_frame_bytes(fpath, pass_name, max_edge, norm_fmt)
    if current_rev:
        try:
            _write_cache_atomic(cache_path, data, prune_dir, current_rev, is_thumb=is_thumb)
        except OSError:
            logger.warning("Failed to write preview cache %s", cache_path, exc_info=True)
    return Response(content=data, media_type=media_type, headers=headers)


# --- Video preview (stitched MP4) ---


def _encode_lock(key: str) -> SharedLock:
    """Lock preventing concurrent ffmpeg encodes of one cache key on any replica."""
    return SharedLock(f"encode:{key}", timeout=_ENCODE_WAIT_TIMEOUT)


def _ffmpeg_available() -> bool:
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=5)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _cache_key(clip_root: str, pass_name: str) -> str:
    """Generate a cache key based on directory path and modification time."""
    target_dir = _resolve_pass_dir(clip_root, pass_name)
    files = [f for f in os.listdir(target_dir) if is_image_file(f)]
    # Hash based on dir path, file count, and newest mtime
    newest = max((os.path.getmtime(os.path.join(target_dir, f)) for f in files), default=0)
    raw = f"{target_dir}:{len(files)}:{newest}"
    return hashlib.md5(raw.encode()).hexdigest()[:12]


@router.get("/{clip_name}/{pass_name}/video/progress")
def get_video_progress(clip_name: str, pass_name: str, request: Request, fps: int = Query(24, ge=1, le=120)):
    """Check video encode progress. Returns status, current frame, total frames."""
    clip_root = _find_clip_root(clip_name, resolve_clips_dir(request))
    if clip_root is None:
        return {"status": "error", "detail": "Clip not found"}

    key = _cache_key(clip_root, pass_name)
    cache_path = os.path.join(_cache_dir, f"{clip_name}_{pass_name}_{key}.mp4")

    if os.path.isfile(cache_path):
        return {"status": "ready"}

    progress = _get_encode_progress(key)
    if progress is None:
        return {"status": "idle"}
    return progress


def _serve_video_file(request: Request, cache_path: str, clip_name: str, pass_name: str, key: str) -> Response:
    touch_cache_file(cache_path)
    try:
        st = os.stat(cache_path)
    except OSError as e:
        raise HTTPException(status_code=404, detail="Preview video not found") from e
    etag = _compute_video_etag(cache_path, st.st_size, key)
    headers = _preview_headers(etag)
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return _not_modified(etag)
    return FileResponse(
        cache_path,
        media_type="video/mp4",
        filename=f"{clip_name}_{pass_name}.mp4",
        headers=headers,
        stat_result=st,
    )


@router.get("/{clip_name}/{pass_name}/video")
def get_preview_video(clip_name: str, pass_name: str, request: Request, fps: int = Query(24, ge=1, le=120)):
    """Stitch frames into an MP4 for smooth browser playback. Cached."""
    if not _ffmpeg_available():
        raise HTTPException(status_code=503, detail="ffmpeg not available — cannot generate preview video")

    if pass_name not in _PASS_MAP:
        raise HTTPException(status_code=400, detail=f"Unknown pass: {pass_name}")

    clip_root = _find_clip_root(clip_name, resolve_clips_dir(request))
    if clip_root is None:
        raise HTTPException(status_code=404, detail=f"Clip '{clip_name}' not found")

    target_dir = _resolve_pass_dir(clip_root, pass_name)
    files = natsorted([f for f in os.listdir(target_dir) if is_image_file(f)])
    if not files:
        raise HTTPException(status_code=404, detail=f"No frames in {pass_name}")

    # Check cache
    key = _cache_key(clip_root, pass_name)
    cache_path = os.path.join(_cache_dir, f"{clip_name}_{pass_name}_{key}.mp4")

    if os.path.isfile(cache_path):
        return _serve_video_file(request, cache_path, clip_name, pass_name, key)

    # Serialize encodes per cache key to prevent duplicate ffmpeg processes
    encode_lock = _encode_lock(key)
    if not encode_lock.acquire(timeout=0.1):
        # Another request is encoding this exact video — wait for it
        if not encode_lock.acquire():
            raise HTTPException(
                status_code=503,
                detail="This preview is still being encoded; try again shortly",
                headers={"Retry-After": "30"},
            )
        encode_lock.release()
        if os.path.isfile(cache_path):
            return _serve_video_file(request, cache_path, clip_name, pass_name, key)
        raise HTTPException(status_code=500, detail="Concurrent encode failed")

    if os.path.isfile(cache_path):
        # Finished by another request between the cache check and the lock
        encode_lock.release()
        return _serve_video_file(request, cache_path, clip_name, pass_name, key)

    total_frames = len(files)
    _set_encode_progress(key, {"status": "encoding", "current": 0, "total": total_frames})

    concat_path = os.path.join(_cache_dir, f"{key}_concat.txt")
    # Encode beside the target so nobody is served a half-written file
    part_path = f"{cache_path[: -len('.mp4')]}.{uuid.uuid4().hex}.part.mp4"
    try:
        with open(concat_path, "w") as f:
            for fname in files:
                fpath = os.path.join(target_dir, fname)
                # Escape special chars for ffmpeg concat format (backslash, single quote, newline)
                escaped = fpath.replace("\\", "\\\\").replace("'", "'\\''").replace("\n", "")
                f.write(f"file '{escaped}'\n")
                f.write(f"duration {1 / fps}\n")

        is_exr = files[0].lower().endswith(".exr")

        if is_exr:
            with tempfile.TemporaryDirectory() as tmpdir:
                for i, fname in enumerate(files):
                    fpath = os.path.join(target_dir, fname)
                    img = read_image_frame(fpath)
                    if img is not None:
                        out = (np.clip(img, 0.0, 1.0) * 255.0).astype(np.uint8)
                        out_bgr = cv2.cvtColor(out, cv2.COLOR_RGB2BGR)
                        cv2.imwrite(os.path.join(tmpdir, f"{i:06d}.png"), out_bgr)
                    _set_encode_progress(key, {"status": "encoding", "current": i + 1, "total": total_frames})

                _set_encode_progress(key, {"status": "stitching", "current": total_frames, "total": total_frames})

                cmd = [
                    "ffmpeg",
                    "-y",
                    "-framerate",
                    str(fps),
                    "-i",
                    os.path.join(tmpdir, "%06d.png"),
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-crf",
                    "23",
                    "-movflags",
                    "+faststart",
                    part_path,
                ]
                result = subprocess.run(cmd, capture_output=True, timeout=300)
                if result.returncode != 0:
                    raise RuntimeError(result.stderr.decode()[-300:])
        else:
            _set_encode_progress(key, {"status": "stitching", "current": total_frames, "total": total_frames})
            cmd = [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                concat_path,
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "23",
                "-movflags",
                "+faststart",
                part_path,
            ]
            result = subprocess.run(cmd, capture_output=True, timeout=300)
            if result.returncode != 0:
                raise RuntimeError(result.stderr.decode()[-300:])

        os.replace(part_path, cache_path)
        _pop_encode_progress(key)

    except Exception as e:
        logger.error(f"Video stitch failed: {e}")
        _set_encode_progress(key, {"status": "error", "detail": "Video encoding failed"})
        raise HTTPException(status_code=500, detail="Failed to create preview video") from e
    finally:
        encode_lock.release()
        _remove_file_quiet(part_path)
        if os.path.isfile(concat_path):
            os.unlink(concat_path)

    return _serve_video_file(request, cache_path, clip_name, pass_name, key)


# --- Download (ZIP) with per-user throttling ---

_MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("CK_MAX_CONCURRENT_DOWNLOADS", "2"))
_DOWNLOAD_RATE_BYTES = int(os.environ.get("CK_DOWNLOAD_RATE_BYTES", str(10 * 1024 * 1024)))  # 10 MB/s default
_DOWNLOAD_SLOT_TIMEOUT = 600  # without Redis: auto-release after 10 minutes
_download_semaphore = SharedSemaphore("download", local_timeout=_DOWNLOAD_SLOT_TIMEOUT)


def _acquire_download_slot(user_id: str) -> str:
    """Acquire a download slot and return its token. Raises 429 if limit exceeded."""
    slot_id = _download_semaphore.acquire(user_id, _MAX_CONCURRENT_DOWNLOADS)
    if slot_id is None:
        raise HTTPException(
            status_code=429,
            detail=f"Too many concurrent downloads (max {_MAX_CONCURRENT_DOWNLOADS}). "
            "Wait for current downloads to finish.",
        )
    return slot_id


def _release_download_slot(user_id: str, slot_id: str) -> None:
    """Release the specific download slot identified by *slot_id*."""
    _download_semaphore.release(user_id, slot_id)


def _remove_file_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.debug("Failed to remove temporary download file %s", path, exc_info=True)


async def _throttled_file_stream(path: str, chunk_size: int = 256 * 1024):
    """Stream a file with rate limiting. Uses larger chunks for throughput."""
    bytes_this_second = 0
    second_start = time.monotonic()
    loop = asyncio.get_running_loop()
    f = open(path, "rb")  # noqa: SIM115
    try:
        while True:
            # Read in executor to avoid blocking the event loop
            chunk = await loop.run_in_executor(None, f.read, chunk_size)
            if not chunk:
                break
            yield chunk
            bytes_this_second += len(chunk)
            now = time.monotonic()
            elapsed = now - second_start
            if elapsed < 1.0 and bytes_this_second >= _DOWNLOAD_RATE_BYTES:
                await asyncio.sleep(1.0 - elapsed)
                bytes_this_second = 0
                second_start = time.monotonic()
            elif elapsed >= 1.0:
                bytes_this_second = 0
                second_start = now
    finally:
        f.close()


@router.get("/{clip_name}/{pass_name}/download")
def download_pass(clip_name: str, pass_name: str, request: Request):
    """Download all frames for a pass as a ZIP file."""
    if pass_name not in _PASS_MAP:
        raise HTTPException(status_code=400, detail=f"Unknown pass: {pass_name}")

    clips_dir = resolve_clips_dir(request)
    clip_root = _find_clip_root(clip_name, clips_dir)
    if clip_root is None:
        raise HTTPException(status_code=404, detail=f"Clip '{clip_name}' not found")

    target_dir = _resolve_pass_dir(clip_root, pass_name)
    files = natsorted(
        f for f in os.listdir(target_dir) if not f.startswith(".") and os.path.isfile(os.path.join(target_dir, f))
    )
    if not files:
        raise HTTPException(status_code=404, detail=f"No files in {pass_name}")

    zip_name = f"{clip_name}_{pass_name}.zip"

    # Build ZIP in a per-request unique temp file inside an org-scoped dir
    # so concurrent requests and different orgs sharing clip names never collide.
    org_key = hashlib.sha256(os.path.realpath(clips_dir).encode()).hexdigest()[:16]
    org_dl_dir = os.path.join(_cache_dir, "downloads", org_key)
    os.makedirs(org_dl_dir, exist_ok=True)
    fd, zip_path = tempfile.mkstemp(prefix="dl_", suffix=".zip", dir=org_dl_dir)
    os.close(fd)
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for fname in files:
                fpath = os.path.join(target_dir, fname)
                zf.write(fpath, arcname=os.path.join(pass_name, fname))
    except Exception as e:
        _remove_file_quiet(zip_path)
        raise HTTPException(status_code=500, detail="Failed to create ZIP") from e

    file_size = os.path.getsize(zip_path)

    # Acquire download slot AFTER ZIP is built (only held during streaming)
    from ..auth import AUTH_ENABLED, get_current_user

    user_id = "anonymous"
    if AUTH_ENABLED:
        user = get_current_user(request)
        if user:
            user_id = user.user_id
    try:
        slot_id = _acquire_download_slot(user_id)
    except Exception:
        _remove_file_quiet(zip_path)
        raise

    async def stream_and_release():
        try:
            # Renew only once streaming starts, so an unstarted response expires
            _download_semaphore.keep_alive(user_id, slot_id)
            async for chunk in _throttled_file_stream(zip_path):
                yield chunk
        finally:
            _release_download_slot(user_id, slot_id)
            _remove_file_quiet(zip_path)

    return StreamingResponse(
        stream_and_release(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{zip_name}"',
            "Content-Length": str(file_size),
            "Cache-Control": "private, no-store",
            "Cloudflare-CDN-Cache-Control": "no-store",
            "Vary": "Cookie",
            "X-Content-Type-Options": "nosniff",
        },
    )
