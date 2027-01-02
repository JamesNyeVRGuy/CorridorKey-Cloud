"""FFmpeg subprocess wrapper for video extraction and stitching.

Pure Python, no Qt deps. Provides:
- find_ffmpeg() / find_ffprobe() — locate binaries
- probe_video() — get fps, resolution, frame count, codec
- extract_frames() — video -> image sequence (PNG)
- stitch_video() — image sequence -> video (H.264)
- write/read_video_metadata() — sidecar JSON for roundtrip fidelity
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Callable

from .frame_numbers import FRAME_EXTS

logger = logging.getLogger(__name__)

_METADATA_FILENAME = ".video_metadata.json"

# Common install locations on Windows
_FFMPEG_SEARCH_PATHS = [
    r"C:\Program Files\ffmpeg\bin",
    r"C:\Program Files (x86)\ffmpeg\bin",
    r"C:\ffmpeg\bin",
]


def find_ffmpeg() -> str | None:
    """Locate ffmpeg binary. Checks PATH then common install dirs."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for d in _FFMPEG_SEARCH_PATHS:
        candidate = os.path.join(d, "ffmpeg.exe")
        if os.path.isfile(candidate):
            return candidate
    return None


def find_ffprobe() -> str | None:
    """Locate ffprobe binary. Checks PATH then common install dirs."""
    found = shutil.which("ffprobe")
    if found:
        return found
    for d in _FFMPEG_SEARCH_PATHS:
        candidate = os.path.join(d, "ffprobe.exe")
        if os.path.isfile(candidate):
            return candidate
    return None


# (command, readable paths, writable dirs) -> (command, environment or None).
# The API installs one so that ffmpeg parses user media in a sandbox.
_command_hook: Callable[[list[str], list[str], list[str]], tuple[list[str], dict[str, str] | None]] | None = None


def set_command_hook(hook) -> None:
    global _command_hook
    _command_hook = hook


def _prepare(cmd: list[str], read: list[str], write: list[str]) -> tuple[list[str], dict]:
    """Apply the hook; returns the command and extra subprocess arguments."""
    if _command_hook is None:
        return cmd, {}
    command, env = _command_hook(cmd, read, write)
    return command, {} if env is None else {"env": env}


