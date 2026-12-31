"""Auto-updater for the CorridorKey node agent standalone binary.

Checks the HuggingFace Hub repo that the release workflow publishes to
(see .github/workflows/release-node.yml), downloads a newer node-v* build
in the background, and applies it via a platform-specific helper script
that replaces the running binary after exit.

Nothing is installed unless the release's signed manifest verifies against a
key built into the node (release_signing.py) and the downloaded archive
matches the SHA-256 and size it lists. Hugging Face is only a mirror: whoever
controls that account still can't push code to nodes without the signing key.

Only active in frozen (PyInstaller) builds: no-op when running from source.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
import zipfile

from .release_signing import (
    MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    SIGNATURE_NAME,
    ReleaseFile,
    ReleaseVerificationError,
    check_file,
    verify_manifest,
)

logger = logging.getLogger(__name__)

# HuggingFace repo hosting the node binaries. The release workflow uploads
# every build here under {tag}/... and mirrors the latest build to latest/.
_HF_REPO = "JamesNyeVRGuy/corridorkey-node"
_CHECK_INTERVAL = 3600  # 1 hour between checks


def is_frozen() -> bool:
    """Return True if running as a PyInstaller frozen binary."""
    return getattr(sys, "frozen", False)


def _embedded_version() -> dict[str, str]:
    """Return the embedded _version.env dict; empty on non-frozen/dev builds."""
    try:
        from .agent import _EMBEDDED_VERSION
    except Exception:
        return {}
    return _EMBEDDED_VERSION or {}


def _current_tag() -> str | None:
    """Embedded release tag like 'node-v0.0.43', or None on dev/legacy builds."""
    tag = os.environ.get("CK_BUILD_TAG", "").strip() or _embedded_version().get("CK_BUILD_TAG", "").strip()
    return tag or None


def _parse_node_version(tag: str) -> tuple[int, ...] | None:
    """Parse 'node-v0.0.44' -> (0, 0, 44). Returns None on malformed input."""
    stripped = tag.removeprefix("node-v")
    try:
        parts = tuple(int(p) for p in stripped.split("."))
    except ValueError:
        return None
    return parts or None


def get_current_version() -> str:
    """Human-readable current version: semver ('0.0.43') when tagged, else commit."""
    tag = _current_tag()
    if tag:
        return tag.removeprefix("node-v")
    return os.environ.get("CK_BUILD_COMMIT", "dev")


def _gpu_variant() -> str | None:
    """Return 'nvidia' or 'amd' based on the torch build shipped in this binary."""
    try:
        import torch
    except Exception:
        return None
    if getattr(torch.version, "hip", None):
        return "amd"
    if getattr(torch.version, "cuda", None):
        return "nvidia"
    return None


def get_install_dir() -> str:
    """Get the directory containing the running binary."""
    if is_frozen():
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _staging_dir() -> str:
    """Get or create the staging directory for downloaded updates."""
    d = os.path.join(os.path.expanduser("~"), ".corridorkey", "update")
    os.makedirs(d, exist_ok=True)
    return d


def check_for_update() -> dict | None:
    """Poll HuggingFace for a newer node-v* build matching this binary's variant.

    Returns an update_info dict {tag, version, download_url, size, sha256,
    name} if a newer, correctly signed release exists, else None. Size and
    hash come from the signed manifest, never from the file listing. Binaries built before CK_BUILD_TAG was
    embedded in _version.env cannot be compared and are skipped: they must be
    reinstalled manually once to pick up auto-update.
    """
    import httpx

    current_tag = _current_tag()
    if not current_tag:
        logger.debug("No CK_BUILD_TAG on this build, skipping update check")
        return None
    current_ver = _parse_node_version(current_tag)
    if current_ver is None:
        logger.debug("Unparseable current tag %r, skipping update check", current_tag)
        return None

    if sys.platform != "win32":
        logger.debug("Auto-update only implemented for Windows binaries")
        return None

    variant = _gpu_variant()
    if not variant:
        logger.debug("Could not determine GPU variant, skipping update check")
        return None
    asset_name = f"corridorkey-node-{variant}-win-x64.zip"

    try:
        url = f"https://huggingface.co/api/models/{_HF_REPO}/tree/main?recursive=true"
        r = httpx.get(url, timeout=15)
        r.raise_for_status()
        tree = r.json()
    except Exception:
        logger.debug("HF tree listing failed", exc_info=True)
        return None

    # Pick the highest node-v* whose directory contains our variant's zip.
    best: tuple[tuple[int, ...], str, int] | None = None  # (ver, tag, size)
    for entry in tree:
        if entry.get("type") != "file":
            continue
        path = entry.get("path", "")
        tag, _, fname = path.partition("/")
        if fname != asset_name or not tag.startswith("node-v"):
            continue
        ver = _parse_node_version(tag)
        if ver is None or ver <= current_ver:
            continue
        if best is None or ver > best[0]:
            best = (ver, tag, int(entry.get("size") or 0))

    if best is None:
        return None

    _, tag, _listed_size = best
    try:
        expected = _fetch_signed_entry(tag, asset_name)
    except ReleaseVerificationError as e:
        logger.warning("Ignoring update %s: %s", tag, e)
        return None
    except Exception:
        logger.debug("Could not fetch the release manifest for %s", tag, exc_info=True)
        return None
    return {
        "tag": tag,
        "version": tag.removeprefix("node-v"),
        "download_url": f"https://huggingface.co/{_HF_REPO}/resolve/main/{tag}/{asset_name}",
        "size": expected.size,
        "sha256": expected.sha256,
        "name": asset_name,
    }


def _fetch_small(url: str) -> bytes:
    import httpx

    with httpx.stream("GET", url, timeout=15, follow_redirects=True) as r:
        r.raise_for_status()
        data = b""
        for chunk in r.iter_bytes():
            data += chunk
            if len(data) > MAX_MANIFEST_BYTES:
                raise ReleaseVerificationError("release manifest is too large")
    return data


def _fetch_signed_entry(tag: str, asset_name: str) -> ReleaseFile:
    """Download and verify ``{tag}/release.json``; return the entry for our archive."""
    base = f"https://huggingface.co/{_HF_REPO}/resolve/main/{tag}"
    try:
        manifest = _fetch_small(f"{base}/{MANIFEST_NAME}")
        signature = _fetch_small(f"{base}/{SIGNATURE_NAME}")
    except ReleaseVerificationError:
        raise
    except Exception as e:
        # Unsigned (or half-published) releases are never installed.
        raise ReleaseVerificationError(f"no signed manifest ({e.__class__.__name__})") from e
    files = verify_manifest(manifest, signature, expected_tag=tag)
    entry = files.get(asset_name)
    if entry is None:
        raise ReleaseVerificationError(f"{asset_name} is not listed in the signed manifest")
    return entry


def _expected(update_info: dict) -> ReleaseFile:
    return ReleaseFile(sha256=update_info["sha256"], size=int(update_info["size"]))


def download_update(update_info: dict, on_progress=None) -> str | None:
    """Download the update to the staging directory.

    Returns the path to the downloaded file, or None on failure or if the
    file doesn't match the signed manifest.
    """
    import httpx

    if not update_info.get("sha256"):
        logger.warning("Refusing an update without a signed hash")
        return None
    expected = _expected(update_info)
    staging = _staging_dir()
    dest = os.path.join(staging, update_info["name"])

    # Skip if already downloaded (and still intact)
    if os.path.isfile(dest):
        try:
            check_file(dest, expected)
            logger.info("Update already downloaded: %s", dest)
            return dest
        except ReleaseVerificationError:
            os.remove(dest)

    try:
        logger.info("Downloading update: %s (%dMB)", update_info["name"], update_info["size"] // (1024 * 1024))
        with httpx.stream("GET", update_info["download_url"], timeout=300, follow_redirects=True) as r:
            r.raise_for_status()
            total = update_info["size"]
            downloaded = 0
            with open(dest + ".part", "wb") as f:
                for chunk in r.iter_bytes(chunk_size=1024 * 1024):
                    downloaded += len(chunk)
                    if downloaded > total:
                        raise ReleaseVerificationError("download is larger than the signed size")
                    f.write(chunk)
                    if on_progress and total > 0:
                        on_progress(downloaded, total)

        check_file(dest + ".part", expected)
        os.replace(dest + ".part", dest)
        logger.info("Update downloaded: %s", dest)
        return dest

    except Exception:
        logger.warning("Update download failed", exc_info=True)
        if os.path.isfile(dest + ".part"):
            os.remove(dest + ".part")
        return None


def _safe_member_path(extract_dir: str, name: str) -> str:
    """Destination for an archive member, refusing anything outside extract_dir."""
    norm = name.replace("\\", "/")
    if norm.startswith("/") or (len(norm) > 1 and norm[1] == ":") or ".." in norm.split("/"):
        raise ReleaseVerificationError(f"unsafe path in update archive: {name!r}")
    root = os.path.realpath(extract_dir)
    dest = os.path.realpath(os.path.join(root, norm))
    if dest != root and not dest.startswith(root + os.sep):
        raise ReleaseVerificationError(f"unsafe path in update archive: {name!r}")
    return dest


def _extract_zip(archive_path: str, extract_dir: str) -> None:
    with zipfile.ZipFile(archive_path, "r") as z:
        for info in z.infolist():
            _safe_member_path(extract_dir, info.filename)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ReleaseVerificationError(f"link in update archive: {info.filename!r}")
        z.extractall(extract_dir)


def _extract_tar(archive_path: str, extract_dir: str) -> None:
    import tarfile

    with tarfile.open(archive_path, "r:gz") as t:
        members = t.getmembers()
        for m in members:
            _safe_member_path(extract_dir, m.name)
            if not (m.isfile() or m.isdir()):
                raise ReleaseVerificationError(f"link or special file in update archive: {m.name!r}")
        if hasattr(tarfile, "data_filter"):
            t.extractall(extract_dir, members=members, filter="data")
        else:
            t.extractall(extract_dir, members=members)


def apply_update(archive_path: str, expected: ReleaseFile) -> None:
    """Apply the downloaded update by extracting and spawning a replacement script.

    The archive is checked against the signed manifest again first, since it
    sat in a user-writable folder after download.

    On Windows: writes a batch script that waits, copies files, relaunches.
    On Linux: writes a shell script that replaces the binary and relaunches.

    This function does NOT return on success: it exits the current process.
    """
    try:
        check_file(archive_path, expected)
    except (OSError, ReleaseVerificationError) as e:
        logger.error("Not applying update %s: %s", archive_path, e)
        return

    install_dir = get_install_dir()
    staging = _staging_dir()
    extract_dir = os.path.join(staging, "extracted")

    # Clean and extract
    if os.path.isdir(extract_dir):
        shutil.rmtree(extract_dir)

    try:
        if archive_path.endswith(".zip"):
            _extract_zip(archive_path, extract_dir)
        elif archive_path.endswith(".tar.gz"):
            _extract_tar(archive_path, extract_dir)
        else:
            logger.error("Unknown archive format: %s", archive_path)
            return
    except ReleaseVerificationError as e:
        logger.error("Not applying update: %s", e)
        shutil.rmtree(extract_dir, ignore_errors=True)
        return

    # Find the extracted directory (should be corridorkey-node/)
    extracted_contents = os.listdir(extract_dir)
    if len(extracted_contents) == 1 and os.path.isdir(os.path.join(extract_dir, extracted_contents[0])):
        source_dir = os.path.join(extract_dir, extracted_contents[0])
    else:
        source_dir = extract_dir

    if sys.platform == "win32":
        _apply_windows(source_dir, install_dir)
    else:
        _apply_linux(source_dir, install_dir)


def _apply_windows(source_dir: str, install_dir: str) -> None:
    """Windows: spawn a batch script that replaces files after we exit."""
    script = os.path.join(_staging_dir(), "update.bat")
    exe_name = os.path.basename(sys.executable)

    with open(script, "w") as f:
        f.write(f"""@echo off
