"""Preview cache retention, size cap, and thumbnail helpers.

Manages two cache locations:
- ``<clip_root>/.preview_cache/`` (per-clip resized frame previews;
  ``_thumbs/<pass>/<rev>.<ext>`` holds clip-lifetime thumbnails that the
  eviction sweep never deletes).
- ``<base_clips_dir>/.cache/preview_videos/`` (stitched MP4 previews;
  ``downloads/`` holds in-flight ZIPs and is skipped by the sweep).
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

PREVIEW_CACHE_DIRNAME = ".preview_cache"
THUMBS_DIRNAME = "_thumbs"
OUTPUT_PASSES = ("fg", "matte", "comp", "processed")

DEFAULT_TTL_DAYS = 7.0
DEFAULT_MAX_GB = 20.0
MTIME_TOUCH_INTERVAL_SECONDS = 3600.0
_CAP_TARGET_RATIO = 0.9
_GIB = 1024**3
_MAX_SCAN_DEPTH = 6
_TMP_MIN_AGE_SECONDS = 3600.0
_ORPHAN_GRACE_SECONDS = 86400.0

_ASSET_DIR_NAMES = frozenset({"Frames", "Input", "Source", "Output", "AlphaHint", "VideoMamaMaskHint"})
_PASS_NAMES_RE = "input|frames|alpha|fg|matte|comp|processed"
_VIDEO_CACHE_RE = re.compile(rf"^(.+)_({_PASS_NAMES_RE})_[0-9a-f]{{12}}\.mp4$")


@dataclass(frozen=True)
class SweepResult:
    expired_removed: int = 0
    orphan_videos_removed: int = 0
    lru_removed: int = 0
    bytes_freed: int = 0
    empty_dirs_removed: int = 0
    remaining_bytes: int = 0


def _parse_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        logger.warning("Invalid value %r for %s; using default %s", raw, name, default)
        return default
    if not math.isfinite(value):
        logger.warning("Non-finite value %r for %s; using default %s", raw, name, default)
        return default
    return value


def get_preview_cache_ttl_seconds() -> float | None:
    """Return TTL in seconds from CK_PREVIEW_CACHE_TTL_DAYS, or None if disabled (<= 0)."""
    days = _parse_float_env("CK_PREVIEW_CACHE_TTL_DAYS", DEFAULT_TTL_DAYS)
    if days <= 0:
        return None
    return days * 86400.0


def get_preview_cache_max_bytes() -> int | None:
    """Return cap in bytes from CK_PREVIEW_CACHE_MAX_GB, or None if disabled (<= 0)."""
    gb = _parse_float_env("CK_PREVIEW_CACHE_MAX_GB", DEFAULT_MAX_GB)
    if gb <= 0:
        return None
    return int(gb * _GIB)


def touch_cache_file(
    path: str,
    *,
    now: float | None = None,
    min_interval: float = MTIME_TOUCH_INTERVAL_SECONDS,
) -> bool:
    """Bump *path* mtime to *now* if older than *min_interval* seconds.

    Swallows OSError (e.g. concurrent eviction) with debug logging.
    """
    ts = time.time() if now is None else now
    try:
        st = os.stat(path)
        if ts - st.st_mtime < min_interval:
            return False
        os.utime(path, (ts, ts))
        return True
    except OSError:
        logger.debug("Failed to touch preview cache file %s", path, exc_info=True)
        return False


def _dir_size_no_follow(path: str) -> int:
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        logger.debug("Failed to stat %s", entry.path, exc_info=True)
        except OSError:
            logger.debug("Failed to scan %s", current, exc_info=True)
    return total


def _has_symlink_between(base: str, path: str) -> bool:
    """Return True if *path* or any component below *base* is a symlink."""
    abs_base = os.path.abspath(base)
    abs_path = os.path.abspath(path)
    try:
        rel = os.path.relpath(abs_path, abs_base)
    except ValueError:
        return True
    if rel == ".":
        return False
    cur = abs_base
    for part in rel.split(os.sep):
        if part in ("", "."):
            continue
        if part == "..":
            return True
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return True
    return False


def remove_output_preview_caches(clip_root: str, *, base_clips_dir: str | None = None) -> int:
    """Remove cached previews and thumbnails for output passes only.

    Leaves ``input`` (and non-output passes like ``frames`` / ``alpha``) intact.
    Refuses symlinked roots, symlinked ``.preview_cache``, or clip roots outside
    *base_clips_dir* when supplied. Returns bytes freed.
    """
    if not clip_root or os.path.islink(clip_root):
        return 0
    real_clip_root = os.path.realpath(clip_root)
    if base_clips_dir is not None:
        if os.path.islink(base_clips_dir) or _has_symlink_between(base_clips_dir, clip_root):
            return 0
        real_base = os.path.realpath(base_clips_dir)
        try:
            if os.path.commonpath([real_base, real_clip_root]) != real_base or real_clip_root == real_base:
                return 0
        except ValueError:
            return 0

    cache_root = os.path.join(clip_root, PREVIEW_CACHE_DIRNAME)
    if os.path.islink(cache_root) or not os.path.isdir(cache_root):
        return 0
    real_cache_root = os.path.realpath(cache_root)
    if os.path.dirname(real_cache_root) != real_clip_root or os.path.basename(real_cache_root) != PREVIEW_CACHE_DIRNAME:
        return 0

    freed = 0
    targets: list[tuple[str, str]] = [(os.path.join(real_cache_root, p), real_cache_root) for p in OUTPUT_PASSES]
    thumbs_root = os.path.join(real_cache_root, THUMBS_DIRNAME)
    if not os.path.islink(thumbs_root) and os.path.isdir(thumbs_root):
        real_thumbs_root = os.path.realpath(thumbs_root)
        if os.path.dirname(real_thumbs_root) == real_cache_root:
            targets.extend((os.path.join(real_thumbs_root, p), real_thumbs_root) for p in OUTPUT_PASSES)

    for target, expected_parent in targets:
        if os.path.islink(target) or not os.path.isdir(target):
            continue
        if os.path.dirname(os.path.realpath(target)) != expected_parent:
            continue
        freed += _dir_size_no_follow(target)
        try:
            # shutil.rmtree removes symlink entries without following them.
            shutil.rmtree(target)
        except OSError:
            logger.debug("Failed to remove output preview cache %s", target, exc_info=True)
    return freed


def _remove_file(path: str) -> bool:
    try:
        os.unlink(path)
        return True
    except OSError:
        logger.debug("Failed to remove preview cache file %s", path, exc_info=True)
        return False


def _discover_clips_and_caches(base_clips_dir: str) -> tuple[list[str], set[str]]:
    """Return (preview_cache_dirs, known_clip_names) without following symlinks."""
    from backend.project import get_display_name

    cache_dirs: list[str] = []
    clip_names: set[str] = set()
    stack: list[tuple[str, int]] = [(base_clips_dir, 0)]

    while stack:
        dirpath, depth = stack.pop()
        is_clip_root = False
        has_manifest = False
        subdirs: list[str] = []
        try:
            with os.scandir(dirpath) as it:
                for entry in it:
                    try:
                        name = entry.name
                        if name == PREVIEW_CACHE_DIRNAME and entry.is_dir(follow_symlinks=False):
                            cache_dirs.append(entry.path)
                            is_clip_root = True
                            continue
                        if name.startswith("."):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if name in _ASSET_DIR_NAMES:
                                is_clip_root = True
                            elif depth < _MAX_SCAN_DEPTH:
                                subdirs.append(entry.path)
                        elif name in ("clip.json", "project.json") and entry.is_file(follow_symlinks=False):
                            has_manifest = True
                    except OSError:
                        logger.debug("Skipping unreadable entry under %s", dirpath, exc_info=True)
        except OSError:
            logger.debug("Failed to scan directory %s", dirpath, exc_info=True)
            continue

        if is_clip_root and dirpath != base_clips_dir:
            clip_names.add(os.path.basename(dirpath))
            if has_manifest:
                try:
                    clip_names.add(get_display_name(dirpath))
                except Exception:
                    logger.debug("Failed to read display name for %s", dirpath, exc_info=True)

        stack.extend((d, depth + 1) for d in subdirs)

    return cache_dirs, clip_names


def _collect_frame_cache_entries(cache_dir: str, now: float) -> list[tuple[str, float, int]]:
    """Collect (path, mtime, size) for non-thumbnail files inside one .preview_cache dir."""
    items: list[tuple[str, float, int]] = []
    stack = [cache_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if current == cache_dir and entry.name == THUMBS_DIRNAME:
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            if entry.name.startswith(".tmp_") and now - st.st_mtime < _TMP_MIN_AGE_SECONDS:
                                continue
                            items.append((entry.path, st.st_mtime, st.st_size))
                    except OSError:
                        logger.debug("Failed to stat cache entry %s", entry.path, exc_info=True)
        except OSError:
            logger.debug("Failed to scan cache directory %s", current, exc_info=True)
    return items


def _prune_empty_cache_dirs(cache_dir: str) -> int:
    """Remove empty pass/rev/tier subdirectories inside *cache_dir*, skipping _thumbs."""
    removed = 0
    dirs: list[str] = []
    stack = [cache_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if current == cache_dir and entry.name == THUMBS_DIRNAME:
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            dirs.append(entry.path)
                            stack.append(entry.path)
                    except OSError:
                        pass
        except OSError:
            continue

    # Remove deepest directories first so newly empty parents collapse in one pass.
    for path in sorted(dirs, key=len, reverse=True):
        try:
            os.rmdir(path)
            removed += 1
        except OSError:
            pass
    return removed


def sweep_preview_cache(
    base_clips_dir: str,
    *,
    now: float | None = None,
    ttl_seconds: float | None = None,
    max_bytes: int | None = None,
) -> SweepResult:
    """Expire stale frame previews/MP4s, drop orphan MP4s, and enforce LRU size cap.

    Thumbnails under ``.preview_cache/_thumbs/`` are never deleted.
    Never follows symlinks or deletes outside ``.preview_cache/`` and
    ``.cache/preview_videos/``.
    """
    if not base_clips_dir or not os.path.isdir(base_clips_dir) or os.path.islink(base_clips_dir):
        return SweepResult()

    ts = time.time() if now is None else now
    ttl_active = ttl_seconds is not None and ttl_seconds > 0
    cap_active = max_bytes is not None and max_bytes > 0

    cache_dirs, known_clips = _discover_clips_and_caches(base_clips_dir)

    candidates: list[tuple[str, float, int]] = []
    for cache_dir in cache_dirs:
        candidates.extend(_collect_frame_cache_entries(cache_dir, ts))

    orphan_videos_removed = 0
    bytes_freed = 0

    videos_dir = os.path.join(base_clips_dir, ".cache", "preview_videos")
    if os.path.isdir(videos_dir) and not os.path.islink(videos_dir):
        try:
            with os.scandir(videos_dir) as it:
                for entry in it:
                    try:
                        if not entry.name.endswith(".mp4") or not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                        # Preview MP4s are regenerable caches, so a false orphan only costs a re-encode.
                        match = _VIDEO_CACHE_RE.match(entry.name)
                        if match and match.group(1) not in known_clips and ts - st.st_mtime > _ORPHAN_GRACE_SECONDS:
                            if _remove_file(entry.path):
                                orphan_videos_removed += 1
                                bytes_freed += st.st_size
                            continue
                        candidates.append((entry.path, st.st_mtime, st.st_size))
                    except OSError:
                        logger.debug("Failed to inspect preview video %s", entry.path, exc_info=True)
        except OSError:
            logger.debug("Failed to scan preview videos dir %s", videos_dir, exc_info=True)

    expired_removed = 0
    survivors: list[tuple[str, float, int]] = []
    for path, mtime, size in candidates:
        if ttl_active and ts - mtime > ttl_seconds:
            if _remove_file(path):
                expired_removed += 1
                bytes_freed += size
        else:
            survivors.append((path, mtime, size))

    remaining_bytes = sum(size for _, _, size in survivors)
    lru_removed = 0
    if cap_active and remaining_bytes > max_bytes:
        target = int(max_bytes * _CAP_TARGET_RATIO)
        survivors.sort(key=lambda item: (item[1], item[0]))
        for path, _mtime, size in survivors:
            if remaining_bytes <= target:
                break
            if _remove_file(path):
                lru_removed += 1
                bytes_freed += size
                remaining_bytes -= size

    empty_dirs_removed = 0
    for cache_dir in cache_dirs:
        empty_dirs_removed += _prune_empty_cache_dirs(cache_dir)

    result = SweepResult(
        expired_removed=expired_removed,
        orphan_videos_removed=orphan_videos_removed,
        lru_removed=lru_removed,
        bytes_freed=bytes_freed,
        empty_dirs_removed=empty_dirs_removed,
        remaining_bytes=remaining_bytes,
    )
    if expired_removed or orphan_videos_removed or lru_removed or empty_dirs_removed:
        logger.info(
            "Preview cache sweep: expired=%d orphan_mp4=%d lru=%d empty_dirs=%d freed=%.2fMB remaining=%.2fMB",
            expired_removed,
            orphan_videos_removed,
            lru_removed,
            empty_dirs_removed,
            bytes_freed / 1e6,
            remaining_bytes / 1e6,
        )
    return result


def sweep_preview_cache_configured(base_clips_dir: str) -> SweepResult:
    """Run preview cache sweep using persisted settings with environment defaults."""
    from .database import get_storage

    settings = get_storage().get_setting("preview_cache_policy", {}) or {}
    ttl_days = settings.get("ttl_days", _parse_float_env("CK_PREVIEW_CACHE_TTL_DAYS", DEFAULT_TTL_DAYS))
    max_gb = settings.get("max_gb", _parse_float_env("CK_PREVIEW_CACHE_MAX_GB", DEFAULT_MAX_GB))
    return sweep_preview_cache(
        base_clips_dir,
        ttl_seconds=None if ttl_days <= 0 else ttl_days * 86400,
        max_bytes=None if max_gb <= 0 else int(max_gb * _GIB),
    )
