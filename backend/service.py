"""Backend service — scan clips, run inference, publish outputs.

This module is the single entry point used by the API job worker
(``web/api/worker.py``), the node agent (``web/node/agent.py``), and the
subprocess shim (``web/shared/gpu_subprocess.py``).

Inference always uses :mod:`backend.v2_engine`. API-server processes never
import torch until a GPU job actually runs.

Model Residency Policy:
    Only ONE heavy model is loaded at a time. ``unload_engines()`` offloads
    it and clears the device cache.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import asdict, dataclass
from typing import Callable

# Enable OpenEXR support (must be before cv2 import)
os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")

from .clip_state import ClipEntry, ClipState, scan_clips_dir
from .engine import (
    EngineVersion,
    FrameResult,
    InferenceEngine,
    create_engine,
    safe_offload,
    vram_allocated_mb,
)
from .job_queue import GPUJob, GPUJobQueue
from .validators import ensure_output_dirs

__all__ = ["CorridorKeyService", "FrameResult", "InferenceParams", "OutputConfig"]

logger = logging.getLogger(__name__)

_engine_logged = False


@dataclass
class InferenceParams:
    """Frozen parameters for a single inference job.

    ``input_is_linear`` and ``despill_strength`` map onto CorridorKey 2.0's
    InferenceConfig; legacy fields remain accepted for old clients. ``engine``
    is accepted but ignored because all jobs use v2.
    """

    input_is_linear: bool = False
    despill_strength: float = 1.0  # 0.0 to 1.0
    time_awareness: str = "auto"
    frame_start: int | None = None
    frame_end: int | None = None
    linear_brightness: float = 1.0
    linear_contrast: float = 1.0
    linear_contrast_pivot: float = 0.18
    exr_depth: str = "half"
    alpha_hint: dict | None = None
    auto_despeckle: bool = True
    despeckle_size: int = 400
    refiner_scale: float = 1.0
    engine: str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        if d["engine"] is None:
            del d["engine"]  # keep payloads/manifests identical when no override is set
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "InferenceParams":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class OutputConfig:
    """Which output types to produce and their format.

    Defaults: Processed (comp-ready RGBA EXR) + Comp (PNG preview) enabled.
    FG and Matte disabled by default — most users only need Processed.
    Advanced users can enable FG/Matte for separate-pass compositing.
    """

    fg_enabled: bool = False
    fg_format: str = "exr"  # "exr" or "png"
    matte_enabled: bool = False
    matte_format: str = "exr"
    comp_enabled: bool = True
    comp_format: str = "png"
    processed_enabled: bool = True
    processed_format: str = "exr"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "OutputConfig":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in d.items() if k in known})

    @property
    def enabled_outputs(self) -> list[str]:
        """Return list of enabled output names for manifest."""
        out = []
        if self.fg_enabled:
            out.append("fg")
        if self.matte_enabled:
            out.append("matte")
        if self.comp_enabled:
            out.append("comp")
        if self.processed_enabled:
            out.append("processed")
        return out


class CorridorKeyService:
    """Main backend service — scan, validate, process, write.

    Usage:
        service = CorridorKeyService()
        clips = service.scan_clips("/path/to/ClipsForInference")
        ready = service.get_clips_by_state(clips, ClipState.RAW)

        for clip in ready:
            params = InferenceParams(despill_strength=0.8)
            service.run_inference(clip, params, on_progress=my_callback)
    """

    def __init__(self):
        self._impl: InferenceEngine | None = None
        self._impl_version: EngineVersion | None = None
        self._device: str = "cpu"
        self._job_queue: GPUJobQueue | None = None
        # GPU mutex — serializes ALL model operations (Codex: thread safety)
        self._gpu_lock = threading.Lock()
        global _engine_logged
        if not _engine_logged:
            _engine_logged = True
            logger.info("Inference engine: CorridorKey 2.0")

    @property
    def job_queue(self) -> GPUJobQueue:
        """Lazy-init GPU job queue (only needed when UI is running)."""
        if self._job_queue is None:
            self._job_queue = GPUJobQueue()
        return self._job_queue

    # --- Device & Engine Management ---

    def detect_device(self) -> str:
        """Detect best available compute device using centralized device_utils."""
        try:
            from device_utils import is_rocm_system, resolve_device

            rocm = is_rocm_system()
            self._device = resolve_device()
        except ImportError:
            rocm = False
            self._device = "cpu"
            logger.warning("device_utils not available — using CPU")
        logger.info(f"Compute device: {self._device} (ROCm detected: {rocm})")
        return self._device

    def get_vram_info(self) -> dict[str, float]:
        """Get GPU VRAM info in GB. Returns empty dict if not CUDA."""
        try:
            import torch

            if not torch.cuda.is_available():
                return {}
            props = torch.cuda.get_device_properties(0)
            total_bytes = props.total_memory
            reserved = torch.cuda.memory_reserved(0)
            return {
                "total": total_bytes / (1024**3),
                "reserved": reserved / (1024**3),
                "allocated": torch.cuda.memory_allocated(0) / (1024**3),
                "free": (total_bytes - reserved) / (1024**3),
                "name": torch.cuda.get_device_name(0),
            }
        except Exception as e:
            logger.debug(f"VRAM query failed: {e}")
            return {}

    @staticmethod
    def _vram_allocated_mb() -> float:
        """Return current VRAM allocated in MB, or 0 if unavailable."""
        return vram_allocated_mb()

    @staticmethod
    def _safe_offload(obj: object) -> None:
        """Move a model's GPU tensors to CPU before dropping the reference."""
        safe_offload(obj)

    @staticmethod
    def _resolve_version(params: InferenceParams | None = None) -> EngineVersion:
        """All jobs use CorridorKey 2.0, including legacy v1 requests."""
        return "v2"

    def _select_impl(self, version: EngineVersion | None = None) -> InferenceEngine:
        """Return the single supported inference implementation."""
        if self._impl is None:
            self._impl = create_engine("v2")
            self._impl_version = "v2"
            logger.info("Selected CorridorKey inference engine: v2")
        return self._impl

    def _get_engine(self, version: EngineVersion | None = None):
        """Lazily load the inference model of the selected engine.

        The caller must hold ``_gpu_lock``. Raises RuntimeError when the
        engine's package or weights are missing.
        """
        return self._select_impl(version).load_model(self._device)

    def is_engine_loaded(self) -> bool:
        """True if the inference model is already loaded in VRAM."""
        return self._impl is not None and self._impl.is_loaded()

    def _clear_device_cache(self) -> None:
        try:
            from device_utils import clear_device_cache

            clear_device_cache(self._device)
        except ImportError:
            logger.debug("device_utils not available for cache clear")

    def unload_engines(self) -> None:
        """Free GPU memory by unloading all engines."""
        if self._impl is not None:
            self._impl.unload()
        self._clear_device_cache()
        logger.info("All engines unloaded, VRAM freed")

    # --- Clip Scanning ---

    def scan_clips(
        self,
        clips_dir: str,
        allow_standalone_videos: bool = True,
    ) -> list[ClipEntry]:
        """Scan a directory for clip folders."""
        return scan_clips_dir(clips_dir, allow_standalone_videos=allow_standalone_videos)

    def get_clips_by_state(
        self,
        clips: list[ClipEntry],
        state: ClipState,
    ) -> list[ClipEntry]:
        """Filter clips by state."""
        return [c for c in clips if c.state == state]

    # --- Manifest ---

    def _write_manifest(
        self,
        output_root: str,
        output_config: OutputConfig,
        params: InferenceParams,
    ) -> None:
        """Write run manifest recording expected outputs/extensions per run.

        Codex: base resume on manifest, not hardcoded FG/Matte intersection.
        Uses atomic write (tmp + rename) to prevent corruption.
        """
        # Written by shard (keep_range) jobs too: it holds no frame range, so
        # every shard of a clip writes the same content, and completed_stems()
        # needs it to know which outputs to expect.
        manifest = {
            "version": 1,
            "enabled_outputs": output_config.enabled_outputs,
            "formats": {
                "fg": output_config.fg_format,
                "matte": output_config.matte_format,
                "comp": output_config.comp_format,
                "processed": output_config.processed_format,
            },
            "params": params.to_dict(),
        }
        manifest_path = os.path.join(output_root, ".corridorkey_manifest.json")
        # Unique per writer: shards on shared storage write concurrently.
        tmp_path = f"{manifest_path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp_path, "w") as f:
                json.dump(manifest, f, indent=2)
            # Atomic replace (os.replace is atomic on both POSIX and Windows)
            os.replace(tmp_path, manifest_path)
        except Exception as e:
            logger.warning(f"Failed to write manifest: {e}")
            # Clean up orphaned temp file
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    # --- Processing ---

    def run_inference(
        self,
        clip: ClipEntry,
        params: InferenceParams,
        job: GPUJob | None = None,
        on_progress: Callable[[str, int, int], None] | None = None,
        on_phase_progress: Callable[[str, str, int, int], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
        skip_stems: set[str] | None = None,
        output_config: OutputConfig | None = None,
        frame_range: tuple[int, int] | None = None,
        keep_range: tuple[int, int] | None = None,
        temporal_profile: dict | None = None,
    ) -> list[FrameResult]:
        """Run CorridorKey 2.0 inference on a complete clip.

        Args:
            clip: An input asset is required; v2 produces alpha natively.
            params: Frozen inference parameters; legacy engine fields are ignored.
            job: Optional GPUJob for cancel checking.
            on_progress: Called with (clip_name, frames_done, total_frames).
            on_warning: Called with warning messages for non-fatal issues.
            skip_stems: Frame stems to skip (currently ignored by v2).
            output_config: Which outputs to write and their formats.
            frame_range: Optional inclusive, zero-based frame range to process.
            keep_range: Optional inclusive range inside frame_range; only these
                frames are published (the rest are run-in and tail).
            temporal_profile: Optional {"chunk", "stride"} to use exactly,
                instead of picking temporal windows from free VRAM.

        Returns:
            List of FrameResult for each frame.

        Raises:
            JobCancelledError: If job.is_cancelled becomes True.
            CorridorKeyError: Missing assets or other fatal clip problems.
            RuntimeError: If the engine package or weights are missing.
        """
        cfg = output_config or OutputConfig()
        version = self._resolve_version(params)

        with self._gpu_lock:
            impl = self._select_impl(version)
            impl.check_clip(clip)
            model = impl.load_model(self._device)

        dirs = ensure_output_dirs(clip.root_path)
        # Write run manifest (Codex: resume must know which outputs were enabled)
        self._write_manifest(dirs["root"], cfg, params)

        run = impl.run_clip(
            model,
            clip,
            params,
            cfg,
            gpu_lock=self._gpu_lock,
            job=job,
            on_progress=on_progress,
            on_phase_progress=on_phase_progress,
            on_warning=on_warning,
            skip_stems=skip_stems,
            frame_range=frame_range,
            keep_range=keep_range,
            temporal_profile=temporal_profile,
        )
        published = impl.publish_outputs(run, clip, cfg)

        for dir_key, count in published.items():
            if count == 0:
                if on_warning is not None:
                    on_warning(f"Clip '{clip.name}': no frames published for '{dir_key}'")
                else:
                    logger.warning("Clip '%s': no frames published for '%s'", clip.name, dir_key)

        if run.complete:
            try:
                clip.transition_to(ClipState.COMPLETE)
            except Exception as e:
                logger.warning(f"Clip '{clip.name}': state transition to COMPLETE failed: {e}")

        return run.results

    # --- Single-Frame Reprocess ---

    def reprocess_single_frame(
        self,
        clip: ClipEntry,
        params: InferenceParams,
        frame_index: int,
        job: GPUJob | None = None,
    ) -> dict | None:
        """Per-frame preview is not supported by the v2 whole-clip model."""
        return None

    # --- Legacy job aliases ---

    def run_gvm(
        self,
        clip: ClipEntry,
        job: GPUJob | None = None,
        on_progress: Callable[[str, int, int], None] | None = None,
        on_phase_progress: Callable[[str, str, int, int], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
        frame_range: tuple[int, int] | None = None,
        params: InferenceParams | None = None,
        output_config: OutputConfig | None = None,
    ) -> None:
        """Run a legacy GVM job as full v2 inference."""
        params = params or InferenceParams()
        self.run_inference(
            clip,
            params,
            job=job,
            on_progress=on_progress,
            on_phase_progress=on_phase_progress,
            on_warning=on_warning,
            frame_range=frame_range,
            output_config=output_config,
        )

    def run_videomama(
        self,
        clip: ClipEntry,
        job: GPUJob | None = None,
        on_progress: Callable[[str, int, int], None] | None = None,
        on_phase_progress: Callable[[str, str, int, int], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        chunk_size: int = 50,
        params: InferenceParams | None = None,
        output_config: OutputConfig | None = None,
    ) -> None:
        """Run a legacy VideoMaMa job as full v2 inference."""
        params = params or InferenceParams()
        self.run_inference(
            clip,
            params,
            job=job,
            on_progress=on_progress,
            on_phase_progress=on_phase_progress,
            on_warning=on_warning,
            output_config=output_config,
        )
