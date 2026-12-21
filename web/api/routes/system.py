"""System info endpoints — device, VRAM, model unloading, weight downloads, weight serving."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from backend.engine import engine_version

from ..deps import get_service
from ..schemas import DeviceResponse, VRAMResponse
from ..tier_guard import require_admin, require_member

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/system", tags=["system"], dependencies=[Depends(require_member)])

# Base dir for weight paths
_BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# Weight download state
_download_status: dict[str, dict] = {}
_download_lock = threading.Lock()


# v2 weights/VFMs live where corridorkey.runtime.RuntimePaths expects them.
_V2_WEIGHT_FILES: dict[str, tuple[str, list[str], str]] = {
    # name: (relative dir, required files, size hint)
    "corridorkey2": ("weights", ["corridorkey_v2.safetensors", "foundation_stats.safetensors"], "~2 GB"),
    "cradio": (os.path.join("vfms", "cradio", "C-RADIOv4-SO400M"), ["model.safetensors"], "~3 GB"),
    "moge": (os.path.join("vfms", "moge"), ["model.pt"], "~400 MB"),
    "rvm": (os.path.join("vfms", "rvm"), ["pretrain_rvm_small16_256_204031069.npz"], "~50 MB"),
}


def _v2_weight_dirs() -> dict[str, str]:
    """Resolve v2 weight directories using the backend and node sync overrides."""
    weights_root = os.environ.get("CK_WEIGHTS_DIR", "").strip() or _BASE_DIR
    vms_root = os.environ.get("CK_VMS_DIR", "").strip()
    result = {}
    for name, (rel, _required, _hint) in _V2_WEIGHT_FILES.items():
        posix_parts = PurePosixPath(rel.replace("\\", "/")).parts
        if vms_root and posix_parts and posix_parts[0] == "vfms":
            path = os.path.join(vms_root, *posix_parts[1:])
        else:
            path = os.path.join(weights_root, rel)
        result[name] = str(Path(path).resolve())
    return result


def _selected_engine(engine: str | None) -> str:
    return engine or engine_version()


def _weights_info(engine: str | None = None) -> dict:
    """Check which weights are installed for ``engine`` (default: the selected engine)."""
    engine = _selected_engine(engine)
    if engine == "v2":
        info = {}
        paths = _v2_weight_dirs()
        for name, (_rel, required, hint) in _V2_WEIGHT_FILES.items():
            d = paths[name]
            ok = all(os.path.isfile(os.path.join(d, f)) for f in required)
            info[name] = {
                "installed": ok,
                "path": d,
                "detail": ", ".join(required) if ok else None,
                "size_hint": hint,
                "engine": "v2",
            }
        return info
    ck_dir = os.path.join(_BASE_DIR, "CorridorKeyModule", "checkpoints")
    ck_files = [f for f in os.listdir(ck_dir) if f.endswith(".pth")] if os.path.isdir(ck_dir) else []

    gvm_dir = os.path.join(_BASE_DIR, "gvm_core", "weights")
    # GVM weights have vae/, unet/, scheduler/ subdirs — check for unet/config.json
    gvm_config = os.path.isfile(os.path.join(gvm_dir, "unet", "config.json")) if os.path.isdir(gvm_dir) else False

    vm_dir = os.path.join(_BASE_DIR, "VideoMaMaInferenceModule", "checkpoints", "VideoMaMa")
    vm_exists = os.path.isdir(vm_dir) and len(os.listdir(vm_dir)) > 0

    return {
        "corridorkey": {
            "installed": len(ck_files) > 0,
            "path": ck_dir,
            "detail": ck_files[0] if ck_files else None,
            "size_hint": "~300 MB",
            "engine": "v1",
        },
        "gvm": {
            "installed": gvm_config,
            "path": gvm_dir,
            "detail": "vae + unet + scheduler" if gvm_config else None,
            "size_hint": "~10 GB",
            "engine": "v1",
        },
        "videomama": {
            "installed": vm_exists,
            "path": vm_dir,
            "detail": f"{len(os.listdir(vm_dir))} files" if vm_exists else None,
            "size_hint": "~5 GB",
            "engine": "v1",
        },
    }


@router.get("/gpus")
def get_gpus():
    """List all available GPUs on this machine."""
    from device_utils import enumerate_gpus

    gpus = enumerate_gpus()
    return [
        {
            "index": g.index,
            "name": g.name,
            "vram_total_gb": round(g.vram_total_gb, 1),
            "vram_free_gb": round(g.vram_free_gb, 1),
        }
        for g in gpus
    ]


@router.get("/cpu")
def get_cpu():
    """Get CPU usage and memory stats for this machine."""
    from device_utils import get_cpu_stats

    return get_cpu_stats().to_dict()


@router.get("/device", response_model=DeviceResponse, summary="Get compute device")
def get_device():
    """Return the active compute device (cuda, mps, or cpu)."""
    service = get_service()
    return DeviceResponse(device=service._device)


def _nvidia_smi_vram() -> dict | None:
    """Query nvidia-smi for system-wide VRAM usage (all processes, not just PyTorch)."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,memory.used,memory.free,name", "--format=csv,nounits,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        line = result.stdout.strip().split("\n")[0]
        total_mb, used_mb, free_mb, name = [x.strip() for x in line.split(",")]
        total = float(total_mb) / 1024
        used = float(used_mb) / 1024
        free = float(free_mb) / 1024
        return {
            "total": total,
            "reserved": used,
            "allocated": used,
            "free": free,
            "name": name,
        }
    except Exception:
        return None


