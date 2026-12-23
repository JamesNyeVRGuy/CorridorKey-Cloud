"""Shared inference types and fixed CorridorKey 2.0 engine selection."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .clip_state import ClipEntry
    from .job_queue import GPUJob

logger = logging.getLogger(__name__)

EngineVersion = Literal["v2"]
DEFAULT_ENGINE: EngineVersion = "v2"


def normalize_engine(value: object) -> EngineVersion | None:
    """Accept legacy engine values while resolving every valid choice to v2."""
    if isinstance(value, str) and value.strip().lower() in {"v1", "v2"}:
        return "v2"
    return None


def engine_version() -> EngineVersion:
    """Return the only supported inference engine."""
    return DEFAULT_ENGINE


@dataclass
class FrameResult:
    """Result summary for a single processed frame (no numpy in this struct)."""

    frame_index: int
    input_stem: str
    success: bool
    warning: str | None = None


@dataclass
class ClipRun:
    """Outcome of :meth:`InferenceEngine.run_clip`.

    ``results`` are the per-frame summaries returned to callers.
    ``complete`` tells the service whether the clip may transition to
    COMPLETE. ``handle`` is engine-private state handed back to
    :meth:`InferenceEngine.publish_outputs` (e.g. the v2 scratch directory).
    """

    results: list[FrameResult] = field(default_factory=list)
    complete: bool = True
    handle: Any = None


@runtime_checkable
class InferenceEngine(Protocol):
    """What :class:`backend.service.CorridorKeyService` needs from an engine.

    ``params`` / ``output_config`` are the service's ``InferenceParams`` and
    ``OutputConfig`` (duck-typed here to avoid an import cycle). Engines own
    their loaded model(s) and residency; the service owns the GPU lock and
    holds it around :meth:`load_model`.
    """

    version: EngineVersion

    def check_clip(self, clip: ClipEntry) -> None:
        """Raise CorridorKeyError if ``clip`` lacks the assets this engine needs."""
        ...

    def load_model(self, device: str) -> Any:
        """Load (or return the cached) inference model on ``device``."""
        ...

    def is_loaded(self) -> bool:
        """True when the inference model is resident."""
        ...

    def unload(self) -> None:
        """Offload every model this engine holds and drop the references."""
        ...

    def run_clip(
        self,
        model: Any,
        clip: ClipEntry,
        params: Any,
        output_config: Any,
        *,
        gpu_lock: threading.Lock,
        job: GPUJob | None = None,
        on_progress: Callable[[str, int, int], None] | None = None,
        on_phase_progress: Callable[[str, str, int, int], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
        skip_stems: set[str] | None = None,
        frame_range: tuple[int, int] | None = None,
        keep_range: tuple[int, int] | None = None,
        temporal_profile: dict | None = None,
    ) -> ClipRun:
        """Run inference over one clip. Raises JobCancelledError on cancel."""
        ...

    def publish_outputs(
        self,
        run: ClipRun,
        clip: ClipEntry,
        output_config: Any,
    ) -> dict[str, int]:
        """Finalize outputs in the clip's Output/ layout.

        Returns ``{output_dir_key: frames_published}``; ``{}`` when the engine
        wrote its outputs directly during :meth:`run_clip`.
        """
        ...


def create_engine(version: EngineVersion = "v2") -> InferenceEngine:
    """Instantiate the sole supported engine; legacy values resolve to v2."""
    from .v2_engine import V2InferenceEngine

    return V2InferenceEngine()


def safe_offload(obj: object) -> None:
    """Move a model's GPU tensors to CPU before dropping the reference.

    Handles diffusers pipelines (.to('cpu')), plain nn.Modules (.cpu()),
    and objects with an explicit unload() method.
    """
    if obj is None:
        return
    logger.debug(f"Offloading model: {type(obj).__name__}")
    try:
        if hasattr(obj, "unload"):
            obj.unload()
        elif hasattr(obj, "to"):
            obj.to("cpu")
        elif hasattr(obj, "cpu"):
            obj.cpu()
    except Exception as e:
        logger.debug(f"Model offload warning: {e}")


def vram_allocated_mb() -> float:
    """Return current VRAM allocated in MB, or 0 if unavailable."""
    try:
        import torch

        if torch.cuda.is_available():
            return torch.cuda.memory_allocated(0) / (1024**2)
    except Exception:
        pass
    return 0.0
