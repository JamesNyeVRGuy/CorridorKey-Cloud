"""Shared VRAM requirements and matching helpers for nodes and jobs."""

from __future__ import annotations

import os
from typing import Any

# Cards sold as 4 GB often report ~3.8-4.0 GB usable VRAM in nvidia-smi/torch.
VRAM_TOLERANCE_GB = 0.3

DEFAULT_MIN_NODE_VRAM_GB = 4.0

MIN_VRAM_INFERENCE_1440P_GB = 4.0
MIN_VRAM_INFERENCE_HIGH_RES_GB = 6.0
MIN_VRAM_MATTE_GB = 10.0

# Total pixel budget for 1440p (2560x1440 = 3,686,400 px), independent of orientation.
MAX_1440P_PIXELS = 2560 * 1440


def get_min_node_vram_gb() -> float:
    """Return the configured minimum node VRAM in GB (0 disables the check)."""
    raw = os.environ.get("CK_MIN_NODE_VRAM_GB", str(DEFAULT_MIN_NODE_VRAM_GB)).strip()
    if not raw:
        return DEFAULT_MIN_NODE_VRAM_GB
    return max(0.0, float(raw))


def vram_meets_requirement(available_gb: float, required_gb: float) -> bool:
    """Return True if *available_gb* satisfies *required_gb* within tolerance."""
    if required_gb <= 0:
        return True
    return (available_gb + VRAM_TOLERANCE_GB + 1e-6) >= required_gb


def node_vram_for_gpu(node: Any, gpu_index: int | None = None) -> float | None:
    """Return the registered VRAM (GB) for *gpu_index* on *node*.

    - When *node.gpus* is non-empty and *gpu_index* matches a slot with positive
      VRAM, returns that slot's ``vram_total_gb``.
    - When *gpu_index* is absent or does not match a known slot, falls back to
      the smallest registered GPU with positive VRAM (never a larger one).
    - When *node.gpus* is empty (legacy single-GPU nodes), uses
      ``node.vram_total_gb`` if positive.
    - Returns ``None`` when the node reports no VRAM value (no filtering).
    """
    gpus = getattr(node, "gpus", None) or []
    if gpus:
        positive = [float(g.vram_total_gb) for g in gpus if float(getattr(g, "vram_total_gb", 0.0) or 0.0) > 0]
        if gpu_index is not None:
            for g in gpus:
                if g.index == gpu_index:
                    slot_vram = float(getattr(g, "vram_total_gb", 0.0) or 0.0)
                    if slot_vram > 0:
                        return slot_vram
                    break
        if positive:
            return min(positive)

    total = float(getattr(node, "vram_total_gb", 0.0) or 0.0)
    if total > 0:
        return total
    return None


def job_min_vram_gb(job_type: Any, width: int | None = None, height: int | None = None) -> float:
    """Return the minimum VRAM (GB) required to run a job of *job_type*.

    - GVM and VideoMaMa matte jobs: 10 GB.
    - Inference: 4 GB up to 2560x1440 total pixels (orientation-independent),
      6 GB above that or when resolution is unknown.
    - Preview reprocess, extract, stitch, and anything else: 0 GB.
    """
    value = job_type.value if hasattr(job_type, "value") else str(job_type)
    if value in ("gvm_alpha", "videomama_alpha"):
        return MIN_VRAM_MATTE_GB
    if value == "inference":
        if width is None or height is None or width <= 0 or height <= 0:
            return MIN_VRAM_INFERENCE_HIGH_RES_GB
        if width * height <= MAX_1440P_PIXELS:
            return MIN_VRAM_INFERENCE_1440P_GB
        return MIN_VRAM_INFERENCE_HIGH_RES_GB
    return 0.0
