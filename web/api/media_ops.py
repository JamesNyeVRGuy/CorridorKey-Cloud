"""Image decoding and rendering of untrusted files.

These functions run inside the media sandbox (or in-process when the sandbox
is disabled for local development). Keep this module free of web and database
imports.
"""

from __future__ import annotations

import os

os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")

import cv2
import numpy as np

from backend.frame_io import read_image_frame

from .media_validate import InvalidMedia, Limits, image_size


def frame_to_png_bytes(img: np.ndarray) -> bytes:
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
        return frame_to_png_bytes(img)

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


def render_preview(path: str, limits: Limits, *, matte: bool, max_edge: int | None, fmt: str) -> bytes:
    image_size(path, limits)
    if matte:
        img = cv2.imread(path, cv2.IMREAD_ANYDEPTH | cv2.IMREAD_UNCHANGED)
        if img is None:
            raise InvalidMedia("Failed to read matte frame", 500)
        if img.ndim == 3:
            img = img[:, :, 0]
        img = _to_display_uint8(img)
        if img.dtype != np.uint8:
            img = (np.clip(img, 0.0, 1.0) * 255.0).astype(np.uint8)
        img = _resize_max_edge(img, max_edge)
        return _encode_preview_bytes(img, fmt, max_edge=max_edge, is_matte=True)

    img = _read_preview_image(path)
    if img is None:
        raise InvalidMedia("Failed to read frame", 500)
    img = _resize_max_edge(img, max_edge)
    return _encode_preview_bytes(img, fmt, max_edge=max_edge, is_matte=False)


def video_frame_png(path: str, limits: Limits) -> bytes | None:
    """8-bit PNG of one EXR frame for the preview video encode; None if unreadable."""
    image_size(path, limits)
    img = read_image_frame(path)
    if img is None:
        return None
    out = (np.clip(img, 0.0, 1.0) * 255.0).astype(np.uint8)
    ok, buf = cv2.imencode(".png", cv2.cvtColor(out, cv2.COLOR_RGB2BGR))
    if not ok:
        raise RuntimeError("PNG encode failed")
    return buf.tobytes()


def alpha_frame(path: str, limits: Limits, *, ext: str, max_pixels: int) -> np.ndarray:
    """Decode one uploaded alpha hint frame to 8-bit grayscale."""
    width, height = image_size(path, limits, ext)
    if width * height > max_pixels:
        raise InvalidMedia("Alpha hint image dimensions exceed the maximum pixel count", 413)
    if ext != ".exr":
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = max_pixels
        try:
            with Image.open(path):
                pass
        except Exception as exc:
            raise InvalidMedia("Alpha hint content is not a supported image", 400) from exc
    image = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    if image is None:
        raise InvalidMedia("Alpha hint content is not a supported image", 400)
    if image.shape[0] * image.shape[1] > max_pixels:
        raise InvalidMedia("Alpha hint image dimensions exceed the maximum pixel count", 413)
    if image.ndim == 3:
        image = image[:, :, 3] if image.shape[2] == 4 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if image.ndim != 2:
        raise InvalidMedia("Alpha hint must contain grayscale or color images", 400)
    if image.dtype != np.uint8:
        if image.dtype == np.uint16:
            image = image.astype(np.float32) / 65535.0
        else:
            image = image.astype(np.float32)
            if np.nanmax(image) > 1.0:
                image /= np.nanmax(image)
        image = np.clip(image, 0, 1).astype(np.float32) * 255
        image = image.astype(np.uint8)
    return image


def frame_psnr(path: str, limits: Limits, *, other: str) -> float | None:
    """PSNR between two frames; None if they cannot be compared."""
    image_size(path, limits)
    image_size(other, limits)
    a = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    b = cv2.imread(other, cv2.IMREAD_UNCHANGED)
    if a is None or b is None or a.shape != b.shape:
        return None
    if np.issubdtype(a.dtype, np.floating) or np.issubdtype(b.dtype, np.floating):
        # EXR: values sit around 0-1 and highlights are unbounded. Compare the
        # visible range; NaN or infinity can't be scored, so it never matches.
        if not (np.isfinite(a).all() and np.isfinite(b).all()):
            return None
        a, b, max_val = np.clip(a, 0.0, 1.0), np.clip(b, 0.0, 1.0), 1.0
    else:
        max_val = 255.0 if a.dtype == np.uint8 else 65535.0
    mse = np.mean((a.astype(float) - b.astype(float)) ** 2)
    if mse == 0:
        return float("inf")
    return float(10 * np.log10(max_val**2 / mse))


def video_frame_count(path: str, limits: Limits) -> int:
    """Frame count as OpenCV reports it."""
    cap = cv2.VideoCapture(path)
    try:
        return int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) if cap.isOpened() else 0
    finally:
        cap.release()


OPS = {
    "render_preview": render_preview,
    "video_frame_png": video_frame_png,
    "alpha_frame": alpha_frame,
    "frame_psnr": frame_psnr,
    "video_frame_count": video_frame_count,
}
