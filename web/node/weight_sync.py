"""Weight sync — downloads model weights on node startup.

Priority order:
1. HuggingFace (canonical source, CDN-backed, fast)
2. Main server (LAN fallback for air-gapped environments)

Checks which weights are installed locally and pulls missing ones.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import logging
import os
import re
import threading
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)


def _weights_root() -> str:
    """Base directory for model weights.

    Frozen builds (PyInstaller): next to the executable (persistent, user-visible)
    CK_WEIGHTS_DIR env var: explicit override for custom location
    Source/Docker: relative to working directory (same layout as repo)
    """
    import sys

    # Explicit override takes priority
    custom = os.environ.get("CK_WEIGHTS_DIR", "").strip()
    if custom:
        return custom

    # Frozen build: store next to the .exe so weights survive restarts
    # and the user can see/manage them (they're 10+ GB)
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)

    return "."


# Relative to weights root
_WEIGHT_SUBDIRS: dict[str, str] = {
    "corridorkey": os.path.join("CorridorKeyModule", "checkpoints"),
    "gvm": os.path.join("gvm_core", "weights"),
    "videomama": os.path.join("VideoMaMaInferenceModule", "checkpoints", "VideoMaMa"),
}

# v2 layout mirrors corridorkey.runtime.RuntimePaths.from_package(): weights/ and vfms/ under the repo root.
_WEIGHT_SUBDIRS_V2: dict[str, str] = {
    "corridorkey2": "weights",
    "cradio": os.path.join("vfms", "cradio", "C-RADIOv4-SO400M"),
    "moge": os.path.join("vfms", "moge"),
    "rvm": os.path.join("vfms", "rvm"),
}

WEIGHT_SETS_V1: dict[str, str] = {k: os.path.join(_weights_root(), v) for k, v in _WEIGHT_SUBDIRS.items()}


def _v2_weight_path(key: str, rel: str) -> str:
    """v2 location for a weight set; vfms sets honour CK_VMS_DIR (same rule as backend.v2_engine)."""
    vms = os.environ.get("CK_VMS_DIR", "").strip()
    if vms and rel.startswith("vfms" + os.sep):
        return os.path.join(vms, rel[len("vfms") + 1 :])
    return os.path.join(_weights_root(), rel)


WEIGHT_SETS_V2: dict[str, str] = {k: _v2_weight_path(k, v) for k, v in _WEIGHT_SUBDIRS_V2.items()}
# Backwards-compatible alias: the original (v1) mapping.
WEIGHT_SETS: dict[str, str] = WEIGHT_SETS_V1

_RVM_FILE = "pretrain_rvm_small16_256_204031069.npz"
_RVM_MD5_B64 = "ZJb6kj8+tasiJbVeplXu7Q=="

# HuggingFace repos for direct download fallback
HF_REPOS: dict[str, dict] = {
    "corridorkey": {
        "repo": "nikopueringer/CorridorKey_v1.0",
        "files": ["CorridorKey_v1.0.pth"],
    },
    "gvm": {
        "repo": "geyongtao/gvm",
    },
    "videomama": {
        "repo": "SammyLim/VideoMaMa",
    },
    # --- v2 (pinned like scripts/download_weights.py) ---
    "corridorkey2": {
        "repo": "nikopueringer/CorridorKey2.0",
        "revision": "cf44a8db3f024bb49fd59daa408848ccf05f7477",
        "files": ["corridorkey_v2.safetensors", "foundation_stats.safetensors"],
    },
    "cradio": {
        "repo": "nvidia/C-RADIOv4-SO400M",
        "revision": "c0457f5dc26ca145f954cd4fc5bb6114e5705ad8",
        "exclude_suffixes": [".pth.tar"],
    },
    "moge": {
        "repo": "Ruicheng/moge-2-vitb-normal",
        "revision": "ca5f0e07ff01d3e5a364c1d954ed12ee1814b368",
        "files": ["model.pt"],
    },
    # RVM is published on Google storage, not HF; fetched as a direct URL.
    "rvm": {
        "urls": {_RVM_FILE: f"https://storage.googleapis.com/representations4d/checkpoints/{_RVM_FILE}"},
    },
}

# Required files per weight set — _check_weights_exist verifies ALL of these exist.
# Prevents "already present" false positives from partial downloads.
_REQUIRED_FILES: dict[str, list[str]] = {
    "corridorkey": ["CorridorKey_v1.0.pth"],
    "gvm": [
        "vae/config.json",
        "vae/diffusion_pytorch_model.safetensors",
        "unet/config.json",
        "unet/diffusion_pytorch_model.safetensors",
        "scheduler/scheduler_config.json",
    ],
    "videomama": ["unet/config.json", "unet/diffusion_pytorch_model.safetensors"],
    "corridorkey2": ["corridorkey_v2.safetensors", "foundation_stats.safetensors"],
    "cradio": ["config.json", "model.safetensors"],
    "moge": ["model.pt"],
    "rvm": [_RVM_FILE],
}

# Pinned SHA-256 digests for model payloads. Checked on both HF and server
# downloads, so the LAN fallback cannot replace executable/model payloads.
_PINNED_SHA256 = {
    ("corridorkey2", "corridorkey_v2.safetensors"): "c43596de98cc8866d577c8a9f9ea239acdf3f7a130ff24e25db4375a50590436",
    ("corridorkey2", "foundation_stats.safetensors"): (
        "924783ceddd293fd470126332ce328166faea6c4c8d2f36402d5b95187166af3"
    ),
    ("cradio", "model.safetensors"): "23e0c117de49d4ce909150fe6658d470829e6639647c7a5b035ce82e0d5b763c",
    ("moge", "model.pt"): "16b8110e86d5dc5a849db120ca96ef3a223fd30b0c9146d1d81db504073da5f6",
    ("rvm", _RVM_FILE): "11cfeeec91d188c4f6a4c70b496dedfeb28a90284daa2641ac39bf32da91b366",
}
_verified_hashes: dict[tuple[str, int, int, str], bool] = {}
_download_lock_guard = threading.Lock()
_download_locks: dict[str, threading.Lock] = {}


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def available_engines(has_gpu: bool = True) -> list[str]:
    """Return engines whose runtime packages and locally verified weights exist."""
    if not has_gpu:
        return []
    available = []
    packages = {
        "v1": ("diffusers", "accelerate", "peft", "av"),
        "v2": ("corridorkey", "safetensors"),
    }
    for engine, required_packages in packages.items():
        if any(importlib.util.find_spec(package) is None for package in required_packages):
            continue
        if engine == "v2":
            frozen_moge = os.path.join(_repo_root(), "moge")
            source_moge = os.path.join(_repo_root(), "third_party", "MoGe", "moge")
            if importlib.util.find_spec("moge") is None and not (
                os.path.isdir(frozen_moge) or os.path.isdir(source_moge)
            ):
                continue
        sets = {"corridorkey": weight_sets_for("v1")["corridorkey"]} if engine == "v1" else weight_sets_for(engine)
        sets = {name: path if os.path.isabs(path) else os.path.join(_repo_root(), path) for name, path in sets.items()}
        if all(_check_weights_exist(name, path) for name, path in sets.items()):
            available.append(engine)
    return available


def weight_sets_for(engine: str | None = None) -> dict[str, str]:
    """Weight sets (name -> directory) for ``engine`` (default: the selected engine)."""
    if engine is None:
        from backend.engine import engine_version

        engine = engine_version()
    return WEIGHT_SETS_V2 if engine == "v2" else WEIGHT_SETS_V1


def _repo_root() -> str:
    """Find the repo root by walking up from this file."""
    d = os.path.dirname(os.path.abspath(__file__))
    # web/node/ -> web/ -> repo root
    return os.path.dirname(os.path.dirname(d))


def sync_weights(main_url: str, weight_names: list[str] | None = None, engine: str | None = None) -> None:
    """Download missing weights. Tries HuggingFace first, falls back to main server.

    Args:
        main_url: Base URL of the main CorridorKey server (LAN fallback).
        weight_names: Which weight sets to sync. None = all sets of the engine.
        engine: "v1" or "v2". None = the engine selected by CK_ENGINE_VERSION.
    """
    root = _repo_root()
    sets = weight_sets_for(engine)

    if weight_names is None:
        weight_names = list(sets.keys())

    for name in weight_names:
        local_dir = sets.get(name)
        if local_dir is None:
            logger.warning(f"Unknown weight set: {name}")
            continue

        abs_local = os.path.join(root, local_dir)

        # Already have weights?
        if _check_weights_exist(name, abs_local):
            logger.info(f"Weights '{name}' already present")
            continue

        # Try 1: HuggingFace (canonical source, CDN-backed)
        logger.info(f"Attempting HuggingFace download for '{name}'...")
        try:
            _download_from_hf(name, abs_local)
            if _check_weights_exist(name, abs_local):
                continue  # Success
        except Exception as e:
            logger.warning(f"HuggingFace download failed for '{name}': {e}, falling back to server")

        # Try 2: Main server (LAN fallback for air-gapped environments)
        try:
            _download_from_server(main_url, name, abs_local)
        except Exception as e:
            logger.error("Server weight sync failed for '%s': %s", name, e)


def _validated_manifest_path(rel_path: str, root: str) -> str:
    """Return a contained destination for a normalized relative POSIX path."""
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
        raise ValueError("Invalid manifest path")
    if rel_path.startswith("/") or "\\" in rel_path or re.match(r"^[A-Za-z]:", rel_path):
        raise ValueError("Invalid manifest path")
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid manifest path")
    resolved_root = os.path.realpath(os.path.abspath(root))
    resolved_dest = os.path.realpath(os.path.join(resolved_root, *parts))
    try:
        common = os.path.commonpath([resolved_root, resolved_dest])
    except ValueError as exc:
        raise ValueError("Invalid manifest path") from exc
    if common != resolved_root or resolved_dest == resolved_root:
        raise ValueError("Invalid manifest path")
    return resolved_dest


def _download_from_server(main_url: str, name: str, abs_local: str) -> None:
    """Download weights from the main server."""
    if name == "cradio":
        logger.warning("Refusing server fallback for C-RADIO because the snapshot includes executable code")
        return
    base = main_url.rstrip("/")
    try:
        with httpx.Client(timeout=30) as client:
            r = client.get(f"{base}/api/system/weights/{name}/manifest")
            if r.status_code != 200:
                logger.debug(f"Server weight manifest for '{name}': HTTP {r.status_code}")
                return
            manifest = r.json()
    except Exception as e:
        logger.warning(f"Could not fetch manifest for '{name}' from server: {e}")
        return

    remote_files = manifest.get("files", [])
    if not remote_files:
        logger.debug(f"No files for '{name}' on server")
        return

    validated = []
    for entry in remote_files:
        size = entry.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError(f"Invalid manifest size for {entry.get('path', '<unknown>')!r}")
        validated.append((entry, _validated_manifest_path(entry["path"], abs_local), size))

    to_download = []
    for entry, local_path, size in validated:
        pinned_digest = _PINNED_SHA256.get((name, entry["path"]))
        if (
            os.path.isfile(local_path)
            and os.path.getsize(local_path) == size
            and (pinned_digest is None or _sha256_file(local_path) == pinned_digest)
        ):
            continue
        to_download.append((entry, local_path, size))

    if not to_download:
        logger.info(f"Weights '{name}' up to date from server ({len(remote_files)} files)")
        return

    import time as _time

    downloaded = 0
    with httpx.Client(timeout=600) as client:
        for entry, _, expected_size in to_download:
            rel_path = entry["path"]
            local_path = _validated_manifest_path(rel_path, abs_local)
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            encoded_path = quote(rel_path, safe="/")
            url = f"{base}/api/system/weights/{name}/file/{encoded_path}"
            part = local_path + ".part"
            dl_start = _time.time()
            try:
                written = 0
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    with open(part, "wb") as f:
                        for chunk in resp.iter_bytes(chunk_size=8 * 1024 * 1024):
                            f.write(chunk)
                            written += len(chunk)
                if expected_size is not None and written != expected_size:
                    raise ValueError(f"Downloaded size {written} does not match manifest size {expected_size}")
                pinned_digest = _PINNED_SHA256.get((name, entry["path"]))
                if pinned_digest and _sha256_file(part) != pinned_digest:
                    raise ValueError(f"SHA-256 mismatch for pinned asset {entry['path']!r}")
                os.replace(part, local_path)
                downloaded += 1
                elapsed = _time.time() - dl_start
                mb = written / (1024 * 1024)
                logger.info(
                    f"  [{downloaded}/{len(to_download)}] {rel_path} ({mb:.1f} MB, {mb / max(1, elapsed):.1f} MB/s)"
                )
            except Exception as e:
                if os.path.exists(part):
                    os.remove(part)
                logger.error(f"  Failed to download {rel_path}: {e}")
    logger.info(f"Server weight sync for '{name}': {downloaded}/{len(to_download)} files")


def _check_weights_exist(name: str, local_dir: str) -> bool:
    """Check if a weight set is complete by verifying all required files exist.

    Uses _REQUIRED_FILES for the specific model. Falls back to "any model file exists"
    for unknown weight sets.
    """
    if not os.path.isdir(local_dir):
        return False

    required = _REQUIRED_FILES.get(name)
    if required:
        for rel_path in required:
            full_path = os.path.join(local_dir, rel_path)
            if not os.path.isfile(full_path):
                logger.debug(f"Weight check '{name}': missing {rel_path}")
                return False

        for (set_name, rel_path), digest in _PINNED_SHA256.items():
            if set_name == name:
                full_path = os.path.join(local_dir, rel_path)
                if not os.path.isfile(full_path):
                    logger.warning("Weight check '%s': pinned SHA-256 mismatch for %s", name, rel_path)
                    return False
                stat = os.stat(full_path)
                cache_key = (full_path, stat.st_size, stat.st_mtime_ns, digest)
                if cache_key not in _verified_hashes:
                    _verified_hashes[cache_key] = _sha256_file(full_path) == digest
                if not _verified_hashes[cache_key]:
                    logger.warning("Weight check '%s': pinned SHA-256 mismatch for %s", name, rel_path)
                    return False
        return True

    # Fallback for unknown weight sets: any model file exists
    for _root, _dirs, files in os.walk(local_dir):
        for f in files:
            if f.endswith((".pth", ".safetensors", ".bin")) and not f.startswith("."):
                return True
    return False


def _stream_download(
    url: str,
    local_path: str,
    label: str,
    *,
    follow_redirects: bool = True,
    expected_size: int | None = None,
    expected_md5_b64: str | None = None,
    expected_sha256: str | None = None,
) -> None:
    with _download_lock_guard:
        lock = _download_locks.setdefault(os.path.abspath(local_path), threading.Lock())
    with lock:
        _stream_download_locked(
            url,
            local_path,
            label,
            follow_redirects=follow_redirects,
            expected_size=expected_size,
            expected_md5_b64=expected_md5_b64,
            expected_sha256=expected_sha256,
        )


def _stream_download_locked(
    url: str,
    local_path: str,
    label: str,
    *,
    follow_redirects: bool = True,
    expected_size: int | None = None,
    expected_md5_b64: str | None = None,
    expected_sha256: str | None = None,
) -> None:
    """Download ``url`` to ``local_path`` via a ``.part`` file, resuming a partial one."""
    import time as _time

    part = local_path + ".part"
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    resume_from = os.path.getsize(part) if os.path.isfile(part) else 0
    headers = {"Range": f"bytes={resume_from}-"} if resume_from else {}

    def verify_and_replace() -> None:
        size = os.path.getsize(part)
        if expected_size is not None and size != expected_size:
            os.remove(part)
            raise ValueError(f"Downloaded size {size} does not match expected size {expected_size}")
        if expected_md5_b64 is not None:
            digest = hashlib.md5()
            with open(part, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    digest.update(chunk)
            actual = base64.b64encode(digest.digest()).decode()
            if actual != expected_md5_b64:
                os.remove(part)
                raise ValueError("Downloaded MD5 digest does not match expected digest")
        if expected_sha256 is not None and _sha256_file(part) != expected_sha256:
            os.remove(part)
            raise ValueError("Downloaded SHA-256 digest does not match pinned digest")
        os.replace(part, local_path)

    with httpx.Client(timeout=600, follow_redirects=follow_redirects) as client:
        with client.stream("GET", url, headers=headers) as resp:
            if resume_from and resp.status_code == 416:
                content_range = resp.headers.get("content-range", "")
                match = re.fullmatch(r"bytes \*/(\d+)", content_range.strip())
                if match and int(match.group(1)) == os.path.getsize(part):
                    verify_and_replace()
                    return
                os.remove(part)
                raise httpx.HTTPStatusError(
                    "Range request rejected and partial file size could not be verified",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            if resume_from and resp.status_code != 206:
                resume_from = 0  # server ignored Range; restart
            content_len = int(resp.headers.get("content-length", 0))
            total_size = content_len + resume_from
            written = resume_from
            last_pct = -1
            dl_start = _time.time()
            with open(part, "ab" if resume_from else "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=8 * 1024 * 1024):
                    f.write(chunk)
                    written += len(chunk)
                    if total_size > 10 * 1024 * 1024:
                        pct = int(written / total_size * 100)
                        if pct >= last_pct + 10:
                            speed = (written - resume_from) / max(1, _time.time() - dl_start)
                            logger.info(
                                f"  {label}: {written / (1024 * 1024):.0f}/{total_size / (1024 * 1024):.0f} MB "
                                f"({pct}%, {speed / (1024 * 1024):.1f} MB/s)"
                            )
                            last_pct = pct
    verify_and_replace()


def _download_from_hf(name: str, local_dir: str) -> None:
    """Download weights from HuggingFace using the raw HTTP API.

    No pip packages needed — just httpx (already installed).
    Uses the HF API to list repo files, then downloads each via CDN.
    Partial ``.part`` files are resumed. Sets without a HF repo may list
    direct ``urls`` (e.g. RVM on Google storage).
    """
    hf_info = HF_REPOS.get(name)
    if not hf_info:
        logger.warning(f"No HuggingFace repo configured for '{name}'")
        return

    if _check_weights_exist(name, local_dir):
        logger.info(f"Weights '{name}' already present locally, skipping HuggingFace download")
        return

    os.makedirs(local_dir, exist_ok=True)

    repo = hf_info.get("repo")
    # (relative path -> url)
    targets: dict[str, str] = dict(hf_info.get("urls", {}))
    if repo:
        revision = hf_info.get("revision", "main")
        specific_files = hf_info.get("files")
        exclude = tuple(hf_info.get("exclude_suffixes", ()))
        logger.info(f"Downloading '{name}' from HuggingFace ({repo}@{revision[:7]})...")
        if specific_files:
            file_list = specific_files
        else:
            api_url = f"https://huggingface.co/api/models/{repo}/tree/{revision}"
            with httpx.Client(timeout=30) as client:
                r = client.get(api_url)
                r.raise_for_status()
                tree = r.json()
            file_list = _hf_collect_files(repo, tree, revision=revision)
        for rel_path in file_list:
            if exclude and rel_path.endswith(exclude):
                continue
            if name == "cradio" and rel_path == "hf_model.py":
                continue  # the executable loader is shipped and hash-pinned in the package
            targets[rel_path] = f"https://huggingface.co/{repo}/resolve/{revision}/{rel_path}"
    else:
        logger.info(f"Downloading '{name}' from direct URL...")

    downloaded = 0
    for rel_path, url in targets.items():
        local_path = _validated_manifest_path(rel_path, local_dir)
        pinned_digest = _PINNED_SHA256.get((name, rel_path))
        if os.path.isfile(local_path):
            if pinned_digest is None or _sha256_file(local_path) == pinned_digest:
                continue
            os.remove(local_path)
        try:
            _stream_download(
                url,
                local_path,
                rel_path,
                expected_md5_b64=_RVM_MD5_B64 if name == "rvm" and rel_path == _RVM_FILE else None,
                expected_sha256=_PINNED_SHA256.get((name, rel_path)),
            )
            downloaded += 1
            size_mb = os.path.getsize(local_path) / (1024 * 1024)
            logger.info(f"  [{downloaded}] {rel_path} ({size_mb:.1f} MB)")
        except Exception as e:
            # Keep the .part file so the next attempt can resume
            logger.error(f"  Failed to download {rel_path}: {e}")
            raise

    logger.info(f"Download complete for '{name}' ({downloaded} files)")


def _hf_collect_files(repo: str, tree: list, prefix: str = "", revision: str = "main") -> list[str]:
    """Recursively collect file paths from HuggingFace tree API response."""
    files = []
    for item in tree:
        path = item.get("path", "")
        if item.get("type") == "file":
            # Skip .gitattributes and other metadata
            if not path.startswith(".") and not path.endswith(".md"):
                files.append(path)
        elif item.get("type") == "directory":
            # Fetch subtree
            try:
                api_url = f"https://huggingface.co/api/models/{repo}/tree/{revision}/{path}"
                with httpx.Client(timeout=30) as client:
                    r = client.get(api_url)
                    r.raise_for_status()
                    subtree = r.json()
                files.extend(_hf_collect_files(repo, subtree, path, revision))
            except Exception:
                pass
    return files
