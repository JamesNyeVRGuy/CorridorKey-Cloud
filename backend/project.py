"""Project folder management — creation, scanning, and metadata.

A project is a timestamped container holding one or more clips:
    Projects/
        260301_093000_Woman_Jumps/
            project.json                    (v2 — project-level metadata)
            clips/
                Woman_Jumps/                (ClipEntry.root_path → here)
                    Source/
                        Woman_Jumps_For_Joy.mp4
                    Frames/
                    AlphaHint/
                    Output/FG/ Matte/ Comp/ Processed/
                    clip.json               (per-clip metadata)
                Man_Walks/
                    Source/...

Legacy v1 format (no clips/ dir) is still supported for backward compat.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime

from .frame_numbers import FRAME_EXTS

logger = logging.getLogger(__name__)

_VIDEO_EXTS = frozenset(
    {
        ".mp4",
        ".mov",
        ".avi",
        ".mkv",
        ".mxf",
        ".webm",
        ".m4v",
        ".r3d",
        ".braw",
        ".ari",
        ".ts",
        ".m2ts",
    }
)
VIDEO_FILE_FILTER = (
    "Video Files (*.mp4 *.mov *.avi *.mkv *.mxf *.webm *.m4v *.r3d *.braw *.ari *.ts *.m2ts);;All Files (*)"
)

_app_dir: str | None = None


def _dedupe_path(parent_dir: str, stem: str) -> tuple[str, str]:
    """Return a unique child path under *parent_dir* and its final stem.

    If ``{parent_dir}/{stem}`` already exists, appends numeric suffixes
    (``_2``, ``_3``, ...) until a free path is found.

    Unlike fixed-range probes, this never silently falls back to an existing
    path after enough collisions.
    """
    path = os.path.join(parent_dir, stem)
    if not os.path.exists(path):
        return path, stem

    index = 2
    while True:
        candidate_stem = f"{stem}_{index}"
        candidate_path = os.path.join(parent_dir, candidate_stem)
        if not os.path.exists(candidate_path):
            return candidate_path, candidate_stem
        index += 1


def set_app_dir(path: str) -> None:
    """Set the application directory. Called once at startup by main.py."""
    global _app_dir
    _app_dir = path


def projects_root() -> str:
    """Return the Projects root directory, creating it if needed.

    In dev mode: {repo_root}/Projects/
    In frozen mode: {exe_dir}/Projects/
    """
    if _app_dir:
        root = os.path.join(_app_dir, "Projects")
    elif getattr(sys, "frozen", False):
        root = os.path.join(os.path.dirname(sys.executable), "Projects")
    else:
        # Fallback: two levels up from this file (backend/ -> repo root)
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Projects")
    os.makedirs(root, exist_ok=True)
    return root


# Per-clip date (unix seconds) that automatic cleanup counts from: when the clip
# was added or last keyed. Only the server writes it.
RETENTION_STAMP_FILE = ".ck-retention"


def read_retention_stamp(clip_root: str) -> float | None:
    """Return the clip's cleanup date, or None if it has none.

    A damaged or future value counts as the time the file was written, so it
    can neither shorten the wait nor keep the files forever.
    """
    path = os.path.join(clip_root, RETENTION_STAMP_FILE)
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    written = min(st.st_mtime, time.time())
    try:
        with open(path, "rb") as f:
            value = float(f.read(64))
    except (OSError, ValueError):
        return written
    return value if math.isfinite(value) and value <= written else written


def stamp_retention(clip_root: str, when: float | None = None) -> bool:
    """Raise the clip's cleanup date to *when* (default: now). Returns False if it could not be saved."""
    when = time.time() if when is None else when
    current = read_retention_stamp(clip_root)
    if current is not None:
        when = max(when, current)
    try:
        # Clips without a project date are aged by folder mtime, which this write must not move.
        before = os.stat(clip_root)
        fd, tmp_path = tempfile.mkstemp(dir=clip_root, prefix=RETENTION_STAMP_FILE + ".")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(repr(float(when)))
            os.replace(tmp_path, os.path.join(clip_root, RETENTION_STAMP_FILE))
        finally:
            if os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        os.utime(clip_root, ns=(before.st_atime_ns, before.st_mtime_ns))
    except OSError:
        logger.warning("Failed to save the cleanup date for %s", clip_root, exc_info=True)
        return False
    return True


