"""Backend service — scan clips, run CorridorKey v2 inference, publish outputs.

This module is the single entry point used by the API job worker
(``web/api/worker.py``), the node agent (``web/node/agent.py``), and the
subprocess shim (``web/shared/gpu_subprocess.py``).

CorridorKey v2 integration notes:
    * All inference runs through the vendored ``corridorkey`` package via
      :mod:`backend.v2_engine`. Clips are processed whole in a single pass —
      CorridorKey v2 produces alpha, foreground, cutout and checker-comp
      outputs natively, so the old GVM and VideoMaMa pre-pass stages no
      longer exist.
    * ``run_gvm`` and ``run_videomama`` remain as thin aliases of
      ``run_inference`` so existing job types keep working; each logs that
      the pre-pass was folded into the v2 inference.
    * ``skip_stems`` and ``frame_range`` are accepted for backward
      compatibility but ignored — v2 processes whole clips and resumes via
      the output manifest instead.
    * The v2 stack (torch + corridorkey) is imported lazily — this module
      never imports torch at import time, so API-server processes stay
      lightweight until a GPU job actually runs.

Model Residency Policy:
    Only ONE heavy model is loaded at a time (the v2 runtime).
    ``unload_engines()`` offloads it and clears the device cache.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from dataclasses import asdict, dataclass
from typing import Callable

# Enable OpenEXR support (must be before cv2 import)
os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")

from .clip_state import ClipEntry, ClipState, scan_clips_dir
from .errors import CorridorKeyError, JobCancelledError
from .job_queue import GPUJob, GPUJobQueue
from .validators import ensure_output_dirs

logger = logging.getLogger(__name__)


@dataclass
class InferenceParams:
    """Frozen parameters for a single inference job.

    ``input_is_linear`` and ``despill_strength`` map onto CorridorKey v2's
    InferenceConfig; the rest are legacy v1 knobs kept so existing job
    payloads keep validating (v2 handles despilling and matting internally —
    backend.v2_engine warns when a legacy knob is set to a non-default value).
    """

    input_is_linear: bool = False
    despill_strength: float = 1.0  # 0.0 to 1.0
    auto_despeckle: bool = True
    despeckle_size: int = 400
    refiner_scale: float = 1.0

    def to_dict(self) -> dict:
        return asdict(self)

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


@dataclass
class FrameResult:
    """Result summary for a single processed frame (no numpy in this struct)."""

    frame_index: int
    input_stem: str
    success: bool
    warning: str | None = None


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
        self._engine = None
        self._device: str = "cpu"
        self._job_queue: GPUJobQueue | None = None
        # GPU mutex — serializes ALL model operations (Codex: thread safety)
        self._gpu_lock = threading.Lock()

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
        try:
            import torch

            if torch.cuda.is_available():
                return torch.cuda.memory_allocated(0) / (1024**2)
        except Exception:
            pass
        return 0.0

    @staticmethod
    def _safe_offload(obj: object) -> None:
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

    def _get_engine(self):
        """Lazily load the CorridorKey v2 runtime model.

        The caller must hold ``_gpu_lock``. The v2 stack is imported here —
        not at module import — so API-server processes never load torch
        unless a GPU job actually runs. Raises RuntimeError (via
        RuntimePaths.validate()) when weights have not been downloaded yet.
        """
        if self._engine is None:
            from . import v2_engine

            logger.info("Loading CorridorKey v2 runtime model on %s", self._device)
            t0 = time.monotonic()
            self._engine = v2_engine.load_runtime_model(device=self._device)
            logger.info("CorridorKey v2 runtime loaded in %.1fs", time.monotonic() - t0)
        return self._engine

    def unload_engines(self) -> None:
        """Free GPU memory by unloading all engines."""
        self._safe_offload(self._engine)
        self._engine = None
        try:
            from device_utils import clear_device_cache

            clear_device_cache(self._device)
        except ImportError:
            logger.debug("device_utils not available for cache clear during unload")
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
        tmp_path = manifest_path + ".tmp"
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
        on_warning: Callable[[str], None] | None = None,
        skip_stems: set[str] | None = None,
        output_config: OutputConfig | None = None,
        frame_range: tuple[int, int] | None = None,
    ) -> list[FrameResult]:
        """Run CorridorKey v2 inference on a single clip (whole clip, one pass).

        Args:
            clip: Must have an input_asset (Frames/ sequence or Source/ video).
                CorridorKey v2 produces alpha natively, so no alpha_asset or
                pre-pass model is required.
            params: Frozen inference parameters.
            job: Optional GPUJob for cancel checking.
            on_progress: Called with (clip_name, frames_done, total_frames).
            on_warning: Called with warning messages for non-fatal issues.
            skip_stems: Accepted for backward compatibility; ignored — v2
                processes whole clips and resumes via the output manifest.
            output_config: Which outputs to write and their formats.
            frame_range: Accepted for backward compatibility; ignored — v2
                processes whole clips in a single pass.

        Returns:
            List of FrameResult, one per input frame.

        Raises:
            JobCancelledError: If job.is_cancelled becomes True.
            CorridorKeyError: If the clip has no input asset.
            RuntimeError: If v2 weights are missing or inference fails.
        """
        if clip.input_asset is None:
            raise CorridorKeyError(f"Clip '{clip.name}' missing input asset")

        cfg = output_config or OutputConfig()
        total = clip.input_asset.frame_count
        if total <= 0:
            logger.warning("Clip '%s': input reports 0 frames", clip.name)

        if skip_stems:
            logger.warning(
                "Clip '%s': skip_stems ignored — CorridorKey v2 processes whole clips "
                "(resume is handled by the output manifest)",
                clip.name,
            )
        if frame_range:
            logger.warning(
                "Clip '%s': frame_range %s ignored — CorridorKey v2 processes whole clips",
                clip.name,
                frame_range,
            )

        # Import here so the heavy v2 stack (torch) only loads when a job runs.
        from . import v2_engine

        t_start = time.monotonic()

        with self._gpu_lock:
            engine = self._get_engine()

            dirs = ensure_output_dirs(clip.root_path)
            # Write run manifest (Codex: resume must know which outputs were enabled)
            self._write_manifest(dirs["root"], cfg, params)

            scratch = v2_engine.make_scratch_dir(clip.name)

            def _progress(frames_done: int) -> None:
                if job is not None and job.is_cancelled:
                    raise JobCancelledError(clip.name, frames_done)
                if on_progress is not None:
                    on_progress(clip.name, min(frames_done, total), total)

            v2_engine.run_clip_inference(
                engine,
                clip.input_asset.path,
                scratch,
                params=params,
                output_config=cfg,
                clip_name=clip.name,
                on_progress=_progress,
                should_cancel=lambda: bool(job and job.is_cancelled),
            )

            published = v2_engine.publish_outputs(scratch, clip.root_path, cfg, clip.name)
            # Scratch is disposable once published (make_scratch_dir clears it on
            # the next run); drop it so large EXR sequences don't linger in the
            # temp dir between jobs.
            shutil.rmtree(scratch, ignore_errors=True)

        for dir_key, count in published.items():
            if count == 0:
                if on_warning is not None:
                    on_warning(f"Clip '{clip.name}': no frames published for '{dir_key}'")
                else:
                    logger.warning("Clip '%s': no frames published for '%s'", clip.name, dir_key)

        try:
            clip.transition_to(ClipState.COMPLETE)
        except Exception as e:
            logger.warning(f"Clip '{clip.name}': state transition to COMPLETE failed: {e}")

        t_total = time.monotonic() - t_start
        logger.info(
            "Clip '%s': CorridorKey v2 inference complete — %d frame(s) published across %d output(s) in %.1fs",
            clip.name,
            total,
            len(published),
            t_total,
        )

        return [FrameResult(frame_index=i, input_stem=f"{i:05d}", success=True) for i in range(total)]

    # --- Backward-compat aliases (pre-passes folded into v2 inference) ---

    def run_gvm(
        self,
        clip: ClipEntry,
        job: GPUJob | None = None,
        on_progress: Callable[[str, int, int], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
        frame_range: tuple[int, int] | None = None,
    ) -> None:
        """Alias of run_inference — the GVM pre-pass no longer exists.

        CorridorKey v2 produces alpha natively, so GVM_ALPHA jobs run the
        full v2 inference instead. Kept so existing job payloads and call
        sites (web/api/worker.py, web/node/agent.py,
        web/shared/gpu_subprocess.py) keep working.
        """
        logger.info(
            "Clip '%s': run_gvm called — GVM pre-pass removed in CorridorKey v2; running full v2 inference",
            clip.name,
        )
        self.run_inference(
            clip,
            InferenceParams(),
            job=job,
            on_progress=on_progress,
            on_warning=on_warning,
            frame_range=frame_range,
        )

    def run_videomama(
        self,
        clip: ClipEntry,
        job: GPUJob | None = None,
        on_progress: Callable[[str, int, int], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        chunk_size: int = 50,
    ) -> None:
        """Alias of run_inference — the VideoMaMa pre-pass no longer exists.

        CorridorKey v2 produces alpha natively, so VIDEOMAMA_ALPHA jobs run
        the full v2 inference instead. ``on_status`` and ``chunk_size`` are
        accepted and ignored — v2 has no chunked pre-pass.
        """
        logger.info(
            "Clip '%s': run_videomama called — VideoMaMa pre-pass removed in CorridorKey v2; running full v2 inference",
            clip.name,
        )
        self.run_inference(
            clip,
            InferenceParams(),
            job=job,
            on_progress=on_progress,
            on_warning=on_warning,
        )