@router.get("/vram", response_model=VRAMResponse, summary="Get GPU VRAM usage")
def get_vram():
    """Return GPU memory usage. Prefers nvidia-smi for system-wide stats, falls back to PyTorch."""
    # Prefer nvidia-smi for system-wide VRAM (includes other processes like Unreal)
    smi = _nvidia_smi_vram()
    if smi:
        return VRAMResponse(
            total=smi["total"],
            reserved=smi["reserved"],
            allocated=smi["allocated"],
            free=smi["free"],
            name=smi["name"],
            available=True,
        )
    # Fallback to PyTorch (only sees its own allocations)
    service = get_service()
    info = service.get_vram_info()
    if not info:
        return VRAMResponse(available=False)
    return VRAMResponse(
        total=info.get("total", 0),
        reserved=info.get("reserved", 0),
        allocated=info.get("allocated", 0),
        free=info.get("free", 0),
        name=info.get("name", ""),
        available=True,
    )


@router.get("/vram-limit")
def get_vram_limit_setting():
    from ..worker import get_vram_limit

    return {"vram_limit_gb": get_vram_limit()}


@router.post("/vram-limit", dependencies=[Depends(require_admin)])
def set_vram_limit_setting(vram_limit_gb: float):
    from ..worker import set_vram_limit

    set_vram_limit(vram_limit_gb)
    return {"status": "ok", "vram_limit_gb": vram_limit_gb}


@router.get("/local-gpu")
def get_local_gpu_setting():
    from ..worker import get_local_gpu_enabled

    return {"enabled": get_local_gpu_enabled()}


@router.post("/local-gpu", dependencies=[Depends(require_admin)])
def set_local_gpu_setting(enabled: bool):
    from ..worker import set_local_gpu_enabled

    set_local_gpu_enabled(enabled)
    return {"status": "ok", "enabled": enabled}


@router.get("/claim-delay")
def get_claim_delay_setting():
    from ..worker import get_local_claim_delay

    return {"seconds": get_local_claim_delay()}


@router.post("/claim-delay", dependencies=[Depends(require_admin)])
def set_claim_delay_setting(seconds: float):
    from ..worker import set_local_claim_delay

    set_local_claim_delay(seconds)
    return {"status": "ok", "seconds": seconds}


@router.get("/schedule-tz", summary="Get the timezone used for node schedules")
def get_schedule_tz():
    """Return the IANA timezone name that HH:MM schedule values are interpreted in.

    The frontend shows this next to the schedule inputs so users know what
    timezone they're specifying (CRKY-198).
    """
    from datetime import datetime

    from ..nodes import SCHEDULE_TIMEZONE, get_schedule_timezone_name

    now = datetime.now(SCHEDULE_TIMEZONE)
    return {
        "timezone": get_schedule_timezone_name(),
        "abbreviation": now.tzname() or "",
        "server_time": now.strftime("%H:%M"),
    }


@router.post("/unload", dependencies=[Depends(require_admin)])
def unload_engines():
    service = get_service()
    service.unload_engines()
    return {"status": "unloaded"}


@router.get("/storage-backend", summary="Get storage backend info")
def get_storage_backend():
    """Return the configured file storage backend type and capabilities."""
    from ..file_storage import get_file_storage

    storage = get_file_storage()
    return {
        "backend": storage.backend_type,
        "supports_presigned_urls": storage.backend_type == "s3",
    }


