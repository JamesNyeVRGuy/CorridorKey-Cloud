"""Opaque file names for inputs sent to render nodes.

Uploaded frames keep their original filenames, which often carry client or
project names. Nodes using the job-keyed file routes see aliases instead.
An alias keeps the sort order of the listing and the output frame number,
which output files are named after.
"""

from __future__ import annotations

import os

from backend.frame_numbers import trailing_frame_digits, unique_trailing_numbers
from backend.project import _IMAGE_EXTS, _VIDEO_EXTS

# Hidden files a node needs; every other hidden file is left out.
_NEEDED_HIDDEN = frozenset({".alpha_hint.json"})


def node_file_aliases(names: list[str]) -> dict[str, str]:
    """Map alias -> real name for one pass directory, preserving the order of *names*.

    If every visible file is already named by a distinct number only, names are unchanged.
    """
    visible = [n for n in names if not n.startswith(".") or n in _NEEDED_HIDDEN]
    plain = [n for n in visible if not n.startswith(".")]
    if all(os.path.splitext(n)[0].isdecimal() for n in plain) and unique_trailing_numbers(plain) is not None:
        return {n: n for n in visible}

    frame_names = [n for n in plain if os.path.splitext(n)[1].lower() in _IMAGE_EXTS]
    use_trailing_frames = unique_trailing_numbers(frame_names) is not None
    frame_positions = {name: pos for pos, name in enumerate(frame_names)}

    aliases: dict[str, str] = {}
    for index, name in enumerate(visible):
        if name.startswith("."):
            aliases[name] = name
            continue
        _stem, ext = os.path.splitext(name)
        lower_ext = ext.lower()
        if lower_ext not in _IMAGE_EXTS | _VIDEO_EXTS:
            ext = ".bin"
            suffix = "x"
        elif lower_ext in _IMAGE_EXTS:
            if use_trailing_frames:
                digits = trailing_frame_digits(name)
                suffix = f"_{digits}" if digits is not None else f"_{frame_positions[name]}"
            else:
                suffix = f"_{frame_positions[name]}"
        else:
            digits = trailing_frame_digits(name)
            # "x" ends the stem in a non-digit, so no frame number is invented.
            suffix = f"_{digits}" if digits is not None else "x"
        aliases[f"{index:06d}{suffix}{ext}"] = name
    return aliases