def sanitize_stem(filename: str, max_len: int = 60, default: str = "clip") -> str:
    """Clean a filename stem for use in folder names.

    Strips extension, replaces non-alphanumeric chars with underscores,
    collapses runs, and truncates. Falls back to *default* when empty.
    """
    stem = os.path.splitext(filename)[0]
    stem = re.sub(r"[^\w\-]", "_", stem)
    stem = re.sub(r"_+", "_", stem).strip("_")
    return stem[:max_len] or default


def create_project(
    source_video_paths: str | list[str],
    *,
    copy_source: bool = True,
    display_name: str | None = None,
    root_dir: str | None = None,
) -> str:
    """Create a new project folder for one or more source videos.

    Creates a v2 project with a ``clips/`` subdirectory.  Each video
    gets its own clip subfolder inside ``clips/``.

    When *copy_source* is True (default), video files are copied into
    each clip's ``Source/`` directory.  When False, the clip stores a
    reference to the original file path.

    Creates: Projects/YYMMDD_HHMMSS_{stem}/clips/{clip_stem}/Source/...

    Args:
        source_video_paths: Single video path (str) or list of paths.
        copy_source: Whether to copy video files into clip folders.
        display_name: Optional project name. If provided, used for both
            the folder name stem and display_name in project.json.
            If None, derived from the first video filename.

    Returns:
        Absolute path to the new project folder.
    """
    # Accept single path for backward compat
    if isinstance(source_video_paths, str):
        source_video_paths = [source_video_paths]
    if not source_video_paths:
        raise ValueError("At least one source video path is required")

    root = root_dir or projects_root()

    if display_name and display_name.strip():
        clean = display_name.strip()
        # Sanitize for folder name (no splitext — it's not a filename)
        name_stem = re.sub(r"[^\w\-]", "_", clean)
        name_stem = re.sub(r"_+", "_", name_stem).strip("_")[:60]
        project_display_name = clean
    else:
        first_filename = os.path.basename(source_video_paths[0])
        name_stem = sanitize_stem(first_filename)
        project_display_name = name_stem.replace("_", " ")

    timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
    uid = uuid.uuid4().hex[:6]
    folder_name = f"{timestamp}_{uid}_{name_stem}"

    # Deduplicate if folder already exists (e.g. rapid imports)
    project_dir, _ = _dedupe_path(root, folder_name)

    clips_dir = os.path.join(project_dir, "clips")
    os.makedirs(clips_dir, exist_ok=True)

    clip_names: list[str] = []
    for video_path in source_video_paths:
        clip_name = _create_clip_folder(
            clips_dir,
            video_path,
            copy_source=copy_source,
            cas_root=root,
        )
        clip_names.append(clip_name)

    # Write project.json (v2 — project-level metadata only)
    write_project_json(
        project_dir,
        {
            "version": 2,
            "created": datetime.now().isoformat(),
            "display_name": project_display_name,
            "clips": clip_names,
        },
    )

    return project_dir


def add_clips_to_project(
    project_dir: str,
    source_video_paths: list[str],
    *,
    copy_source: bool = True,
    folder_name: str | None = None,
) -> list[str]:
    """Add new clips to an existing project, optionally inside a folder.

    Args:
        project_dir: Absolute path to the project folder.
        source_video_paths: List of video file paths to add.
        copy_source: Whether to copy videos into clip folders.
        folder_name: If set, place clips in folders/{folder_name}/ instead of clips/.

    Returns:
        List of new clip subfolder paths (absolute).
    """
    if folder_name:
        target_dir = os.path.join(project_dir, "folders", folder_name)
    else:
        target_dir = os.path.join(project_dir, "clips")
    os.makedirs(target_dir, exist_ok=True)

    new_paths: list[str] = []
    for video_path in source_video_paths:
        clip_name = _create_clip_folder(
            target_dir,
            video_path,
            copy_source=copy_source,
            cas_root=os.path.dirname(project_dir),
        )
        new_paths.append(os.path.join(target_dir, clip_name))

    # Update project.json clips list
    data = read_project_json(project_dir) or {}
    existing = data.get("clips", [])
    for p in new_paths:
        existing.append(os.path.basename(p))
    data["clips"] = existing
    write_project_json(project_dir, data)

    return new_paths