@lru_cache(maxsize=8)
def _supports_fps_mode(ffmpeg: str) -> bool:
    """Check once whether this FFmpeg accepts the modern frame sync option."""
    try:
        result = subprocess.run([ffmpeg, "-h", "full"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return "-fps_mode" in (result.stdout + result.stderr)


def _passthrough_args(ffmpeg: str) -> list[str]:
    """Return frame passthrough arguments for this FFmpeg generation."""
    if _supports_fps_mode(ffmpeg):
        return ["-fps_mode", "passthrough"]
    return ["-vsync", "passthrough"]


def _local_file_url(path: str) -> str:
    return Path(path).resolve().as_uri()


def _display_rotation(video_stream: dict) -> float:
    """Return the rotation angle reported by ffprobe, or 0 if absent/invalid.

    Reads the display matrix entry in side_data_list first, then falls back to
    the older tags.rotate field.
    """
    for side_data in video_stream.get("side_data_list") or ():
        if not isinstance(side_data, dict):
            continue
        if side_data.get("side_data_type") == "Display Matrix" and "rotation" in side_data:
            try:
                angle = float(side_data["rotation"])
                if math.isfinite(angle):
                    return angle
            except (ValueError, TypeError):
                continue
    tags = video_stream.get("tags")
    if isinstance(tags, dict) and "rotate" in tags:
        try:
            angle = float(tags["rotate"])
            if math.isfinite(angle):
                return angle
        except (ValueError, TypeError):
            pass
    return 0.0


def probe_video(
    path: str,
    *,
    input_format: str | None = None,
    protocol_whitelist: str = "file",
    timeout: float = 30,
) -> dict:
    """Probe a video file for metadata.

    Returns dict with keys: fps (float), width (int), height (int),
    frame_count (int), codec (str), duration (float). Width and height reflect
    the displayed frame size after applying rotation metadata.
    Raises RuntimeError if ffprobe fails.
    """
    ffprobe = find_ffprobe()
    if not ffprobe:
        raise RuntimeError("ffprobe not found")

    cmd = [
        ffprobe,
        "-protocol_whitelist",
        protocol_whitelist,
    ]
    if input_format:
        cmd.extend(["-f", input_format])
    cmd.extend(
        [
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            "-i",
            _local_file_url(path),
        ]
    )

    cmd, extra = _prepare(cmd, [path], [])
    result = subprocess.run(
        cmd,
        **extra,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {result.stderr[:500]}")

    data = json.loads(result.stdout)

    # Find first video stream
    video_stream = None
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            video_stream = stream
            break

    if not video_stream:
        raise RuntimeError(f"No video stream found in {path}")

    # Parse fps from r_frame_rate (e.g. "24000/1001")
    fps_str = video_stream.get("r_frame_rate", "24/1")
    if "/" in fps_str:
        num, den = fps_str.split("/")
        fps = float(num) / float(den) if float(den) != 0 else 24.0
    else:
        fps = float(fps_str)

    # Frame count: prefer nb_frames, fall back to count_packets, then duration * fps
    frame_count = 0
    if "nb_frames" in video_stream:
        try:
            frame_count = int(video_stream["nb_frames"])
        except (ValueError, TypeError):
            pass

    # Fallback: use ffprobe count_packets (reliable for MXF and other containers
    # where nb_frames is missing). Slightly slower but accurate.
    if frame_count <= 0:
        try:
            count_cmd = [
                ffprobe,
                "-v",
                "quiet",
                "-select_streams",
                "v:0",
                "-count_packets",
                "-show_entries",
                "stream=nb_read_packets",
                "-print_format",
                "csv=p=0",
                "-protocol_whitelist",
                protocol_whitelist,
                *(["-f", input_format] if input_format else []),
                "-i",
                _local_file_url(path),
            ]
            count_cmd, extra = _prepare(count_cmd, [path], [])
            count_result = subprocess.run(
                count_cmd,
                **extra,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if count_result.returncode == 0 and count_result.stdout.strip():
                frame_count = int(count_result.stdout.strip())
        except Exception:
            pass

    if frame_count <= 0:
        duration = float(video_stream.get("duration", 0) or data.get("format", {}).get("duration", 0))
        if duration > 0:
            frame_count = int(duration * fps)

    width = int(video_stream.get("width", 0))
    height = int(video_stream.get("height", 0))
    if round(_display_rotation(video_stream)) % 360 in (90, 270):
        width, height = height, width

    return {
        "fps": round(fps, 4),
        "width": width,
        "height": height,
        "frame_count": frame_count,
        "codec": video_stream.get("codec_name", "unknown"),
        "duration": float(video_stream.get("duration", 0) or data.get("format", {}).get("duration", 0)),
    }


def extract_frames(
    video_path: str,
    out_dir: str,
    pattern: str = "frame_%06d.png",
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    total_frames: int = 0,
    max_frames: int | None = None,
    input_format: str | None = None,
    protocol_whitelist: str = "file",
    timeout: float = 600,
) -> int:
    """Extract video frames to PNG image sequence.

    Frames are written next to out_dir, which is only created or replaced once
    every frame is there. A failed or cancelled run leaves it untouched.

    Args:
        video_path: Path to input video file.
        out_dir: Directory the finished frames end up in.
        pattern: Frame filename pattern (FFmpeg style).
        on_progress: Callback(current_frame, total_frames).
        cancel_event: Set to cancel extraction.
        total_frames: Expected total (for progress). Probed if 0.

    Returns:
        Number of frames extracted, 0 when cancelled.

    Raises:
        RuntimeError if ffmpeg is not found or extraction fails.
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")

    # Probe for total if not provided
    if total_frames <= 0:
        try:
            video_info = probe_video(video_path, input_format=input_format, protocol_whitelist=protocol_whitelist)
            total_frames = video_info.get("frame_count", 0)
        except Exception:
            total_frames = 0

    # Always start from the first frame: seeking to a frame number lands one
    # frame off at some rates and is wrong for a variable frame rate.
    partial_dir = out_dir.rstrip("/\\") + ".partial"
    shutil.rmtree(partial_dir, ignore_errors=True)
    os.makedirs(partial_dir)
    try:
        finished = _run_extraction(
            [
                ffmpeg,
                "-protocol_whitelist",
                protocol_whitelist,
                *(["-f", input_format] if input_format else []),
                "-i",
                _local_file_url(video_path),
                "-start_number",
                "0",
                *_passthrough_args(ffmpeg),
                *(["-frames:v", str(max_frames)] if max_frames is not None else []),
                os.path.join(partial_dir, pattern),
                "-y",
            ],
            video_path,
            partial_dir,
            on_progress=on_progress if total_frames > 0 else None,
            total_frames=total_frames,
            cancel_event=cancel_event,
            timeout=timeout,
        )
        if not finished:
            return 0
        extracted = len([f for f in os.listdir(partial_dir) if f.lower().endswith(".png")])
        if os.path.isdir(out_dir):
            shutil.rmtree(out_dir)
        os.replace(partial_dir, out_dir)
    finally:
        shutil.rmtree(partial_dir, ignore_errors=True)
    logger.info(f"Extracted {extracted} frames to {out_dir}")
    return extracted


def _run_extraction(
    cmd: list[str],
    video_path: str,
    out_dir: str,
    *,
    on_progress: Callable[[int, int], None] | None,
    total_frames: int,
    cancel_event: threading.Event | None,
    timeout: float,
) -> bool:
    """Run FFmpeg for extract_frames(). Returns False when cancelled."""
    logger.info(f"Extracting frames: {video_path} -> {out_dir}")

    cmd, extra = _prepare(cmd, [video_path], [out_dir])
    proc = subprocess.Popen(
        cmd,
        **extra,
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )

    deadline = time.monotonic() + timeout
    frame_re = re.compile(r"frame=\s*(\d+)")

    # Read stderr in a background thread so cancel checks aren't blocked
    import queue as _queue

    line_q: _queue.Queue[str | None] = _queue.Queue()

    def _reader():
        for ln in proc.stderr:
            line_q.put(ln)
        line_q.put(None)  # sentinel

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    try:
        while True:
            # Check cancellation every 0.2s even if no output
            if cancel_event and cancel_event.is_set():
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                logger.info("Extraction cancelled — FFmpeg killed")
                return False
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait(timeout=5)
                raise RuntimeError("FFmpeg extraction timed out")

            try:
                line = line_q.get(timeout=0.2)
            except _queue.Empty:
                # No output yet — check if process is still alive
                if proc.poll() is not None:
                    break
                continue

            if line is None:
                break  # stderr closed — process ending

            match = frame_re.search(line)
            if match:
                if on_progress:
                    on_progress(int(match.group(1)), total_frames)

        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("FFmpeg extraction timed out") from None

    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg extraction failed with code {proc.returncode}")
    return True


def stitch_video(
    in_dir: str,
    out_path: str,
    fps: float = 24.0,
    pattern: str = "frame_%06d.png",
    codec: str = "libx264",
    crf: int | None = 18,
    pixel_format: str = "yuv420p",
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Stitch image sequence back into a video file.

    Args:
        in_dir: Directory containing frame images.
        out_path: Output video file path.
        fps: Frame rate.
        pattern: Frame filename pattern.
        codec: Video codec (libx264, libx265, etc.).
        crf: Quality (0-51, lower = better).
        on_progress: Callback(current_frame, total_frames).
        cancel_event: Set to cancel stitching.

    Raises:
        RuntimeError if ffmpeg is not found or stitching fails.
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")

    # Count total frames
    total_frames = len([f for f in os.listdir(in_dir) if os.path.splitext(f)[1].lower() in FRAME_EXTS])

    cmd = [
        ffmpeg,
        "-framerate",
        str(fps),
        "-start_number",
        "0",
        "-i",
        os.path.join(in_dir, pattern),
        "-c:v",
        codec,
    ]
    if crf is not None:
        cmd.extend(["-crf", str(crf)])
    cmd.extend(
        [
            "-pix_fmt",
            pixel_format,
            out_path,
            "-y",
        ]
    )

    logger.info(f"Stitching video: {in_dir} -> {out_path}")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )

    frame_re = re.compile(r"frame=\s*(\d+)")

    try:
        for line in proc.stderr:
            if cancel_event and cancel_event.is_set():
                try:
                    proc.stdin.write("q\n")
                    proc.stdin.flush()
                except Exception:
                    pass
                proc.wait(timeout=5)
                logger.info("Stitching cancelled")
                return

            match = frame_re.search(line)
            if match:
                current = int(match.group(1))
                if on_progress and total_frames > 0:
                    on_progress(current, total_frames)

        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("FFmpeg stitching timed out") from None

    if proc.returncode != 0 and not (cancel_event and cancel_event.is_set()):
        raise RuntimeError(f"FFmpeg stitching failed with code {proc.returncode}")

    logger.info(f"Video stitched: {out_path}")


def write_video_metadata(clip_root: str, metadata: dict) -> None:
    """Write video metadata sidecar JSON to clip root.

    Metadata typically includes: source_path, fps, width, height,
    frame_count, codec, duration.
    """
    path = os.path.join(clip_root, _METADATA_FILENAME)
    with open(path, "w") as f:
        json.dump(metadata, f, indent=2)
    logger.debug(f"Video metadata written: {path}")


def read_video_metadata(clip_root: str) -> dict | None:
    """Read video metadata sidecar from clip root. Returns None if not found."""
    path = os.path.join(clip_root, _METADATA_FILENAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.debug(f"Failed to read video metadata: {e}")
        return None
