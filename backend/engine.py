"""Inference engine selection for the backend service.

CorridorKey-Cloud can run clips through either the original v1 pipeline
(``CorridorKeyModule`` + GVM / VideoMaMa pre-passes, see
:mod:`backend.v1_engine`) or CorridorKey 2.0 (the vendored ``corridorkey``
package, see :mod:`backend.v2_engine`).

``CK_ENGINE_VERSION`` picks the default (``v1`` until v2 is validated on
canary nodes). This module is deliberately dependency-free — it imports
neither engine package nor torch — so API-server and node processes can read
:func:`engine_version` cheaply.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .clip_state import ClipEntry
    from .job_queue import GPUJob

logger = logging.getLogger(__name__)

EngineVersion = Literal["v1", "v2"]
ENGINE_ENV_VAR = "CK_ENGINE_VERSION"
DEFAULT_ENGINE: EngineVersion = "v1"
_VALID: tuple[EngineVersion, ...] = ("v1", "v2")


def normalize_engine(value: object) -> EngineVersion | None:
    """Return ``"v1"``/``"v2"`` for a case-insensitive value, else ``None``."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned if cleaned in _VALID else None  # type: ignore[return-value]


def engine_version() -> EngineVersion:
    """Selected inference engine from ``CK_ENGINE_VERSION`` (default ``v1``).

    Case-insensitive. An unset/empty variable means the default; any other
    unrecognised value logs a warning and falls back to ``v1``.
    """
    raw = os.environ.get(ENGINE_ENV_VAR)
    if raw is None or not raw.strip():
        return DEFAULT_ENGINE
    version = normalize_engine(raw)
    if version is None:
        logger.warning(
            "Invalid %s=%r (expected 'v1' or 'v2') — falling back to %s", ENGINE_ENV_VAR, raw, DEFAULT_ENGINE
        )
        return DEFAULT_ENGINE
    return version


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
        on_warning: Callable[[str], None] | None = None,
        skip_stems: set[str] | None = None,
        frame_range: tuple[int, int] | None = None,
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


@runtime_checkable
class PrepassEngine(Protocol):
    """Optional capabilities only v1 has (alpha pre-passes, frame preview)."""

    def run_gvm(self, clip: ClipEntry, device: str, **kwargs: Any) -> None: ...

    def run_videomama(self, clip: ClipEntry, device: str, **kwargs: Any) -> None: ...

    def reprocess_frame(self, model: Any, clip: ClipEntry, params: Any, frame_index: int, **kwargs: Any) -> Any: ...


def create_engine(version: EngineVersion) -> InferenceEngine:
    """Instantiate the engine for ``version`` with a lazy import.

    Only the selected engine's module (and therefore only its model package)
    is ever imported: v1 never loads ``corridorkey``, v2 never loads
    ``CorridorKeyModule``.
    """
    if version == "v2":
        from .v2_engine import V2InferenceEngine

        return V2InferenceEngine()
    from .v1_engine import V1InferenceEngine

    return V1InferenceEngine()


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
