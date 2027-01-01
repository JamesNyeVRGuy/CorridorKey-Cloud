"""Map naturally ordered frame filenames to unique output frame numbers."""

from __future__ import annotations

import os
import re

_TRAILING_DIGITS = re.compile(r"(\d+)$")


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
