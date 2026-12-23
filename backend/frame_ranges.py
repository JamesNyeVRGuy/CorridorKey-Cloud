from __future__ import annotations


def inclusive_frame_slice(files: list[str], frame_range: tuple[int, int] | None) -> list[str]:
    """Select a positional frame range; both endpoints are inclusive everywhere."""
    if frame_range is None:
        return files
    start, end = frame_range
    return files[start : end + 1]
