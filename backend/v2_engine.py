"""CorridorKey v2 engine adapter — framework-agnostic bridge to the vendored corridorkey package.

This module owns everything that talks to CorridorKey v2 directly:

* loading the v2 runtime model (``load_runtime_model``),
* running whole-clip inference into a per-clip scratch directory
  (``run_clip_inference``),
* publishing the resulting EXR sequences into the cloud ``Output/`` layout
  (``publish_outputs``).

It deliberately imports nothing from ``.service`` (no FastAPI, redis, or UI
types): ``params`` and ``output_config`` are duck-typed, and the model cache
plus the single-model-residency policy live in ``service.py`` behind its GPU
lock.

v2 EXR contract (see corridorkey/runtime.py::_render_predictions_exr_torch):
``fg``, ``checker`` and ``cutout`` color is scene-linear, unclamped float;
``alpha`` is a matte clamped to [0, 1]. PNG publication therefore sRGB-encodes
the RGB channels; EXR-to-EXR publication is a lossless copy. v2 writes
BGR(A) order, which matches cv2.imwrite's expectation — no channel swap.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import numpy as np

# Enable OpenEXR support (must be before cv2 import)
os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")
import cv2

from corridorkey.color_utils import linear_to_srgb, srgb_to_linear
from corridorkey.runtime import (
    InferenceConfig,
    RuntimePaths,
    WriterConfig,
    estimate_peak_vram_gb,
    load_model,
    select_vram_profile,
)
from corridorkey.runtime import (
    run_inference as _v2_run_inference,
)
from corridorkey.video_io import corridorkey_despill_average_srgb, make_checker

from .engine import ClipRun, FrameResult, safe_offload
from .errors import CorridorKeyError, FrameReadError, JobCancelledError
from .validators import ensure_output_dirs, validate_write

logger = logging.getLogger(__name__)

# Project paths — frozen-build aware (same logic as service.py)
if getattr(sys, "frozen", False):
    BASE_DIR = sys._MEIPASS
else:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (cloud output, v2 name, Output/ dir key, scratch dir glob, format attr, sRGB at publish).
# v2 EXR color (fg/checker/cutout) is scene-linear and unclamped, so PNG
# publication sRGB-encodes RGB; matte (alpha) is already in [0, 1].
_PUBLISH_MAP = (
    ("fg", "fg", "fg", "*_fg_exr", "fg_format", True),
    ("matte", "alpha", "matte", "*_alpha_exr", "matte_format", False),
    ("comp", "checker", "comp", "*_checker_comp_despill*_exr", "comp_format", True),
    ("processed", "cutout", "processed", "*_cutout_exr", "processed_format", True),
)

# v1 knobs that CorridorKey v2 handles internally — warn if the UI sends them
# non-default so the behavior change is visible in logs.
_LEGACY_KNOB_DEFAULTS = {"auto_despeckle": True, "despeckle_size": 400, "refiner_scale": 1.0}


def build_runtime_paths() -> RuntimePaths:
    """Resolve v2 runtime asset paths.

    Uses the same locations the node weight sync writes to: ``CK_WEIGHTS_DIR``
    is the root holding ``weights/`` and ``vfms/`` (default: the repo root), and
    ``CK_VMS_DIR``, when set, is the directory holding ``cradio/``, ``moge/``
    and ``rvm/`` directly. RuntimePaths.from_package() expects such a root,
    not the corridorkey/ package directory.
    """
    custom_root = os.environ.get("CK_WEIGHTS_DIR", "").strip()
    paths = RuntimePaths.from_package(custom_root or BASE_DIR)
    if custom_root:
        # Weight storage may be mounted outside the application tree, but
        # vendored runtime code (notably MoGe) remains in the package tree.
        paths = dataclasses.replace(paths, package_root=Path(BASE_DIR).resolve())
    custom_vfms = os.environ.get("CK_VMS_DIR", "").strip()
    if custom_vfms:
        vfms = Path(custom_vfms).resolve()
        paths = dataclasses.replace(
            paths,
            rvm_ckpt=vfms / "rvm" / paths.rvm_ckpt.name,
            moge_checkpoint=vfms / "moge" / paths.moge_checkpoint.name,
            cradio_dir=vfms / "cradio" / paths.cradio_dir.name,
        )
    return paths


def load_runtime_model(device: str = "cuda"):
    """Load the CorridorKey v2 runtime model onto ``device``.

    Stateless by design — model caching and the single-model-residency policy
    live in service.py, which holds the GPU lock. Raises RuntimeError (via
    RuntimePaths.validate()) when the weights have not been downloaded.
    """
    return load_model(build_runtime_paths(), device=device)


def parse_keep_range(value) -> tuple[int, int] | None:
    """Validate a ``keep_range`` job param: the inclusive frames to publish.

    Indices are positions in the source sequence, the same space as
    ``frame_range``. Returns None when unset.
    """
    if value is None:
        return None
    if not (isinstance(value, (list, tuple)) and len(value) == 2 and all(type(v) is int for v in value)):
        raise CorridorKeyError(f"keep_range must be [start, end] frame indices, got {value!r}")
    start, end = value
    if start < 0 or end < start:
        raise CorridorKeyError(f"keep_range must satisfy 0 <= start <= end, got [{start}, {end}]")
    return start, end


def parse_temporal_profile(value) -> tuple[int, int] | None:
    """Validate a ``temporal_profile`` job param into (chunk, stride)."""
    if value is None:
        return None
    chunk = value.get("chunk") if isinstance(value, dict) else None
    stride = value.get("stride") if isinstance(value, dict) else None
    if type(chunk) is not int or type(stride) is not int or not 1 <= stride <= chunk:
        raise CorridorKeyError(
            f"temporal_profile must be {{'chunk': int, 'stride': int}} with 1 <= stride <= chunk, got {value!r}"
        )
    return chunk, stride


def make_scratch_dir(job_id: str, frame_range=None) -> Path:
    """Create an isolated v2 scratch directory under the configured temp volume."""
    root = Path(os.environ.get("CK_TEMP_DIR", "").strip() or tempfile.gettempdir()) / "corridorkey_v2"
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in job_id) or "job"
    if frame_range:
        safe += f"_{int(frame_range[0])}_{int(frame_range[1])}"
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{safe}_", dir=root))


def build_inference_config(params, output_config, scratch_dir: Path) -> InferenceConfig:
    """Translate cloud params/output_config into a v2 InferenceConfig.

    ``params`` and ``output_config`` are duck-typed (no type hints) so this
    module never imports service.py. Attributes read: params.despill_strength,
    params.input_is_linear, output_config.enabled_outputs and the per-output
    ``<name>_format`` attributes.
    """
    for knob, default in _LEGACY_KNOB_DEFAULTS.items():
        value = getattr(params, knob, default)
        if value != default:
            logger.warning("ignoring v1 knob %s=%r (handled internally by CorridorKey v2)", knob, value)
    enabled = set(output_config.enabled_outputs)
    v2_names = {entry[1] for entry in _PUBLISH_MAP if entry[0] in enabled}
    if not v2_names:
        raise ValueError("no outputs enabled — nothing for CorridorKey v2 to render")
    if "checker" in v2_names:
        v2_names.update({"fg", "alpha"})
    return InferenceConfig(
        despill_strength=float(params.despill_strength),
        frame_dir_linear=bool(params.input_is_linear),
        auto_vram=getattr(params, "time_awareness", "auto") == "auto",
        hann_chunk={"short": 8, "medium": 24, "long": 48}.get(getattr(params, "time_awareness", "auto"), 80),
        hann_stride={"short": 4, "medium": 12, "long": 24}.get(getattr(params, "time_awareness", "auto"), 40),
        linear_brightness=float(getattr(params, "linear_brightness", 1.0)) if params.input_is_linear else 1.0,
        linear_contrast=float(getattr(params, "linear_contrast", 1.0)) if params.input_is_linear else 1.0,
        linear_contrast_pivot=float(getattr(params, "linear_contrast_pivot", 0.18)) if params.input_is_linear else 0.18,
        output_format="exr",
        exr_dtype=getattr(params, "exr_depth", "half"),
        frame_dir_fps=24.0,
        temp_dir=scratch_dir,
        outputs=v2_names,
    )


def _source_frames(input_path: str | os.PathLike, frame_range, destination: Path, frame_offset: int = 0) -> list[int]:
    """Stage a selected positional range and return original output frame numbers.

    ``frame_offset`` is the position of the first file when ``input_path``
    already holds only a subset of the clip (node downloads).
    """
    from backend.natural_sort import natsorted

    source = Path(input_path)
    destination.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        paths = [
            source / name
            for name in natsorted(
                path.name for path in source.iterdir() if path.suffix.lower() in {".exr", ".png", ".jpg", ".jpeg"}
            )
        ]
        selected = paths if frame_range is None else paths[frame_range[0] : frame_range[1] + 1]
        source_numbers = []
        mixed_extensions = len({path.suffix.lower() for path in selected}) > 1
        for index, path in enumerate(selected):
            match = re.search(r"(\d+)$", path.stem)
            first = frame_range[0] if frame_range else frame_offset
            source_numbers.append(int(match.group(1)) if match else first + index)
            if mixed_extensions:
                target = destination / f"{index:06d}.exr"
                image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
                if image is None:
                    raise RuntimeError(f"Could not stage input frame: {path}")
                values = image.astype(np.float32)
                if np.issubdtype(image.dtype, np.integer):
                    values /= float(np.iinfo(image.dtype).max)
                if not cv2.imwrite(str(target), values):
                    raise RuntimeError(f"Could not stage input frame: {path}")
            else:
                target = destination / f"{index:06d}{path.suffix.lower()}"
                try:
                    target.symlink_to(path.resolve())
                except OSError:
                    shutil.copy2(path, target)
        return source_numbers

    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        raise RuntimeError(f"Could not open input video: {source}")
    try:
        start, end = frame_range or (0, max(0, int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) - 1))
        cap.set(cv2.CAP_PROP_POS_FRAMES, start)
        source_numbers = []
        for index in range(start, end + 1):
            ok, frame = cap.read()
            if not ok:
                break
            if not cv2.imwrite(str(destination / f"{len(source_numbers):06d}.png"), frame):
                raise RuntimeError(f"Could not stage source frame {index}")
            source_numbers.append(index)
        return source_numbers
    finally:
        cap.release()


def _adjust_linear_values(linear: np.ndarray, params, *, inverse: bool = False) -> np.ndarray:
    gain = float(getattr(params, "linear_brightness", 1.0))
    contrast = float(getattr(params, "linear_contrast", 1.0))
    pivot = float(getattr(params, "linear_contrast_pivot", 0.18))
    if inverse:
        return (linear / gain - pivot) / contrast + pivot
    return gain * (pivot + contrast * (linear - pivot))


def _adjust_linear_frames(frame_dir: Path, params) -> None:
    """Apply scene-linear controls into EXR copies before upstream reads frames."""
    if (
        float(getattr(params, "linear_brightness", 1.0)) == 1.0
        and float(getattr(params, "linear_contrast", 1.0)) == 1.0
    ):
        return
    for path in list(frame_dir.iterdir()):
        image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if image is None:
            raise RuntimeError(f"Could not read linear input frame: {path}")
        linear = image.astype(np.float32)
        if np.issubdtype(image.dtype, np.integer):
            linear /= float(np.iinfo(image.dtype).max)
        if linear.ndim == 3 and linear.shape[2] >= 3:
            adjusted = linear.copy()
            adjusted[..., :3] = _adjust_linear_values(linear[..., :3], params)
        else:
            adjusted = _adjust_linear_values(linear, params)
        target = path.with_suffix(".adjusted.exr")
        if not cv2.imwrite(str(target), adjusted):
            raise RuntimeError(f"Could not write adjusted linear frame: {target}")
        path.unlink()
        target.rename(path.with_suffix(".exr"))


def _invert_linear_outputs(scratch_dir: Path, params) -> None:
    """Undo scene-linear input controls on color EXRs before publishing outputs."""
    if (
        float(getattr(params, "linear_brightness", 1.0)) == 1.0
        and float(getattr(params, "linear_contrast", 1.0)) == 1.0
    ):
        return
    color_dirs = []
    for directory in scratch_dir.iterdir():
        output_name = directory.name.lower()
        if (
            not directory.is_dir()
            or "alpha" in output_name
            or not any(marker in output_name for marker in ("_fg_exr", "_checker_comp", "_cutout_exr"))
        ):
            continue
        color_dirs.append(directory)
        if "checker_comp" in output_name:
            continue
        for path in directory.glob("*.exr"):
            compression = _exr_compression(path)
            image = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
            if image is None:
                continue
            output = image.astype(np.float32, copy=True)
            channels = output[..., :3] if output.ndim == 3 else output
            channels[...] = _adjust_linear_values(channels, params, inverse=True)
            if getattr(params, "exr_depth", "half") == "half":
                output = np.clip(output, -65504.0, 65504.0)
            if not cv2.imwrite(str(path), output, _exr_write_params(params, compression)):
                raise RuntimeError(f"Could not invert linear adjustment in output: {path}")

    fg_dir = next((directory for directory in color_dirs if directory.name.lower().endswith("_fg_exr")), None)
    alpha_dir = next((directory for directory in scratch_dir.iterdir() if "_alpha_exr" in directory.name.lower()), None)
    checker_dirs = [directory for directory in color_dirs if "checker_comp" in directory.name.lower()]
    if not checker_dirs:
        return
    if fg_dir is None or alpha_dir is None:
        raise RuntimeError("Linear comp inversion requires internal foreground and alpha outputs")
    fg_by_index = {_parse_frame_index(path.name): path for path in fg_dir.glob("*.exr")}
    alpha_by_index = {_parse_frame_index(path.name): path for path in alpha_dir.glob("*.exr")}
    for checker_dir in checker_dirs:
        for comp_path in checker_dir.glob("*.exr"):
            index = _parse_frame_index(comp_path.name)
            fg_path, alpha_path = fg_by_index.get(index), alpha_by_index.get(index)
            if fg_path is None or alpha_path is None:
                raise RuntimeError(f"Missing foreground or alpha frame for linear comp frame {index}")
            fg_bgr = cv2.imread(str(fg_path), cv2.IMREAD_UNCHANGED).astype(np.float32)
            alpha = cv2.imread(str(alpha_path), cv2.IMREAD_UNCHANGED).astype(np.float32)
            if alpha.ndim == 3:
                alpha = alpha[..., 0]
            fg_rgb = np.ascontiguousarray(fg_bgr[..., :3][..., ::-1].transpose(2, 0, 1))
            fg_despilled = corridorkey_despill_average_srgb(
                fg_rgb, strength=float(getattr(params, "despill_strength", 1.0))
            )
            checker = make_checker(alpha.shape[0], alpha.shape[1])
            bg_linear = srgb_to_linear(checker)
            alpha = np.clip(alpha, 0.0, 1.0)[None, ...]
            comp_rgb = fg_despilled * alpha + bg_linear * (1.0 - alpha)
            comp_bgr = np.ascontiguousarray(comp_rgb[::-1].transpose(1, 2, 0))
            if getattr(params, "exr_depth", "half") == "half":
                comp_bgr = np.clip(comp_bgr, -65504.0, 65504.0)
            compression = _exr_compression(comp_path)
            if not cv2.imwrite(str(comp_path), comp_bgr, _exr_write_params(params, compression)):
                raise RuntimeError(f"Could not rewrite linear comp output: {comp_path}")


def _exr_compression(path: Path) -> int:
    data = path.read_bytes()
    cursor = 8
    while cursor < len(data) and data[cursor] != 0:
        name_end = data.index(b"\0", cursor)
        type_end = data.index(b"\0", name_end + 1)
        size = int.from_bytes(data[type_end + 1 : type_end + 5], "little")
        value_start = type_end + 5
        if data[cursor:name_end] == b"compression":
            return int(data[value_start])
        cursor = value_start + size
    return cv2.IMWRITE_EXR_COMPRESSION_ZIP


def _exr_write_params(params, compression: int = cv2.IMWRITE_EXR_COMPRESSION_ZIP) -> list[int]:
    half = getattr(params, "exr_depth", "half") == "half"
    return [
        cv2.IMWRITE_EXR_TYPE,
        cv2.IMWRITE_EXR_TYPE_HALF if half else cv2.IMWRITE_EXR_TYPE_FLOAT,
        cv2.IMWRITE_EXR_COMPRESSION,
        compression,
    ]


def _model_input_shape(cfg: InferenceConfig, input_path: Path) -> tuple[int, int] | None:
    """(height, width) of the padded model input, or None if no frame can be read."""
    if input_path.is_dir():
        files = list(input_path.iterdir())
        if not files:
            return None
        image = cv2.imread(str(files[0]), cv2.IMREAD_UNCHANGED)
    else:
        cap = cv2.VideoCapture(str(input_path))
        ok, image = cap.read()
        cap.release()
        if ok:
            image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    if image is None:
        return None
    h, w = image.shape[:2]
    h = ((h + cfg.shape_quantum - 1) // cfg.shape_quantum) * cfg.shape_quantum
    w = ((w + cfg.shape_quantum - 1) // cfg.shape_quantum) * cfg.shape_quantum
    return h, w


def _vram_budget_gb() -> float:
    import torch

    return (torch.cuda.mem_get_info()[0] + torch.cuda.memory_reserved()) / 2**30


def _fit_low_vram(shape_hw, frames: int, budget_gb: float) -> bool | None:
    """The ``low_vram`` setting under which a window of ``frames`` fits, or None."""
    megapixels = shape_hw[0] * shape_hw[1] / 1e6
    for low_vram in (False, True):
        if estimate_peak_vram_gb(megapixels, frames, low_vram) * 1.1 + 0.3 <= budget_gb:
            return low_vram
    return None


def _configure_vram(
    cfg: InferenceConfig,
    input_path: Path,
    frame_count: int,
    mode: str,
    on_warning,
    device: str | None = None,
    profile: tuple[int, int] | None = None,
) -> None:
    """Choose a fixed temporal profile when it fits; otherwise delegate to auto VRAM.

    A pinned ``profile`` (chunk, stride) is never changed, because shards of
    one clip must use the same windows: only ``low_vram`` adapts, and the job
    fails if even that does not fit.
    """
    import torch

    is_cuda_device = torch.cuda.is_available() and (device is None or str(device).startswith("cuda"))
    if profile is not None:
        cfg.hann_chunk, cfg.hann_stride = profile
        cfg.auto_vram = False
        if not is_cuda_device:
            return
        shape = _model_input_shape(cfg, input_path)
        if shape is None:
            return
        budget = _vram_budget_gb()
        low_vram = _fit_low_vram(shape, min(cfg.hann_chunk, frame_count), budget)
        if low_vram is None:
            raise CorridorKeyError(
                f"Temporal profile chunk={cfg.hann_chunk}, stride={cfg.hann_stride} does not fit in "
                f"{budget:.1f} GB of GPU memory at {shape[1]}x{shape[0]}, even in low-VRAM mode"
            )
        cfg.low_vram = low_vram
        return
    if mode == "auto" and is_cuda_device:
        cfg.auto_vram = True
        return
    if not is_cuda_device:
        cfg.auto_vram = False
        if cfg.hann_chunk == 80:
            cfg.hann_chunk, cfg.hann_stride = 8, 4
        return

    shape = _model_input_shape(cfg, input_path)
    if shape is None:
        return
    budget = _vram_budget_gb()
    low_vram = _fit_low_vram(shape, min(cfg.hann_chunk, frame_count), budget)
    if low_vram is not None:
        cfg.low_vram = low_vram
        cfg.auto_vram = False
    else:
        chunk, stride, low_vram, _estimate = select_vram_profile(shape, frame_count, budget)
        cfg.hann_chunk, cfg.hann_stride, cfg.low_vram = chunk, stride, low_vram
        warning = f"Time awareness '{mode}' does not fit in {budget:.1f} GB; using auto"
        if on_warning is not None:
            on_warning(warning)
        logger.warning("%s", warning)
        cfg.auto_vram = True


def _alpha_hint_runtime(
    params, hint_dir: Path | None, scratch_dir: Path, frame_range=None, selected_count=None, full_sequence=False
):
    """Return runtime hint paths and quality settings from clip hint files."""
    hint_params = getattr(params, "alpha_hint", None) or {}
    if hasattr(hint_params, "__dict__"):
        hint_params = vars(hint_params)
    hint_files = sorted(hint_dir.glob("*.png")) if hint_dir is not None and hint_dir.is_dir() else []
    kind = "image" if len(hint_files) == 1 else "sequence"
    try:
        if hint_dir is None:
            raise FileNotFoundError("No alpha hint directory")
        with open(hint_dir / ".alpha_hint.json", encoding="utf-8") as stream:
            metadata = json.load(stream)
        if metadata.get("kind") in {"image", "sequence"}:
            kind = metadata["kind"]
    except (OSError, ValueError):
        pass
    enabled = bool(hint_params.get("enabled"))
    if full_sequence and enabled and kind == "sequence" and selected_count is not None:
        # Shards: the hint dir covers the whole clip, so it must slice exactly.
        start = frame_range[0] if frame_range else 0
        hint_files = hint_files[start : start + selected_count]
        if len(hint_files) != selected_count:
            raise ValueError(
                f"Alpha hint sequence does not cover the render range: "
                f"{len(hint_files)} of {selected_count} frames from frame {start}"
            )
    elif enabled and selected_count is not None and len(hint_files) > selected_count and frame_range is not None:
        hint_files = hint_files[frame_range[0] : frame_range[1] + 1]
    initial_hint = str(hint_files[0]) if enabled and kind == "image" and len(hint_files) == 1 else None
    hint_video = None
    if enabled and kind == "sequence" and hint_files:
        video_path = scratch_dir / "alpha_hint.mkv"
        frame_dir = scratch_dir / "alpha_hint_frames"
        frame_dir.mkdir(parents=True, exist_ok=True)
        first = cv2.imread(str(hint_files[0]), cv2.IMREAD_GRAYSCALE)
        if first is None:
            raise ValueError(f"Could not read alpha hint frame: {hint_files[0]}")
        h, w = first.shape[:2]
        for index, path in enumerate(hint_files):
            frame = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            if frame is None:
                raise ValueError(f"Could not read alpha hint frame: {path}")
            if frame.shape != (h, w):
                frame = cv2.resize(frame, (w, h), interpolation=cv2.INTER_LINEAR)
            if not cv2.imwrite(str(frame_dir / f"frame_{index:06d}.png"), frame):
                raise ValueError(f"Could not stage alpha hint frame: {path}")
        from .ffmpeg_tools import stitch_video

        stitch_video(
            str(frame_dir),
            str(video_path),
            fps=24.0,
            pattern="frame_%06d.png",
            codec="ffv1",
            crf=None,
            pixel_format="gray",
        )
        hint_video = str(video_path)
    if enabled and initial_hint is None and hint_video is None:
        raise ValueError("Alpha hint is enabled but no normalized hint image was found")
    return (
        initial_hint,
        hint_video,
        float(hint_params.get("strength", 0.95)),
        float(hint_params.get("internal_strength", 0.95)),
        bool(hint_params.get("carry", True)),
    )


def run_clip_inference(
    model,
    input_path,
    scratch_dir: Path,
    *,
    params,
    output_config,
    clip_name: str,
    on_progress: Callable[[int], None] | None = None,
    on_window: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    frame_range=None,
    on_warning: Callable[[str], None] | None = None,
    source_frame_offset: int = 0,
    device: str | None = None,
    keep_range: tuple[int, int] | None = None,
    temporal_profile: tuple[int, int] | None = None,
) -> list[int]:
    """Run CorridorKey v2 on one clip into ``scratch_dir``.

    ``on_progress`` receives the absolute frame index v2 has finished
    (monotonic across the whole clip). ``on_window`` receives ``(done, total)``
    as stage-1 temporal windows finish. ``should_cancel`` is checked *before*
    each progress callback so a cancelled job reports no progress; raising
    JobCancelledError from inside the callback propagates through v2's own
    try/finally, which releases writers and removes temp files.
    """

    def _progress(frames_done: int) -> None:
        if should_cancel is not None and should_cancel():
            raise JobCancelledError(clip_name, frames_done)
        if on_progress is not None:
            on_progress(frames_done)

    def _window(done: int, total_windows: int) -> None:
        if should_cancel is not None and should_cancel():
            raise JobCancelledError(clip_name, 0)
        if on_window is not None:
            on_window(done, total_windows)

    cfg = build_inference_config(params, output_config, scratch_dir)
    source = Path(input_path)
    if not source.exists():
        raise FileNotFoundError(f"Inference input does not exist: {source}")
    input_for_runtime = source
    mixed_frame_extensions = False
    if source.is_dir():
        from backend.natural_sort import natsorted

        extensions = {
            Path(name).suffix.lower()
            for name in natsorted(path.name for path in source.iterdir())
            if Path(name).suffix.lower() in {".exr", ".png", ".jpg", ".jpeg"}
        }
        mixed_frame_extensions = len(extensions) > 1
    adjust_linear = bool(getattr(params, "input_is_linear", False)) and (
        float(getattr(params, "linear_brightness", 1.0)) != 1.0 or float(getattr(params, "linear_contrast", 1.0)) != 1.0
    )
    if frame_range is not None or (source.is_dir() and (adjust_linear or mixed_frame_extensions)):
        frame_dir = scratch_dir / "selected_input_frames"
        frame_numbers = _source_frames(input_path, frame_range, frame_dir, source_frame_offset)
        if not frame_numbers:
            raise RuntimeError("The selected frame range contains no readable input frames")
        if adjust_linear:
            _adjust_linear_frames(frame_dir, params)
        input_for_runtime = frame_dir
    if source.is_file() and frame_range is not None:
        cap = cv2.VideoCapture(str(source))
        cfg.frame_dir_fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
        cap.release()
    logger.info("running CorridorKey v2 inference: %s -> %s", input_for_runtime, scratch_dir)
    if source.is_dir() and frame_range is None and input_for_runtime == source:
        from backend.natural_sort import natsorted

        filenames = [
            source / name
            for name in natsorted(
                path.name for path in source.iterdir() if path.suffix.lower() in {".exr", ".png", ".jpg", ".jpeg"}
            )
        ]
        frame_numbers = []
        for index, path in enumerate(filenames):
            match = re.search(r"(\d+)$", path.stem)
            frame_numbers.append(int(match.group(1)) if match else source_frame_offset + index)
    elif input_for_runtime == source:
        cap = cv2.VideoCapture(str(source))
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) if cap.isOpened() else 0
        cap.release()
        frame_numbers = list(range(count))
    _configure_vram(
        cfg,
        input_for_runtime,
        len(frame_numbers),
        getattr(params, "time_awareness", "auto"),
        on_warning,
        device,
        temporal_profile,
    )
    hint_path = getattr(params, "alpha_hint_path", None)
    hint_dir = Path(hint_path) if hint_path else None
    hint_range = getattr(params, "alpha_hint_frame_range", frame_range)
    initial_hint, hint_video, quality, carry_quality, carry = _alpha_hint_runtime(
        params, hint_dir, scratch_dir, hint_range, len(frame_numbers), full_sequence=keep_range is not None
    )
    render_start = frame_range[0] if frame_range else source_frame_offset
    if keep_range is not None and initial_hint is not None and render_start != 0:
        raise CorridorKeyError(
            f"Clip '{clip_name}': a first-frame alpha hint only applies to a render that starts at frame 0, "
            f"but this render range starts at frame {render_start}"
        )
    cfg.hint_quality = quality
    cfg.carry_hint_quality = carry_quality
    cfg.carry_hint = carry
    _v2_run_inference(
        model,
        str(input_for_runtime),
        str(scratch_dir),
        cfg,
        WriterConfig(),
        initial_hint_path=initial_hint,
        hint_video_path=hint_video,
        on_progress=_progress,
        on_window=_window,
    )
    if adjust_linear:
        _invert_linear_outputs(scratch_dir, params)
    return frame_numbers


def _parse_frame_index(filename: str) -> int | None:
    """Extract the frame index from a v2 EXR frame filename.

    v2 names frames ``{frame_name}_{idx:06d}.exr`` and frame_name may itself
    contain underscores (e.g. ``checker_comp_despill100``), so the index is the
    substring after the final underscore.
    """
    stem = os.path.splitext(os.path.basename(filename))[0]
    try:
        return int(stem.rsplit("_", 1)[-1])
    except ValueError:
        return None


def _find_output_dir(scratch_dir: Path, glob_pattern: str) -> Path | None:
    """Return the first directory under scratch_dir matching glob_pattern."""
    matches = [d for d in scratch_dir.glob(glob_pattern) if d.is_dir()]
    return matches[0] if matches else None


def _convert_exr_to_png(src: Path, dst: str, clip_name: str, frame_index: int, srgb: bool) -> None:
    """Read one v2 EXR frame and write it as an 8-bit PNG.

    v2 EXR color is scene-linear (unclamped); PNG is display-referred, so the
    RGB channels are sRGB-encoded first when ``srgb`` is set. Alpha is already
    in [0, 1] and passes through untouched. v2 writes BGR(A), matching
    cv2.imwrite's expectation, so no channel swap is needed.
    """
    img = cv2.imread(str(src), cv2.IMREAD_ANYDEPTH | cv2.IMREAD_UNCHANGED)
    if img is None:
        raise FrameReadError(clip_name, frame_index, str(src))
    img = img.astype(np.float32)
    if srgb:
        if img.ndim == 3:
            converted = img.copy()
            converted[..., :3] = linear_to_srgb(np.ascontiguousarray(img[..., :3]))
            img = converted
        else:
            img = linear_to_srgb(img)
    arr = (np.clip(img, 0.0, 1.0) * 255.0).astype(np.uint8)
    validate_write(cv2.imwrite(dst, arr), clip_name, frame_index, dst)


def _publish_sequence(
    src_dir: Path,
    dst_dir: str,
    fmt: str,
    clip_name: str,
    srgb: bool,
    frame_offset: int = 0,
    frame_numbers: list[int] | None = None,
    keep: set[int] | None = None,
) -> int:
    """Publish one v2 EXR sequence into the cloud Output/ layout.

    Frame files are renamed to ``{idx:05d}.{fmt}`` — index-based stems are
    consistent across all four passes so completed_stems() intersection and
    frame alignment hold for video and frame-dir inputs alike. EXR output is a
    lossless copy (preserves v2's half-float ZIP encoding); PNG output runs the
    sRGB conversion above. ``keep`` limits publication to those sequence
    indices; names are the same as a render of the whole clip would produce.
    """
    entries: list[tuple[int, Path]] = []
    for path in src_dir.glob("*.exr"):
        idx = _parse_frame_index(path.name)
        if idx is not None and (keep is None or idx in keep):
            entries.append((idx, path))
    entries.sort(key=lambda item: item[0])
    published = 0
    for idx, path in entries:
        source_index = (
            frame_numbers[idx] if frame_numbers is not None and idx < len(frame_numbers) else idx + frame_offset
        )
        dst = os.path.join(dst_dir, f"{source_index:05d}.{fmt}")
        if fmt == "exr":
            shutil.copyfile(path, dst)
        elif fmt == "png":
            _convert_exr_to_png(path, dst, clip_name, idx, srgb)
        else:
            raise ValueError(f"unsupported output format: {fmt!r}")
        published += 1
    return published


def publish_outputs(
    scratch_dir: Path,
    clip_root: str,
    output_config,
    clip_name: str,
    frame_offset: int = 0,
    frame_numbers: list[int] | None = None,
    keep: set[int] | None = None,
) -> dict[str, int]:
    """Move v2 EXR sequences from scratch into the cloud Output/ layout.

    Returns a mapping of cloud output dir key ('fg', 'matte', 'comp',
    'processed') to the number of frames published. A missing v2 output dir
    (clip produced no frames for that pass) is logged and counts as zero.
    """
    dirs = ensure_output_dirs(clip_root)
    enabled = set(output_config.enabled_outputs)
    published: dict[str, int] = {}
    for cloud_name, _v2_name, dir_key, scratch_glob, format_attr, srgb in _PUBLISH_MAP:
        if cloud_name not in enabled:
            continue
        fmt = getattr(output_config, format_attr, "exr")
        src_dir = _find_output_dir(scratch_dir, scratch_glob)
        if src_dir is None:
            logger.warning("no v2 output dir matching %r under %s", scratch_glob, scratch_dir)
            published[dir_key] = 0
            continue
        published[dir_key] = _publish_sequence(
            src_dir, dirs[dir_key], fmt, clip_name, srgb, frame_offset, frame_numbers, keep
        )
    return published


class V2InferenceEngine:
    """:class:`backend.engine.InferenceEngine` adapter over the functions above.

    Behaviour is exactly what ``CorridorKeyService`` did inline before the
    engine switch: whole-clip single-pass inference into a scratch directory,
    then publication into the cloud ``Output/`` layout.
    """

    version = "v2"

    def __init__(self) -> None:
        self._model = None
        self._device = "cpu"

    def check_clip(self, clip) -> None:
        if clip.input_asset is None:
            raise CorridorKeyError(f"Clip '{clip.name}' missing input asset")

    def load_model(self, device: str):
        """Lazily load the CorridorKey v2 runtime model (caller holds the GPU lock).

        Raises RuntimeError (via RuntimePaths.validate()) when weights have
        not been downloaded yet.
        """
        self._device = device
        if self._model is None:
            logger.info("Loading CorridorKey v2 runtime model on %s", device)
            t0 = time.monotonic()
            self._model = load_runtime_model(device=device)
            logger.info("CorridorKey v2 runtime loaded in %.1fs", time.monotonic() - t0)
        return self._model

    def is_loaded(self) -> bool:
        return self._model is not None

    def unload(self) -> None:
        safe_offload(self._model)
        self._model = None

    def run_clip(
        self,
        model,
        clip,
        params,
        output_config,
        *,
        gpu_lock,
        job=None,
        on_progress=None,
        on_phase_progress=None,
        on_warning=None,
        skip_stems=None,
        frame_range=None,
        keep_range=None,
        temporal_profile=None,
    ) -> ClipRun:
        keep_range = parse_keep_range(keep_range)
        temporal_profile = parse_temporal_profile(temporal_profile)
        total = clip.input_asset.frame_count
        if total <= 0:
            logger.warning("Clip '%s': input reports 0 frames", clip.name)
        if skip_stems:
            logger.warning(
                "Clip '%s': skip_stems ignored — CorridorKey v2 processes whole clips "
                "(resume is handled by the output manifest)",
                clip.name,
            )
        requested_range = frame_range
        if requested_range is None and (
            getattr(params, "frame_start", None) is not None or getattr(params, "frame_end", None) is not None
        ):
            requested_range = (
                getattr(params, "frame_start", None) or 0,
                getattr(params, "frame_end", None) if getattr(params, "frame_end", None) is not None else total - 1,
            )
        is_downloaded_subset = bool(job and job.params.get("_frame_range_subset"))
        start = requested_range[0] if requested_range else 0
        end = start + total - 1 if is_downloaded_subset else (requested_range[1] if requested_range else total - 1)
        selected_count = max(0, end - start + 1)
        if keep_range is not None and not start <= keep_range[0] <= keep_range[1] <= end:
            raise CorridorKeyError(
                f"keep_range [{keep_range[0]}, {keep_range[1]}] must lie inside the render range [{start}, {end}]"
            )
        keying_started = False
        # Each shard/job builds its own Hann windows, starting at the first
        # rendered frame. Context across a shard edge comes from the extra
        # frames the render range holds around keep_range.

        def _window(done: int, total_windows: int) -> None:
            if keying_started:
                return
            if on_phase_progress is not None:
                on_phase_progress(clip.name, "first_pass", done, total_windows)

        def _progress(last_frame_index: int) -> None:
            nonlocal keying_started
            keying_started = True
            # runtime.py reports the 0-based index of the last frame written.
            frames_done = min(max(0, last_frame_index + 1), selected_count)
            if on_phase_progress is not None:
                on_phase_progress(clip.name, "keying", frames_done, selected_count)
            if on_progress is not None:
                on_progress(clip.name, frames_done, selected_count)

        t_start = time.monotonic()
        if getattr(params, "alpha_hint", None):
            params.alpha_hint_path = os.path.join(clip.root_path, "AlphaHint")
            params.alpha_hint_frame_range = requested_range
        scratch = make_scratch_dir(getattr(job, "id", None) or f"{clip.name}_{time.time_ns()}", requested_range)
        try:
            with gpu_lock:
                if on_phase_progress is not None:
                    on_phase_progress(clip.name, "first_pass", 0, 0)
                if on_progress is not None and selected_count > 0:
                    on_progress(clip.name, 0, selected_count)
                frame_numbers = run_clip_inference(
                    model,
                    clip.input_asset.path,
                    scratch,
                    params=params,
                    output_config=output_config,
                    clip_name=clip.name,
                    on_progress=_progress,
                    on_window=_window,
                    should_cancel=lambda: bool(job and job.is_cancelled),
                    frame_range=None if is_downloaded_subset else requested_range,
                    on_warning=on_warning,
                    source_frame_offset=start if is_downloaded_subset else 0,
                    device=self._device,
                    keep_range=keep_range,
                    temporal_profile=temporal_profile,
                )
            keep = None
            if keep_range is not None:
                keep = {i for i in range(len(frame_numbers)) if keep_range[0] <= start + i <= keep_range[1]}
                if len(keep) != keep_range[1] - keep_range[0] + 1:
                    raise CorridorKeyError(
                        f"Clip '{clip.name}': only {len(frame_numbers)} frames could be read from frame {start}, "
                        f"which does not cover keep_range [{keep_range[0]}, {keep_range[1]}]"
                    )
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        return ClipRun(
            results=[
                FrameResult(frame_index=number, input_stem=f"{number:05d}", success=True)
                for position, number in enumerate(frame_numbers)
                if keep is None or position in keep
            ],
            # A shard alone never completes the clip.
            complete=keep is None,
            handle=(scratch, t_start, frame_numbers, keep),
        )

    def publish_outputs(self, run: ClipRun, clip, output_config) -> dict[str, int]:
        scratch, t_start, frame_numbers, keep = run.handle
        try:
            published = publish_outputs(
                scratch, clip.root_path, output_config, clip.name, frame_numbers=frame_numbers, keep=keep
            )
            if keep is not None:
                short = {key: count for key, count in published.items() if count != len(keep)}
                if short:
                    raise CorridorKeyError(
                        f"Clip '{clip.name}': expected {len(keep)} kept frames per output, published {short}"
                    )
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        logger.info(
            "Clip '%s': CorridorKey v2 inference complete — %d frame(s) published across %d output(s) in %.1fs",
            clip.name,
            len(run.results),
            len(published),
            time.monotonic() - t_start,
        )
        return published