def _copy_via_cas(video_path: str, target: str, cas_dir: str) -> None:
    """Copy a video into the CAS store and hardlink it to *target*.

    If the file's SHA-256 already exists in *cas_dir*, the existing entry is
    reused (dedup).  Falls back to a plain
    ``shutil.copy2`` when hardlinks are not supported.
    """
    os.makedirs(cas_dir, exist_ok=True)
    raw_ext = os.path.splitext(os.path.basename(video_path))[1].lower()
    ext = raw_ext if raw_ext in _VIDEO_EXTS else ""

    hasher = hashlib.sha256()
    with open(video_path, "rb") as src:
        while chunk := src.read(8 * 1024 * 1024):
            hasher.update(chunk)
    file_hash = hasher.hexdigest()
    cas_path = os.path.join(cas_dir, f"{file_hash}{ext}")
    cas_tmp = ""
    try:
        try:
            os.link(cas_path, target)
            logger.info(f"Hardlinked source video from CAS: {cas_path} -> {target}")
            return
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f"Hardlink failed ({e}), falling back to copy: {video_path} -> {target}")
            shutil.copy2(video_path, target)
            return

        cas_tmp = os.path.join(cas_dir, f".{uuid.uuid4().hex}{ext}.tmp")
        shutil.copy2(video_path, cas_tmp)
        try:
            os.link(cas_tmp, cas_path)
        except FileExistsError:
            pass  # another writer promoted first; content identical by hash
        os.remove(cas_tmp)
        cas_tmp = ""
        try:
            os.link(cas_path, target)
            logger.info(f"Copied to CAS and hardlinked: {video_path} -> {target}")
        except OSError as e:
            logger.warning(f"CAS hardlink failed ({e}), falling back to copy: {video_path} -> {target}")
            if not os.path.exists(target):
                shutil.copy2(video_path, target)
    except Exception:
        if not os.path.exists(target):
            shutil.copy2(video_path, target)
        if os.path.exists(target):
            logger.warning(f"CAS failed but fallback copy succeeded: {video_path} -> {target}")
        else:
            raise
    finally:
        if cas_tmp and os.path.exists(cas_tmp):
            try:
                os.remove(cas_tmp)
            except OSError:
                pass


def _create_clip_folder(
    clips_dir: str,
    video_path: str,
    *,
    copy_source: bool = True,
    cas_root: str | None = None,
) -> str:
    """Create a single clip subfolder inside clips_dir.

    Returns the clip folder name (not full path).
    """
    filename = os.path.basename(video_path)
    clip_name = sanitize_stem(filename)

    # Deduplicate clip folder names within same project
    clip_dir, clip_name = _dedupe_path(clips_dir, clip_name)

    source_dir = os.path.join(clip_dir, "Source")
    os.makedirs(source_dir, exist_ok=True)
    # Before the copy: a cleanup during a long upload must not see an old, undated clip.
    stamp_retention(clip_dir)

    if copy_source:
        target = os.path.join(source_dir, filename)
        if not os.path.isfile(target):
            base_dir = cas_root or projects_root()
            cas_dir = os.path.join(base_dir, ".cas")
            _copy_via_cas(video_path, target, cas_dir)
    else:
        logger.info(f"Referencing source video in place: {video_path}")

    # Write clip.json (per-clip metadata)
    write_clip_json(
        clip_dir,
        {
            "source": {
                "original_path": os.path.abspath(video_path),
                "filename": filename,
                "copied": copy_source,
            },
        },
    )

    return clip_name


def get_clip_dirs(project_dir: str) -> list[str]:
    """Return absolute paths to all clip subdirectories in a project.

    For v2 projects (with clips/ dir), scans clips/ subdirectories.
    For v1 projects (no clips/ dir), returns [project_dir] as a single clip.
    """
    clips_dir = os.path.join(project_dir, "clips")
    if os.path.isdir(clips_dir):
        return sorted(
            os.path.join(clips_dir, d)
            for d in os.listdir(clips_dir)
            if os.path.isdir(os.path.join(clips_dir, d)) and not d.startswith(".") and not d.startswith("_")
        )
    # v1 fallback: project dir itself is the clip
    return [project_dir]


