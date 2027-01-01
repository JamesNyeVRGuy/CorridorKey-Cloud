"""System info endpoints — device, VRAM, model unloading, weight downloads, weight serving."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from .. import distributed, gpu_sandbox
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

# With Redis, each status is a key every replica can read.
_DOWNLOAD_TIMEOUT = 3600
_DOWNLOAD_STATUS_TTL = 86400


def _download_key(name: str) -> str:
    return f"ck:download:{name}"


def _set_download_status(name: str, status: str, error: str | None = None) -> None:
    value = {"status": status, "error": error}
    client = distributed.shared_client()
    if client is None:
        with _download_lock:
            _download_status[name] = value
        return
    try:
        client.set(_download_key(name), json.dumps(value), ex=_DOWNLOAD_STATUS_TTL)
    except Exception:
        logger.warning("Could not store download status for %s", name, exc_info=True)


def _get_download_status(name: str) -> dict | None:
    client = distributed.shared_client()
    if client is None:
        with _download_lock:
            return _download_status.get(name)
    raw = client.get(_download_key(name))
    if raw is None:
        return None
    value = json.loads(raw)
    # The downloader holds the lock for as long as it lives.
    if value["status"] == "downloading" and not distributed.SharedLock(f"download:{name}").locked():
        return {"status": "failed", "error": "Download was interrupted"}
    return value


# v2 weights/VFMs live where corridorkey.runtime.RuntimePaths expects them.
_V2_WEIGHT_FILES: dict[str, tuple[str, list[str], str]] = {
    # name: (relative dir, required files, size hint)
    "corridorkey2": ("weights", ["corridorkey_v2.safetensors", "foundation_stats.safetensors"], "~2.5 GB"),
    "cradio": (os.path.join("vfms", "cradio", "C-RADIOv4-SO400M"), ["model.safetensors"], "~1.7 GB"),
    "moge": (os.path.join("vfms", "moge"), ["model.pt"], "~400 MB"),
    "rvm": (os.path.join("vfms", "rvm"), ["pretrain_rvm_small16_256_204031069.npz"], "~270 MB"),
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


def _weights_info(engine: str | None = None) -> dict:
    """Check installed v2 weights; legacy engine query values are ignored."""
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
    # Fallback to PyTorch (only sees its own allocations). GPU jobs run in worker
    # processes, so their last report comes first.
    info = gpu_sandbox.current_vram_info() if gpu_sandbox.enabled() else None
    info = info or get_service().get_vram_info()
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
    from ..worker import get_vram_limit, set_vram_limit

    set_vram_limit(vram_limit_gb)
    return {"status": "ok", "vram_limit_gb": get_vram_limit()}


@router.get("/local-gpu")
def get_local_gpu_setting(request: Request):
    from ..auth import AUTH_ENABLED, get_current_user
    from ..worker import get_local_gpu_enabled, local_gpu_capable

    user = get_current_user(request)
    is_admin = (not AUTH_ENABLED) or (user is not None and user.is_admin)
    capable, reason = local_gpu_capable()
    payload: dict[str, object] = {
        "enabled": get_local_gpu_enabled(),
        "capable": capable,
    }
    if is_admin:
        payload["reason"] = reason
    return payload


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
    from ..worker import get_local_claim_delay, set_local_claim_delay

    set_local_claim_delay(seconds)
    return {"status": "ok", "seconds": get_local_claim_delay()}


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
    gpu_sandbox.unload()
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
def get_weights(engine: str | None = None):
    """Check installed v2 weights; accepts and ignores the old engine query."""
    info = _weights_info(engine)
    # Merge in download status
    for key in info:
        status = _get_download_status(key)
        if status:
            info[key]["download"] = status
    return info


# --- Weight sync for nodes (no auth — nodes use CK_AUTH_TOKEN, not JWT) ---
# Separate router without require_member so nodes can access weights.
weights_router = APIRouter(prefix="/api/system", tags=["system"])

_WEIGHT_DIRS: dict[str, str] = {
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
    """Run a weight download in a background thread, once across all replicas."""
    lock = distributed.SharedLock(f"download:{name}")
    if not lock.acquire(blocking=False):
        return
    try:
        _set_download_status(name, "downloading")

        logger.info(f"Starting weight download: {name} → {target_dir}")
        os.makedirs(target_dir, exist_ok=True)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=_BASE_DIR,
            timeout=_DOWNLOAD_TIMEOUT,
        )

        if result.returncode != 0:
            error = result.stderr.strip()[-500:] if result.stderr else "Unknown error"
            if lock.lost:
                logger.warning("Download lock lost for %s; skipping failed status write", name)
                return
            logger.error(f"Weight download failed for {name}: {error}")
            _set_download_status(name, "failed", error)
        else:
            if lock.lost:
                logger.warning("Download lock lost for %s; skipping complete status write", name)
                return
            logger.info(f"Weight download complete: {name}")
            from ..worker import invalidate_local_gpu_capability

            invalidate_local_gpu_capability()
            _set_download_status(name, "complete")

    except subprocess.TimeoutExpired:
        if lock.lost:
            logger.warning("Download lock lost for %s; skipping timeout status write", name)
            return
        _set_download_status(name, "failed", "Download timed out (1 hour)")
    except Exception as e:
        if lock.lost:
            logger.warning("Download lock lost for %s; skipping failed status write", name)
            return
        _set_download_status(name, "failed", str(e))
    finally:
        lock.release()


@router.post("/weights/download/{name}", dependencies=[Depends(require_admin)])
def download_weights(name: str, engine: str | None = None):
    """Start downloading v2 weights. The legacy engine query is ignored."""
    valid = list(_V2_WEIGHT_FILES)
    if name not in valid:
        raise HTTPException(status_code=400, detail=f"Unknown weight set: {name}. Valid: {', '.join(valid)}")
    current = _get_download_status(name)
    if current and current.get("status") == "downloading":
        return {"status": "already_downloading"}

    python_bin = os.path.join(_BASE_DIR, ".venv", "bin", "python")
    if not os.path.isfile(python_bin):
        python_bin = sys.executable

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
