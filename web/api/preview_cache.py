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
from collections.abc import Callable
from dataclasses import dataclass

from .distributed import LockUnavailable, SharedLock

logger = logging.getLogger(__name__)

PREVIEW_CACHE_DIRNAME = ".preview_cache"
THUMBS_DIRNAME = "_thumbs"
SETTINGS_KEY = "preview_cache_policy"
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
# A finished MP4 or its in-flight ``.part.mp4``; the group is the encode lock key.
_VIDEO_KEY_RE = re.compile(rf"^.+_(?:{_PASS_NAMES_RE})_([0-9a-f]{{12}})(?:\.[0-9a-f]{{32}}\.part)?\.mp4$")


@dataclass(frozen=True)
class SweepResult:
    expired_removed: int = 0
    orphan_videos_removed: int = 0
    lru_removed: int = 0
    bytes_freed: int = 0
    empty_dirs_removed: int = 0
    remaining_bytes: int = 0  # previews + MP4s, the part the cap applies to
    cleared_removed: int = 0
    failed_removals: int = 0
    size_before: int = 0  # previews + MP4s + thumbnails
    preview_bytes: int = 0
    preview_files: int = 0
    thumb_bytes: int = 0
    thumb_files: int = 0
    video_bytes: int = 0
    video_files: int = 0

    @property
    def total_bytes(self) -> int:
        return self.preview_bytes + self.thumb_bytes + self.video_bytes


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


@dataclass
class _CacheScan:
    cache_dirs: list[str]
    known_clips: set[str]
    frames: list[tuple[str, float, int]]
    thumbs: list[tuple[str, float, int]]
    videos: list[tuple[str, float, int]]

    @property
    def total_bytes(self) -> int:
        return sum(size for entries in (self.frames, self.thumbs, self.videos) for _, _, size in entries)


def _usable_base(base_clips_dir: str) -> bool:
    return bool(base_clips_dir) and os.path.isdir(base_clips_dir) and not os.path.islink(base_clips_dir)


def _encode_lock_held(path: str) -> bool:
    match = _VIDEO_KEY_RE.match(os.path.basename(path))
    if not match:
        return False
    # locked() is always False without Redis, so probe by acquiring.
    lock = SharedLock(f"encode:{match.group(1)}")
    try:
        if not lock.acquire(blocking=False):
            return True
    except LockUnavailable:
        return True
    lock.release()
    return False


def _collect_video_entries(base_clips_dir: str, now: float) -> list[tuple[str, float, int]]:
    """Collect (path, mtime, size) for stitched MP4s, refusing any symlinked path component."""
    videos_dir = os.path.join(base_clips_dir, ".cache", "preview_videos")
    items: list[tuple[str, float, int]] = []
    if _has_symlink_between(base_clips_dir, videos_dir) or not os.path.isdir(videos_dir):
        return items
    try:
        with os.scandir(videos_dir) as it:
            for entry in it:
                try:
                    if not entry.name.endswith(".mp4") or not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if entry.name.endswith(".part.mp4") and now - st.st_mtime < _TMP_MIN_AGE_SECONDS:
                        continue
                    items.append((entry.path, st.st_mtime, st.st_size))
                except OSError:
                    logger.debug("Failed to inspect preview video %s", entry.path, exc_info=True)
    except OSError:
        logger.debug("Failed to scan preview videos dir %s", videos_dir, exc_info=True)
    return items


def _scan_cache(base_clips_dir: str, now: float) -> _CacheScan:
    cache_dirs, known_clips = _discover_clips_and_caches(base_clips_dir)
    frames: list[tuple[str, float, int]] = []
    thumbs: list[tuple[str, float, int]] = []
    for cache_dir in cache_dirs:
        frames.extend(_collect_frame_cache_entries(cache_dir, now))
        thumbs_dir = os.path.join(cache_dir, THUMBS_DIRNAME)
        if not os.path.islink(thumbs_dir) and os.path.isdir(thumbs_dir):
            thumbs.extend(_collect_frame_cache_entries(thumbs_dir, now))
    return _CacheScan(cache_dirs, known_clips, frames, thumbs, _collect_video_entries(base_clips_dir, now))