def is_v2_project(project_dir: str) -> bool:
    """Check if a project uses the v2 nested clips structure."""
    return os.path.isdir(os.path.join(project_dir, "clips"))


def loose_clip_project(clip_root: str) -> str | None:
    """The project of a clip that sits in <project>/clips/, else None.

    A folder may itself be called "clips": <project>/folders/clips/<clip> is not loose.
    """
    parent = os.path.dirname(clip_root)
    project_dir = os.path.dirname(parent)
    if os.path.basename(parent) != "clips":
        return None
    if os.path.basename(project_dir) == "folders" and is_v2_project(os.path.dirname(project_dir)):
        return None
    return project_dir


def create_folder(project_dir: str, folder_name: str) -> str:
    """Create a named folder inside a project. Returns the folder path."""
    folders_dir = os.path.join(project_dir, "folders")
    os.makedirs(folders_dir, exist_ok=True)
    clean = sanitize_stem(folder_name, default="folder")
    folder_path, final_name = _dedupe_path(folders_dir, clean)
    os.makedirs(folder_path, exist_ok=True)
    # Update project.json
    data = read_project_json(project_dir) or {}
    folder_list = data.get("folders", [])
    if final_name not in folder_list:
        folder_list.append(final_name)
        data["folders"] = folder_list
        write_project_json(project_dir, data)
    logger.info(f"Created folder '{final_name}' in project {os.path.basename(project_dir)}")
    return folder_path


def get_folder_dirs(project_dir: str) -> list[str]:
    """Return absolute paths to all folder subdirectories in a project."""
    folders_dir = os.path.join(project_dir, "folders")
    if not os.path.isdir(folders_dir):
        return []
    return sorted(
        os.path.join(folders_dir, d)
        for d in os.listdir(folders_dir)
        if os.path.isdir(os.path.join(folders_dir, d)) and not d.startswith(".")
    )


class AmbiguousClipError(Exception):
    """Several clips have the asked-for name and the caller did not say which."""


def is_plain_name(name: str) -> bool:
    """True if *name* is one visible path component (no slash, no ``..``)."""
    return bool(name) and not name.startswith(".") and not any(c in name for c in ("/", "\\", "\0"))


def clip_places(project_dir: str, clip_name: str) -> list[str]:
    """Where a clip of this name is: "" for loose clips/, else the folder name."""
    places = [""] if os.path.isdir(os.path.join(project_dir, "clips", clip_name)) else []
    for folder in get_folder_dirs(project_dir):
        if os.path.isdir(os.path.join(folder, clip_name)):
            places.append(os.path.basename(folder))
    return places


def move_clip_dir(src: str, dest: str) -> None:
    """Move a clip directory. Never overwrites *dest* or puts the clip inside it."""
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, "Something with this name already exists", dest)
    try:
        # rename is all or nothing, and fails on a directory that holds anything
        os.rename(src, dest)
    except OSError as e:
        if e.errno in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError(e.errno, "Something with this name already exists", dest) from e
        if e.errno != errno.EXDEV:
            raise
        # Another disk: keep the original until the copy is complete.
        try:
            shutil.copytree(src, dest, symlinks=True)
        except FileExistsError:
            raise
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        shutil.rmtree(src)


def has_visible_entries(path: str) -> bool:
    """True if the directory holds anything but hidden junk."""
    return any(not name.startswith(".") for name in os.listdir(path))


def project_has_content(project_dir: str) -> bool:
    """True if clips/ or folders/ still hold something a user could lose."""
    clips_dir = os.path.join(project_dir, "clips")
    if os.path.isdir(clips_dir) and has_visible_entries(clips_dir):
        return True
    folders_dir = os.path.join(project_dir, "folders")
    if not os.path.isdir(folders_dir):
        return False
    for name in os.listdir(folders_dir):
        path = os.path.join(folders_dir, name)
        if name.startswith("."):
            continue
        if os.path.islink(path) or not os.path.isdir(path) or has_visible_entries(path):
            return True
    return False