timeout /t 3 /nobreak >nul
xcopy /s /y /q "{source_dir}\\*" "{install_dir}\\"
start "" "{os.path.join(install_dir, exe_name)}"
del "%~f0"
""")

    import subprocess

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    subprocess.Popen(
        ["cmd", "/c", script],
        creationflags=subprocess.DETACHED_PROCESS,
        startupinfo=si,
        close_fds=True,
    )
    logger.info("Update script launched, exiting for update")
    os._exit(0)


def _apply_linux(source_dir: str, install_dir: str) -> None:
    """Linux: spawn a shell script that replaces files after we exit."""
    script = os.path.join(_staging_dir(), "update.sh")
    exe_name = os.path.basename(sys.executable)

    with open(script, "w") as f:
        f.write(f"""#!/bin/bash
sleep 2
rm -rf "{install_dir}"/*
cp -a "{source_dir}"/* "{install_dir}"/
chmod +x "{os.path.join(install_dir, exe_name)}"
exec "{os.path.join(install_dir, exe_name)}"
""")

    os.chmod(script, 0o755)

    import subprocess

    subprocess.Popen(["/bin/bash", script], start_new_session=True)
    logger.info("Update script launched, exiting for update")
    os._exit(0)


class UpdateChecker:
    """Background thread that periodically checks for updates."""

    def __init__(self, tray=None):
        self.tray = tray
        self._pending_update: dict | None = None
        self._downloaded_path: str | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        """Start the background update checker."""
        if not is_frozen():
            logger.debug("Not a frozen build, auto-updater disabled")
            return

        self._thread = threading.Thread(target=self._loop, daemon=True, name="updater")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def apply_pending(self) -> None:
        """Apply a downloaded update. Call this when the user is ready to restart."""
        if self._downloaded_path and self._pending_update:
            apply_update(self._downloaded_path, _expected(self._pending_update))

    @property
    def has_update(self) -> bool:
        return self._downloaded_path is not None

    def _loop(self) -> None:
        # Wait a bit before first check (let the agent start up)
        self._stop.wait(30)

        while not self._stop.is_set():
            try:
                update = check_for_update()
                if update:
                    logger.info("Update available: %s", update["version"])
                    path = download_update(update)
                    if path:
                        self._pending_update = update
                        self._downloaded_path = path
                        logger.info("Update ready to apply: %s", update["version"])
                        if self.tray:
                            self.tray.set_update_available(self.apply_pending)
                            self.tray._notify(f"Update available: {update['version']}. Restart to apply.")
                        # Stop checking after finding an update
                        return
            except Exception:
                logger.debug("Update check error", exc_info=True)

            self._stop.wait(_CHECK_INTERVAL)