@router.get("/weights")
def get_weights(engine: Literal["v1", "v2"] | None = None):
    """Check installed weights status for the selected engine (``engine`` query overrides CK_ENGINE_VERSION)."""
    info = _weights_info(engine)
    # Merge in download status
    with _download_lock:
        for key, status in _download_status.items():
            if key in info:
                info[key]["download"] = status
    return info


# --- Weight sync for nodes (no auth — nodes use CK_AUTH_TOKEN, not JWT) ---
# Separate router without require_member so nodes can access weights.
weights_router = APIRouter(prefix="/api/system", tags=["system"])

_WEIGHT_DIRS: dict[str, str] = {
    "corridorkey": os.path.join(_BASE_DIR, "CorridorKeyModule", "checkpoints"),
    "gvm": os.path.join(_BASE_DIR, "gvm_core", "weights"),
    "videomama": os.path.join(_BASE_DIR, "VideoMaMaInferenceModule", "checkpoints", "VideoMaMa"),
    **_v2_weight_dirs(),
}


def _walk_files(root: str, only: list[str] | None = None) -> list[dict]:
    """Recursively list files under root with relative paths and sizes."""
    result = []
    if not os.path.isdir(root):
        return result
    if only is not None:
        for rel in only:
            path = os.path.join(root, rel)
            if os.path.isfile(path):
                result.append({"path": rel, "size": os.path.getsize(path)})
        return result
    for dirpath, _dirs, filenames in os.walk(root):
        _dirs[:] = [name for name in _dirs if name != ".cache"]
        for fname in filenames:
            if fname.endswith(".part"):
                continue
            fpath = os.path.join(dirpath, fname)
            rel = os.path.relpath(fpath, root)
            result.append({"path": rel, "size": os.path.getsize(fpath)})
    return result


@weights_router.get("/weights/{name}/manifest")
def get_weight_manifest(name: str):
    """List all files in a weight set with relative paths and sizes.

    Used by remote nodes to determine what to download.
    """
    root = _v2_weight_dirs().get(name) if name in _V2_WEIGHT_FILES else _WEIGHT_DIRS.get(name)
    if root is None:
        raise HTTPException(status_code=400, detail=f"Unknown weight set: {name}")
    allowed = _V2_WEIGHT_FILES[name][1] if name in _V2_WEIGHT_FILES else None
    files = _walk_files(root, allowed)
    total_bytes = sum(f["size"] for f in files)
    return {"name": name, "files": files, "total_bytes": total_bytes}


@weights_router.get("/weights/{name}/file/{file_path:path}")
def download_weight_file(name: str, file_path: str):
    """Download a single weight file. Used by remote nodes for weight sync."""
    root = _v2_weight_dirs().get(name) if name in _V2_WEIGHT_FILES else _WEIGHT_DIRS.get(name)
    if root is None:
        raise HTTPException(status_code=400, detail=f"Unknown weight set: {name}")

    # Prevent path traversal — use realpath to resolve symlinks
    resolved = os.path.realpath(os.path.join(root, file_path))
    if not resolved.startswith(os.path.realpath(root) + os.sep):
        raise HTTPException(status_code=400, detail="Invalid path")

    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail=f"File not found: {file_path}")

    return FileResponse(resolved)


def _run_download(name: str, cmd: list[str], target_dir: str) -> None:
    """Run a weight download in a background thread."""
    try:
        with _download_lock:
            _download_status[name] = {"status": "downloading", "error": None}

        logger.info(f"Starting weight download: {name} → {target_dir}")
        os.makedirs(target_dir, exist_ok=True)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=_BASE_DIR,
            timeout=3600,  # 1 hour max
        )

        if result.returncode != 0:
            error = result.stderr.strip()[-500:] if result.stderr else "Unknown error"
            logger.error(f"Weight download failed for {name}: {error}")
            with _download_lock:
                _download_status[name] = {"status": "failed", "error": error}
        else:
            logger.info(f"Weight download complete: {name}")
            with _download_lock:
                _download_status[name] = {"status": "complete", "error": None}

    except subprocess.TimeoutExpired:
        with _download_lock:
            _download_status[name] = {"status": "failed", "error": "Download timed out (1 hour)"}
    except Exception as e:
        with _download_lock:
            _download_status[name] = {"status": "failed", "error": str(e)}