def move_clip_to_folder(
    project_dir: str, clip_name: str, target_folder: str | None, source_folder: str | None = None
) -> str:
    """Move a clip to a folder (or to loose clips/ if target_folder is None).

    *source_folder* says which clip is meant ("" for loose clips/). Without it
    the name must be unique in the project.

    Returns the new clip path.
    """
    if not is_plain_name(clip_name) or any(f and not is_plain_name(f) for f in (target_folder, source_folder)):
        raise ValueError("Not a valid clip or folder name")

    places = clip_places(project_dir, clip_name)
    if source_folder is not None:
        places = [p for p in places if p == source_folder]
    if not places:
        raise FileNotFoundError(f"Clip '{clip_name}' not found in project")
    if len(places) > 1:
        raise AmbiguousClipError(f"More than one clip is named '{clip_name}'")

    clips_dir = os.path.join(project_dir, "clips")
    folders_dir = os.path.join(project_dir, "folders")
    old_parent = os.path.join(folders_dir, places[0]) if places[0] else clips_dir
    current_path = os.path.join(old_parent, clip_name)

    target_parent = os.path.join(folders_dir, target_folder) if target_folder else clips_dir
    if os.path.islink(target_parent):
        raise ValueError("Not a valid folder")
    new_path = os.path.join(target_parent, clip_name)
    if new_path == current_path:
        return current_path

    os.makedirs(target_parent, exist_ok=True)
    move_clip_dir(current_path, new_path)

    # Clean up empty source folder directory
    if old_parent != clips_dir and os.path.isdir(old_parent) and not has_visible_entries(old_parent):
        shutil.rmtree(old_parent, ignore_errors=True)

    logger.info(f"Moved clip '{clip_name}' to {'folder ' + target_folder if target_folder else 'loose clips'}")
    return new_path


def write_project_json(project_root: str, data: dict) -> None:
    """Atomic write of project.json."""
    path = os.path.join(project_root, "project.json")
    tmp_path = path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