def _size_fields(
    frames: list[tuple[str, float, int]],
    thumbs: list[tuple[str, float, int]],
    videos: list[tuple[str, float, int]],
) -> dict[str, int]:
    return {
        "preview_bytes": sum(size for _, _, size in frames),
        "preview_files": len(frames),
        "thumb_bytes": sum(size for _, _, size in thumbs),
        "thumb_files": len(thumbs),
        "video_bytes": sum(size for _, _, size in videos),
        "video_files": len(videos),
    }


def measure_preview_cache(base_clips_dir: str) -> SweepResult:
    """Return current cache sizes without removing anything."""
    if not _usable_base(base_clips_dir):
        return SweepResult()
    scan = _scan_cache(base_clips_dir, time.time())
    fields = _size_fields(scan.frames, scan.thumbs, scan.videos)
    return SweepResult(
        remaining_bytes=fields["preview_bytes"] + fields["video_bytes"],
        size_before=scan.total_bytes,
        **fields,
    )


def _never_stop() -> bool:
    return False


def clear_preview_cache(
    base_clips_dir: str,
    *,
    include_thumbnails: bool = False,
    should_stop: Callable[[], bool] = _never_stop,
) -> SweepResult:
    """Delete all frame previews and MP4s, and thumbnails too when requested.

    Same path rules as the sweep: only ``.preview_cache/`` and
    ``.cache/preview_videos/``, never following symlinks.
    """
    if not _usable_base(base_clips_dir):
        return SweepResult()
    scan = _scan_cache(base_clips_dir, time.time())
    targets = [scan.frames, scan.videos] + ([scan.thumbs] if include_thumbnails else [])

    removed = failed = freed = 0
    left: set[str] = set()
    for entries in targets:
        for path, _mtime, size in entries:
            if should_stop() or (entries is scan.videos and _encode_lock_held(path)):
                left.add(path)
            elif _remove_file(path):
                removed += 1
                freed += size
            elif os.path.lexists(path):
                failed += 1
                left.add(path)

    empty_dirs_removed = 0
    for cache_dir in scan.cache_dirs:
        if should_stop():
            break
        empty_dirs_removed += _prune_empty_cache_dirs(cache_dir)
        thumbs_dir = os.path.join(cache_dir, THUMBS_DIRNAME)
        if include_thumbnails and not os.path.islink(thumbs_dir) and os.path.isdir(thumbs_dir):
            empty_dirs_removed += _prune_empty_cache_dirs(thumbs_dir)

    fields = _size_fields(
        [e for e in scan.frames if e[0] in left],
        [e for e in scan.thumbs if not include_thumbnails or e[0] in left],
        [e for e in scan.videos if e[0] in left],
    )
    logger.info("Preview cache clear: removed=%d freed=%.2fMB", removed, freed / 1e6)
    return SweepResult(
        cleared_removed=removed,
        failed_removals=failed,
        bytes_freed=freed,
        empty_dirs_removed=empty_dirs_removed,
        remaining_bytes=fields["preview_bytes"] + fields["video_bytes"],
        size_before=scan.total_bytes,
        **fields,
    )


