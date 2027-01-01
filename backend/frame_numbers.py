"""Which files are frames, and the output frame number of each one."""

from __future__ import annotations

import os
import re

# The formats the engine reads. Upload, counting, ranges, price and keying all use this.
FRAME_EXTS = frozenset({".exr", ".png", ".jpg", ".jpeg"})
SUPPORTED_FRAMES_TEXT = f"Supported formats: {', '.join(sorted(FRAME_EXTS))}."
# Other image formats: refused by name, so that no frame is dropped without notice.
_UNSUPPORTED_IMAGE_EXTS = frozenset(
    {".tif", ".tiff", ".bmp", ".dpx", ".cin", ".tga", ".psd", ".webp", ".gif", ".heic", ".jp2", ".hdr"}
)

_TRAILING_DIGITS = re.compile(r"(\d+)$")


def is_sidecar_file(path: str) -> bool:
    """True for hidden files and the litter that file managers leave in folders."""
    parts = path.replace("\\", "/").split("/")
    return any(part.startswith(".") or part == "__MACOSX" for part in parts) or parts[-1].lower() in {
        "thumbs.db",
        "desktop.ini",
    }


def unsupported_images(names: list[str]) -> list[str]:
    """Return the names that are images in a format that cannot be keyed."""
    return sorted(
        name
        for name in names
        if os.path.splitext(name)[1].lower() in _UNSUPPORTED_IMAGE_EXTS and not is_sidecar_file(name)
    )


def list_names(names: list[str], limit: int = 5, full_paths: bool = False) -> str:
    """Join file names for a message, shortening long lists."""
    shown = ", ".join(name if full_paths else os.path.basename(name) for name in names[:limit])
    return f"{shown} and {len(names) - limit} more" if len(names) > limit else shown


def trailing_frame_digits(name: str) -> str | None:
    """Return the digit string at the end of *name*'s stem, or None."""
    stem = os.path.splitext(os.path.basename(name))[0]
    match = _TRAILING_DIGITS.search(stem)
    return match.group(1) if match else None


def unique_trailing_numbers(names: list[str] | tuple[str, ...]) -> list[int] | None:
    """Return trailing integers if every name has one and they are all distinct."""
    numbers: list[int] = []
    seen: set[int] = set()
    for name in names:
        digits = trailing_frame_digits(name)
        if digits is None:
            return None
        number = int(digits)
        if number in seen:
            return None
        seen.add(number)
        numbers.append(number)
    return numbers


def resolve_frame_numbers(names: list[str] | tuple[str, ...]) -> list[int]:
    """Return one output frame number per name in *names* (all files, natural order).

    Uses each file's trailing integer when every file has one and they are all
    distinct; otherwise falls back to 0-based positions ``0..len(names)-1``.
    """
    trailing = unique_trailing_numbers(names)
    return trailing if trailing is not None else list(range(len(names)))