def read_project_json(project_root: str) -> dict | None:
    """Read project.json, returning None if missing or corrupt."""
    path = os.path.join(project_root, "project.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"Failed to read project.json at {path}: {e}")
        return None


def write_clip_json(clip_root: str, data: dict) -> None:
    """Atomic write of clip.json (per-clip metadata)."""
    path = os.path.join(clip_root, "clip.json")
    tmp_path = path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


def read_clip_json(clip_root: str) -> dict | None:
    """Read clip.json, returning None if missing or corrupt."""
    path = os.path.join(clip_root, "clip.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"Failed to read clip.json at {path}: {e}")
        return None


def _read_clip_or_project_json(root: str) -> dict | None:
    """Read clip.json first, falling back to project.json for v1 compat."""
    data = read_clip_json(root)
    if data is not None:
        return data
    return read_project_json(root)


def get_display_name(root: str) -> str:
    """Get the user-visible name for a clip or project.

    Checks clip.json first, then project.json, falling back to folder name.
    """
    data = _read_clip_or_project_json(root)
    if data and data.get("display_name"):
        return data["display_name"]
    return os.path.basename(root)


def set_display_name(root: str, name: str) -> None:
    """Update display_name. Writes to clip.json if it exists, else project.json."""
    if os.path.isfile(os.path.join(root, "clip.json")):
        data = read_clip_json(root) or {}
        data["display_name"] = name
        write_clip_json(root, data)
    else:
        data = read_project_json(root) or {}
        data["display_name"] = name
        write_project_json(root, data)


def save_in_out_range(clip_root: str, in_out) -> None:
    """Persist in/out range to clip.json (v2) or project.json (v1).

    Pass None to clear.
    """
    if os.path.isfile(os.path.join(clip_root, "clip.json")):
        data = read_clip_json(clip_root) or {}
        if in_out is not None:
            data["in_out_range"] = in_out.to_dict()
        else:
            data.pop("in_out_range", None)
        write_clip_json(clip_root, data)
    else:
        data = read_project_json(clip_root) or {}
        if in_out is not None:
            data["in_out_range"] = in_out.to_dict()
        else:
            data.pop("in_out_range", None)
        write_project_json(clip_root, data)


def load_in_out_range(clip_root: str):
    """Load in/out range from clip.json or project.json, or None if not set."""
    data = _read_clip_or_project_json(clip_root)
    if data and "in_out_range" in data:
        try:
            from .clip_state import InOutRange

            return InOutRange.from_dict(data["in_out_range"])
        except (KeyError, TypeError):
            return None
    return None


def is_video_file(filename: str) -> bool:
    """Check if a filename has a video extension."""
    return os.path.splitext(filename)[1].lower() in _VIDEO_EXTS


def is_image_file(filename: str) -> bool:
    """Check if a filename has an image extension."""
    return os.path.splitext(filename)[1].lower() in FRAME_EXTS


_PASS_REV_CACHE: OrderedDict[str, tuple[int, str, int, int, str]] = OrderedDict()
_PASS_REV_CACHE_LOCK = threading.Lock()
_MAX_PASS_REV_CACHE = 2048
# Bump when preview rendering changes, so cached previews (on disk and in
# browsers, which cache them as immutable per revision) are rebuilt.
# 2: 16-bit PNG frames scaled to 8 bits instead of saturating to white.
PREVIEW_RENDER_VERSION = 2


def invalidate_preview_rev(path: str) -> None:
    """Evict memoized preview revisions for *path* and any subdirectories beneath it."""
    norm = os.path.realpath(path)
    prefix = norm + os.sep
    with _PASS_REV_CACHE_LOCK:
        stale = [k for k in _PASS_REV_CACHE if k == norm or k.startswith(prefix)]
        for k in stale:
            _PASS_REV_CACHE.pop(k, None)


def compute_pass_preview_rev(target_dir: str) -> str:
    """Compute a short revision hash for a frame directory using an O(1) mtime-validated cache.

    Hot-path hits perform only two ``stat()`` calls (the directory and one sample frame)
    instead of scanning and statting every frame in the sequence.
    """
    try:
        dir_st = os.stat(target_dir)
    except OSError:
        return ""
    if not os.path.isdir(target_dir):
        return ""

    key = os.path.realpath(target_dir)
    dir_mtime_ns = dir_st.st_mtime_ns
    with _PASS_REV_CACHE_LOCK:
        cached = _PASS_REV_CACHE.get(key)
        if cached is not None:
            c_dir_mtime, sample_path, c_sample_mtime, c_sample_size, c_rev = cached
            if c_dir_mtime == dir_mtime_ns:
                try:
                    sample_st = os.stat(sample_path)
                    if sample_st.st_mtime_ns == c_sample_mtime and sample_st.st_size == c_sample_size:
                        _PASS_REV_CACHE.move_to_end(key)
                        return c_rev
                except OSError:
                    pass

    newest_ns = 0
    count = 0
    sample_path = ""
    sample_mtime_ns = 0
    sample_size = 0
    try:
        with os.scandir(target_dir) as it:
            for entry in it:
                if not is_image_file(entry.name):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                count += 1
                if st.st_mtime_ns > newest_ns:
                    newest_ns = st.st_mtime_ns
                if not sample_path or entry.name < os.path.basename(sample_path):
                    sample_path = entry.path
                    sample_mtime_ns = st.st_mtime_ns
                    sample_size = st.st_size
    except OSError:
        return ""
    if count == 0:
        with _PASS_REV_CACHE_LOCK:
            _PASS_REV_CACHE.pop(key, None)
        return ""

    raw = f"{os.path.basename(target_dir)}:{count}:{newest_ns}:r{PREVIEW_RENDER_VERSION}"
    rev = hashlib.sha256(raw.encode()).hexdigest()[:12]
    with _PASS_REV_CACHE_LOCK:
        _PASS_REV_CACHE[key] = (dir_mtime_ns, sample_path, sample_mtime_ns, sample_size, rev)
        _PASS_REV_CACHE.move_to_end(key)
        while len(_PASS_REV_CACHE) > _MAX_PASS_REV_CACHE:
            _PASS_REV_CACHE.popitem(last=False)
    return rev


def compute_clip_preview_rev(clip_root: str) -> str:
    """Compute the cache-busting preview revision matching ClipCard's primary thumbnail pass."""
    for rel in ("Output/Comp", "Frames", "Input"):
        rev = compute_pass_preview_rev(os.path.join(clip_root, rel))
        if rev:
            return rev
    return ""