def sweep_preview_cache(
    base_clips_dir: str,
    *,
    now: float | None = None,
    ttl_seconds: float | None = None,
    max_bytes: int | None = None,
    should_stop: Callable[[], bool] = _never_stop,
) -> SweepResult:
    """Expire stale frame previews/MP4s, drop orphan MP4s, and enforce LRU size cap.

    Thumbnails under ``.preview_cache/_thumbs/`` are never deleted.
    Never follows symlinks or deletes outside ``.preview_cache/`` and
    ``.cache/preview_videos/``.
    """
    if not _usable_base(base_clips_dir):
        return SweepResult()

    ts = time.time() if now is None else now
    ttl_active = ttl_seconds is not None and ttl_seconds > 0
    cap_active = max_bytes is not None and max_bytes > 0

    scan = _scan_cache(base_clips_dir, ts)
    candidates = list(scan.frames)
    video_paths: set[str] = set()
    # Kept and counted, but never removed while being encoded.
    encoding = {path for path, _, _ in scan.videos if _encode_lock_held(path)}

    orphan_videos_removed = 0
    bytes_freed = 0
    failed_removals = 0

    for path, mtime, size in scan.videos:
        video_paths.add(path)
        # Preview MP4s are regenerable caches, so a false orphan only costs a re-encode.
        match = _VIDEO_CACHE_RE.match(os.path.basename(path))
        if (
            match
            and match.group(1) not in scan.known_clips
            and ts - mtime > _ORPHAN_GRACE_SECONDS
            and path not in encoding
            and not should_stop()
        ):
            if _remove_file(path):
                orphan_videos_removed += 1
                bytes_freed += size
                continue
            failed_removals += 1
        candidates.append((path, mtime, size))

    expired_removed = 0
    survivors: list[tuple[str, float, int]] = []
    for path, mtime, size in candidates:
        if ttl_active and ts - mtime > ttl_seconds and path not in encoding and not should_stop():
            if _remove_file(path):
                expired_removed += 1
                bytes_freed += size
                continue
            if not os.path.lexists(path):
                continue
            failed_removals += 1
        survivors.append((path, mtime, size))

    remaining_bytes = sum(size for _, _, size in survivors)
    lru_removed = 0
    evicted: set[str] = set()
    if cap_active and remaining_bytes > max_bytes:
        target = int(max_bytes * _CAP_TARGET_RATIO)
        survivors.sort(key=lambda item: (item[1], item[0]))
        for path, _mtime, size in survivors:
            if remaining_bytes <= target or should_stop():
                break
            if path in encoding:
                continue
            if _remove_file(path):
                lru_removed += 1
                evicted.add(path)
                bytes_freed += size
                remaining_bytes -= size
            else:
                failed_removals += 1

    empty_dirs_removed = 0
    for cache_dir in scan.cache_dirs:
        if should_stop():
            break
        empty_dirs_removed += _prune_empty_cache_dirs(cache_dir)

    kept = [e for e in survivors if e[0] not in evicted]
    result = SweepResult(
        expired_removed=expired_removed,
        orphan_videos_removed=orphan_videos_removed,
        lru_removed=lru_removed,
        bytes_freed=bytes_freed,
        empty_dirs_removed=empty_dirs_removed,
        remaining_bytes=remaining_bytes,
        failed_removals=failed_removals,
        size_before=scan.total_bytes,
        **_size_fields(
            [e for e in kept if e[0] not in video_paths],
            scan.thumbs,
            [e for e in kept if e[0] in video_paths],
        ),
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


def get_preview_cache_policy() -> tuple[float, float]:
    """Return (cap_gb, ttl_days): persisted admin settings, else environment defaults."""
    from .database import get_storage

    stored = get_storage().get_setting(SETTINGS_KEY, {}) or {}
    cap_gb = stored.get("max_gb", _parse_float_env("CK_PREVIEW_CACHE_MAX_GB", DEFAULT_MAX_GB))
    ttl_days = stored.get("ttl_days", _parse_float_env("CK_PREVIEW_CACHE_TTL_DAYS", DEFAULT_TTL_DAYS))
    return cap_gb, ttl_days


def set_preview_cache_policy(cap_gb: float, ttl_days: float) -> None:
    from .database import get_storage

    get_storage().set_setting(SETTINGS_KEY, {"max_gb": cap_gb, "ttl_days": ttl_days})


def get_policy_cap_bytes(cap_gb: float) -> int | None:
    return None if cap_gb <= 0 else int(cap_gb * _GIB)


def sweep_preview_cache_configured(
    base_clips_dir: str,
    *,
    should_stop: Callable[[], bool] = _never_stop,
) -> SweepResult:
    """Run preview cache sweep using persisted settings with environment defaults."""
    cap_gb, ttl_days = get_preview_cache_policy()
    return sweep_preview_cache(
        base_clips_dir,
        ttl_seconds=None if ttl_days <= 0 else ttl_days * 86400,
        max_bytes=get_policy_cap_bytes(cap_gb),
        should_stop=should_stop,
    )
