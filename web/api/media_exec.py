"""Confine this process, then exec ffmpeg or ffprobe.

Usage: ``python -I -S media_exec.py <policy json> <absolute binary> [args...]``.
The policy lists the paths the command may read and the directories it may
write, plus its resource limits. Sockets are denied, so it has no network.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys


def _load_confine():
    # Loaded by path: putting this directory on sys.path would shadow stdlib modules.
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media_confine.py")
    spec = importlib.util.spec_from_file_location("media_confine", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    policy = json.loads(sys.argv[1])
    command = sys.argv[2:]
    confine = _load_confine()
    confine.set_limits(policy["memory_bytes"], policy["cpu_seconds"], policy["file_bytes"], 256)
    binary = os.path.realpath(command[0])
    confine.restrict_filesystem(
        read=policy["read"],
        write=[*policy["write"], "/dev/null"],
        execute=[*confine.runtime_paths(), binary],
    )
    confine.block_syscalls(allow_exec=True)
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