def _hf_bin() -> str:
    """Find the huggingface-hub CLI binary."""
    import shutil as _shutil

    # Check the venv first (covers Docker where PATH may not include .venv/bin)
    venv_hf = os.path.join(_BASE_DIR, ".venv", "bin", "huggingface-cli")
    if os.path.isfile(venv_hf):
        return venv_hf
    # Also check for 'hf' alias
    venv_hf2 = os.path.join(_BASE_DIR, ".venv", "bin", "hf")
    if os.path.isfile(venv_hf2):
        return venv_hf2
    # Try PATH
    found = _shutil.which("huggingface-cli") or _shutil.which("hf")
    if found:
        return found
    # Last resort: run via python -m
    return "huggingface-cli"


@router.post("/weights/download/{name}", dependencies=[Depends(require_admin)])
def download_weights(name: str, engine: Literal["v1", "v2"] | None = None):
    """Start downloading weights for a model of the selected engine. Runs in the background."""
    engine = _selected_engine(engine)
    valid = list(_V2_WEIGHT_FILES) if engine == "v2" else ["corridorkey", "gvm", "videomama"]
    if name not in valid:
        raise HTTPException(
            status_code=400, detail=f"Unknown weight set: {name}. Valid for {engine}: {', '.join(valid)}"
        )
    with _download_lock:
        if name in _download_status and _download_status[name].get("status") == "downloading":
            return {"status": "already_downloading"}

    hf = _hf_bin()

    # Build the download command — use python -m as fallback if hf CLI not found
    python_bin = os.path.join(_BASE_DIR, ".venv", "bin", "python")
    if not os.path.isfile(python_bin):
        python_bin = sys.executable

    def _dl_cmd(repo: str, local_dir: str, extra_args: list[str] | None = None) -> list[str]:
        """Build huggingface download command with python -m fallback."""
        try:
            # Test if hf CLI works
            subprocess.run([hf, "--version"], capture_output=True, timeout=5)
            cmd = [hf, "download", repo, "--local-dir", local_dir]
        except (FileNotFoundError, subprocess.TimeoutExpired):
            cmd = [python_bin, "-m", "huggingface_hub", "download", repo, "--local-dir", local_dir]
        if extra_args:
            cmd.extend(extra_args)
        return cmd

    if engine == "v2":
        target = _v2_weight_dirs()[name]
        # Reuse the pinned downloaders from scripts/download_weights.py
        fn = {"corridorkey2": "download_corridorkey", "cradio": "download_cradio", "moge": "download_moge"}.get(
            name, "download_rvm"
        )
        arg = "root, d.CORRIDORKEY_REPO, None" if name == "corridorkey2" else "root"
        resolved_root = os.environ.get("CK_WEIGHTS_DIR", "").strip() or _BASE_DIR
        resolved_vms = os.environ.get("CK_VMS_DIR", "").strip()
        code = (
            "import sys; from pathlib import Path; sys.path.insert(0, 'scripts'); "
            f"import download_weights as d; root = Path({resolved_root!r}).resolve(); "
            f"vfms = Path({resolved_vms!r}).resolve() if {bool(resolved_vms)!r} else None; "
            f"d.{fn}({arg}{', vfms_root=vfms' if name != 'corridorkey2' else ''})"
        )
        cmd = [python_bin, "-c", code]
        thread = threading.Thread(target=_run_download, args=(name, cmd, target), daemon=True)
        thread.start()
        return {"status": "started", "size_hint": _V2_WEIGHT_FILES[name][2], "engine": "v2"}

    if name == "corridorkey":
        target = os.path.join(_BASE_DIR, "CorridorKeyModule", "checkpoints")
        cmd = _dl_cmd("nikopueringer/CorridorKey_v1.0", target, ["CorridorKey_v1.0.pth"])
        thread = threading.Thread(target=_run_download, args=(name, cmd, target), daemon=True)
        thread.start()
        return {"status": "started", "size_hint": "~300 MB", "engine": "v1"}

    elif name == "gvm":
        target = os.path.join(_BASE_DIR, "gvm_core", "weights")
        cmd = _dl_cmd("geyongtao/gvm", target)
        thread = threading.Thread(target=_run_download, args=(name, cmd, target), daemon=True)
        thread.start()
        return {"status": "started", "size_hint": "~10 GB", "engine": "v1"}

    elif name == "videomama":
        target = os.path.join(_BASE_DIR, "VideoMaMaInferenceModule", "checkpoints", "VideoMaMa")
        cmd = _dl_cmd("SammyLim/VideoMaMa", target)
        thread = threading.Thread(target=_run_download, args=(name, cmd, target), daemon=True)
        thread.start()
        return {"status": "started", "size_hint": "~5 GB", "engine": "v1"}

    else:
        raise HTTPException(status_code=400, detail=f"Unknown weight set: {name}. Valid: corridorkey, gvm, videomama")
