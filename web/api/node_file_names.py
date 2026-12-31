"""Opaque file names for inputs sent to render nodes.

Uploaded frames keep their original filenames, which often carry client or
project names. Nodes using the job-keyed file routes see aliases instead.
An alias keeps the sort order of the listing and the trailing frame number,
which output files are named after.
"""

from __future__ import annotations

import os
import re

from backend.project import _IMAGE_EXTS, _VIDEO_EXTS

# Hidden files a node needs; every other hidden file is left out.
_NEEDED_HIDDEN = frozenset({".alpha_hint.json"})
_TRAILING_NUMBER = re.compile(r"(\d+)$")


def node_file_aliases(names: list[str]) -> dict[str, str]:
    """Map alias -> real name for one pass directory, preserving the order of *names*.

    If every visible file is already named by number only, names are unchanged.
    """
    visible = [n for n in names if not n.startswith(".") or n in _NEEDED_HIDDEN]
    plain = [n for n in visible if not n.startswith(".")]
    if all(os.path.splitext(n)[0].isdecimal() for n in plain):
        return {n: n for n in visible}

    aliases: dict[str, str] = {}
    for index, name in enumerate(visible):
        if name.startswith("."):
            aliases[name] = name
            continue
        stem, ext = os.path.splitext(name)
        if ext.lower() not in _IMAGE_EXTS | _VIDEO_EXTS:
            ext = ".bin"
        number = _TRAILING_NUMBER.search(stem)
        # "x" ends the stem in a non-digit, so no frame number is invented.
        suffix = f"_{number.group(1)}" if number else "x"
        aliases[f"{index:06d}{suffix}{ext}"] = name
    return aliases
