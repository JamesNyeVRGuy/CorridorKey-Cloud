"""File transfer utilities for nodes without shared storage.

Downloads input frames from the main machine and uploads results back.
Uses tar bundle downloads for speed, with per-file fallback.
"""

from __future__ import annotations

import dataclasses
import io
import logging
import os
import tarfile
import threading
import time as _time
from collections.abc import Callable
from pathlib import Path

import httpx

from backend.frame_ranges import inclusive_frame_slice

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class TransferStats:
    """Tracks bytes transferred and wall-clock time for speed measurement."""

    bytes_transferred: int = 0
    elapsed_seconds: float = 0.0

    @property
    def mbps(self) -> float:
        """Megabytes per second."""
        if self.elapsed_seconds <= 0:
            return 0.0
        return (self.bytes_transferred / (1024 * 1024)) / self.elapsed_seconds


# Max concurrent file transfers across all nodes on this machine.
# Prevents multiple jobs from saturating the network simultaneously.
_transfer_semaphore = threading.Semaphore(2)


class TransferCancelled(Exception):
    """Raised when a file transfer is cancelled mid-stream."""


class TransferSizeExceeded(RuntimeError):
    """Raised when streamed node input bytes exceed the job budget."""


# Transient HTTP status codes worth retrying (server restart, load balancer hiccup)
_RETRY_STATUSES = {401, 500, 502, 503, 504}
_MAX_RETRIES = 3
_RETRY_DELAY = 3  # seconds


def list_upload_files(src_dir: str) -> list[str]:
    """Return sorted top-level regular filenames in src_dir."""
    if not os.path.isdir(src_dir):
        return []
    return sorted(f for f in os.listdir(src_dir) if os.path.isfile(os.path.join(src_dir, f)))


def _with_retry(fn, description: str = "request"):
    """Retry a function on transient HTTP errors."""
    last_err = None
    for attempt in range(_MAX_RETRIES):
        try:
            return fn()
        except httpx.HTTPStatusError as e:
            if e.response.status_code in _RETRY_STATUSES and attempt < _MAX_RETRIES - 1:
                code = e.response.status_code
                logger.warning(f"{description}: {code}, retry in {_RETRY_DELAY}s ({attempt + 1}/{_MAX_RETRIES})")
                _time.sleep(_RETRY_DELAY)
                last_err = e
            else:
                raise
    raise last_err  # shouldn't reach here


class _NodeAuth(httpx.Auth):
    """Sets the bearer token on every request, so a rotated token applies at once."""

    def __init__(self, token: str | Callable[[], str]):
        self._token = token

    def auth_flow(self, request: httpx.Request):
        token = self._token() if callable(self._token) else self._token
        if token:
            request.headers["Authorization"] = f"Bearer {token}"
        yield request


class FileTransfer:
    """Handles file downloads/uploads between node and main machine."""

    def __init__(self, main_url: str, node_id: str, timeout: float = 300, auth_token: str | Callable[[], str] = ""):
        self.main_url = main_url.rstrip("/")
        self.node_id = node_id
        self.timeout = timeout
        self._auth = _NodeAuth(auth_token)

    def set_job_id(self, job_id: str | None, *, job_routes: bool = False) -> None:
        """Set the current job_id for org-scoped file resolution.

        With ``job_routes`` files are addressed by the job alone; callers then
        pass the job id wherever a clip name is expected, and it is only used
        in local paths and log messages.
        """
        self._job_id = job_id
        self._job_routes = job_routes

    def _url(self, clip_name: str, path: str) -> str:
        job_id = getattr(self, "_job_id", None)
        if getattr(self, "_job_routes", False):
            return f"{self.main_url}/api/nodes/{self.node_id}/jobs/{job_id}/files/{path}"
        base = f"{self.main_url}/api/nodes/{self.node_id}/files/{clip_name}/{path}"
        if job_id:
            sep = "&" if "?" in base else "?"
            base += f"{sep}job_id={job_id}"
        return base

    def list_files(self, clip_name: str, pass_name: str) -> tuple[str | None, list[str]]:
        """List files available for a clip pass.

        Returns (directory_name, file_list). directory_name is the actual
        subdirectory on the server (e.g. "Frames" or "Input").
        """

        def request():
            with httpx.Client(timeout=30, auth=self._auth) as client:
                r = client.get(self._url(clip_name, f"{pass_name}"))
                r.raise_for_status()
                return r.json()

        data = _with_retry(request, f"list {pass_name}")
        return data.get("directory"), data.get("files", [])

    def download_pass(
        self,
        clip_name: str,
        pass_name: str,
        clip_dir: str,
        frame_range: tuple[int, int] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        max_bytes: int | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[int, TransferStats]:
        """Download files for a clip pass into the correct subdirectory.

        Tries tar bundle download first (single HTTP request for all files),
        falls back to per-file download if the bundle endpoint isn't available.

        Args:
            clip_name: Name of the clip.
            pass_name: Pass type ("input", "alpha", "mask", "source").
            clip_dir: Local clip root directory (files go into a subdirectory).
            frame_range: Optional (start, end) to only download frames in range.
            is_cancelled: Optional callback returning True if the job was cancelled.
            on_progress: Optional callback receiving (downloaded_bytes, total_bytes).

        Returns (file_count, TransferStats).
        """
        # Try bundle download first
        try:
            count, stats = self._download_bundle(
                clip_name, pass_name, clip_dir, frame_range, is_cancelled, max_bytes, on_progress=on_progress
            )
            if count > 0:
                return count, stats
        except TransferCancelled:
            raise
        except TransferSizeExceeded:
            raise
        except Exception as e:
            logger.debug(f"Bundle download failed, falling back to per-file: {e}")

        return self._download_per_file(
            clip_name, pass_name, clip_dir, frame_range, is_cancelled, max_bytes, on_progress=on_progress
        )

    def _download_bundle(
        self,
        clip_name: str,
        pass_name: str,
        clip_dir: str,
        frame_range: tuple[int, int] | None,
        is_cancelled: Callable[[], bool] | None = None,
        max_bytes: int | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[int, TransferStats]:
        """Download files as a tar stream (single HTTP request)."""
        params = {}
        if frame_range:
            params["start"] = frame_range[0]
            params["end"] = frame_range[1]

        # Merge into the URL: passing params= to httpx replaces the query string, dropping job_id.
        url = httpx.URL(self._url(clip_name, f"{pass_name}/bundle")).copy_merge_params(params)
        net_bytes = 0
        with _transfer_semaphore, httpx.Client(timeout=self.timeout, auth=self._auth) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return 0, TransferStats()

                raw_total = resp.headers.get("x-tar-bytes")
                try:
                    expected_bytes = int(raw_total) if raw_total is not None else 0
                except ValueError:
                    expected_bytes = 0
                if expected_bytes < 0:
                    expected_bytes = 0

                # Stream tar data -- time only the network I/O
                buf = io.BytesIO()
                t0 = _time.monotonic()
                last_report = t0
                last_reported_bytes = 0
                for chunk in resp.iter_bytes(chunk_size=2 * 1024 * 1024):
                    if is_cancelled and is_cancelled():
                        raise TransferCancelled(f"Download cancelled: {clip_name}/{pass_name}")
                    if max_bytes is not None and buf.tell() + len(chunk) > max_bytes:
                        raise TransferSizeExceeded(f"Job input transfer exceeded the {max_bytes}-byte limit")
                    buf.write(chunk)
                    if on_progress:
                        now = _time.monotonic()
                        if now - last_report >= 0.5:
                            downloaded = buf.tell()
                            on_progress(downloaded, expected_bytes)
                            last_reported_bytes = downloaded
                            last_report = now
                net_elapsed = _time.monotonic() - t0
                net_bytes = buf.tell()
                if on_progress and net_bytes > 0 and net_bytes != last_reported_bytes:
                    on_progress(net_bytes, expected_bytes)
                buf.seek(0)

                # Extract tar (CPU work, not timed)
                count = 0
                extracted_bytes = 0
                with tarfile.open(fileobj=buf, mode="r|") as tar:
                    for member in tar:
                        if member.isfile():
                            dest = os.path.join(clip_dir, member.name)
                            os.makedirs(os.path.dirname(dest), exist_ok=True)
                            with open(dest, "wb") as f:
                                extracted = tar.extractfile(member)
                                if extracted:
                                    while chunk := extracted.read(1024 * 1024):
                                        extracted_bytes += len(chunk)
                                        if max_bytes is not None and extracted_bytes > max_bytes:
                                            raise TransferSizeExceeded(
                                                f"Expanded job inputs exceeded the {max_bytes}-byte limit"
                                            )
                                        f.write(chunk)
                            count += 1

        stats = TransferStats(bytes_transferred=net_bytes, elapsed_seconds=net_elapsed)
        directory = resp.headers.get("x-tar-directory", pass_name)
        logger.info(
            f"Downloaded {count} files (bundle, {stats.mbps:.1f} MB/s) for {clip_name}/{pass_name} -> {directory}/"
        )
        return count, stats

    def _download_per_file(
        self,
        clip_name: str,
        pass_name: str,
        clip_dir: str,
        frame_range: tuple[int, int] | None,
        is_cancelled: Callable[[], bool] | None = None,
        max_bytes: int | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[int, TransferStats]:
        """Download files one at a time (fallback)."""
        directory, files = self.list_files(clip_name, pass_name)
        if not files or not directory:
            return 0, TransferStats()

        files = inclusive_frame_slice(files, frame_range)

        dest_dir = os.path.join(clip_dir, directory)
        os.makedirs(dest_dir, exist_ok=True)
        count = 0
        total_bytes = 0
        total_elapsed = 0.0
        last_report = _time.monotonic()
        last_reported_bytes = 0

        for fname in files:
            if is_cancelled and is_cancelled():
                raise TransferCancelled(f"Download cancelled: {clip_name}/{pass_name}")

            dest_path = os.path.join(dest_dir, fname)
            if os.path.isfile(dest_path):
                count += 1
                continue

            url = self._url(clip_name, f"{pass_name}/{fname}")
            tmp_path = dest_path + ".part"
            file_bytes = 0

            def _do_download(u=url, tp=tmp_path, dp=dest_path, current_total=total_bytes):
                nonlocal file_bytes, last_report, last_reported_bytes
                file_bytes = 0
                with _transfer_semaphore, httpx.Client(timeout=self.timeout, auth=self._auth) as client:
                    try:
                        with client.stream("GET", u) as resp:
                            resp.raise_for_status()
                            with open(tp, "wb") as f:
                                for chunk in resp.iter_bytes(chunk_size=8 * 1024 * 1024):
                                    if max_bytes is not None and current_total + file_bytes + len(chunk) > max_bytes:
                                        raise TransferSizeExceeded(
                                            f"Job input transfer exceeded the {max_bytes}-byte limit"
                                        )
                                    f.write(chunk)
                                    file_bytes += len(chunk)
                                    if on_progress:
                                        now = _time.monotonic()
                                        if now - last_report >= 0.5:
                                            reported = current_total + file_bytes
                                            on_progress(reported, 0)
                                            last_reported_bytes = reported
                                            last_report = now
                        os.replace(tp, dp)
                    except Exception:
                        if os.path.isfile(tp):
                            os.remove(tp)
                        raise

            t0 = _time.monotonic()
            _with_retry(_do_download, f"Download {fname}")
            total_elapsed += _time.monotonic() - t0
            total_bytes += file_bytes
            count += 1

        if on_progress and total_bytes > 0 and total_bytes != last_reported_bytes:
            on_progress(total_bytes, 0)

        stats = TransferStats(bytes_transferred=total_bytes, elapsed_seconds=total_elapsed)
        logger.info(f"Downloaded {count} files ({stats.mbps:.1f} MB/s) for {clip_name}/{pass_name} -> {directory}/")
        return count, stats

    def upload_file(self, clip_name: str, pass_name: str, file_path: str) -> None:
        """Upload a single result file to the main machine."""
        fname = Path(file_path).name
        url = self._url(clip_name, f"{pass_name}/{fname}")

        def _do():
            with _transfer_semaphore, httpx.Client(timeout=self.timeout, auth=self._auth) as client:
                with open(file_path, "rb") as f:
                    r = client.post(url, files={"file": (fname, f)})
                    r.raise_for_status()

        _with_retry(_do, f"Upload {fname}")

    def upload_directory(
        self,
        clip_name: str,
        pass_name: str,
        src_dir: str,
        is_cancelled: Callable[[], bool] | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> tuple[int, TransferStats]:
        """Upload all files in a directory as results.

        Tries tar bundle upload first (single HTTP request), falls back
        to per-file upload if bundle endpoint isn't available.

        Returns (file_count, TransferStats).
        """
        files = list_upload_files(src_dir)
        if not files:
            return 0, TransferStats()

        # Track acknowledged filenames across bundle retries and per-file fallback
        # so progress counts each file's raw bytes at most once.
        acked_files: set[str] = set()

        # Try bundle upload first
        try:
            count, stats = self._upload_bundle(
                clip_name,
                pass_name,
                src_dir,
                files,
                is_cancelled,
                on_progress=on_progress,
                acked_files=acked_files,
            )
            if count > 0:
                return count, stats
        except TransferCancelled:
            raise
        except Exception as e:
            logger.warning(f"Bundle upload failed, falling back to per-file: {e}")

        # Per-file fallback
        count = 0
        total_bytes = 0
        pending_bytes = 0
        last_report = _time.monotonic()
        t0 = _time.monotonic()
        for i, fname in enumerate(files):
            if is_cancelled and is_cancelled():
                raise TransferCancelled(f"Upload cancelled: {clip_name}/{pass_name}")
            fpath = os.path.join(src_dir, fname)
            fsize = os.path.getsize(fpath)
            total_bytes += fsize
            self.upload_file(clip_name, pass_name, fpath)
            count += 1
            if fname not in acked_files:
                acked_files.add(fname)
                pending_bytes += fsize
            if on_progress and pending_bytes > 0:
                now = _time.monotonic()
                if now - last_report >= 0.5 or i == len(files) - 1:
                    on_progress(pending_bytes)
                    pending_bytes = 0
                    last_report = now

        stats = TransferStats(bytes_transferred=total_bytes, elapsed_seconds=_time.monotonic() - t0)
        logger.info(f"Uploaded {count} files (per-file, {stats.mbps:.1f} MB/s) for {clip_name}/{pass_name}")
        return count, stats

    # Max compressed bundle size per upload (stay under Cloudflare's 100MB limit)
    _MAX_BUNDLE_BYTES = 90 * 1024 * 1024

    def _upload_bundle(
        self,
        clip_name: str,
        pass_name: str,
        src_dir: str,
        files: list[str],
        is_cancelled: Callable[[], bool] | None = None,
        on_progress: Callable[[int], None] | None = None,
        acked_files: set[str] | None = None,
    ) -> tuple[int, TransferStats]:
        """Upload files as gzip-compressed tar chunks.

        Splits into multiple uploads if the compressed size exceeds 90MB
        (Cloudflare's 100MB upload limit). Each chunk is a complete tar
        that the server extracts independently.
        """

        # Build tar in memory and check size -- split into chunks if needed
        chunks = self._build_tar_chunks_with_files(src_dir, files)
        seen_files = acked_files if acked_files is not None else set()

        total_count = 0
        total_bytes = 0
        net_elapsed = 0.0
        url = self._url(clip_name, f"{pass_name}/bundle")

        for i, (compressed, chunk_files) in enumerate(chunks):
            if is_cancelled and is_cancelled():
                raise TransferCancelled(f"Upload cancelled: {clip_name}/{pass_name}")
            total_bytes += len(compressed)

            def _do_chunk(chunk=compressed):
                with _transfer_semaphore, httpx.Client(timeout=self.timeout, auth=self._auth) as client:
                    r = client.post(
                        url,
                        content=chunk,
                        headers={
                            "Content-Type": "application/x-tar",
                            "Content-Encoding": "gzip",
                            "Content-Length": str(len(chunk)),
                        },
                    )
                    r.raise_for_status()
                    return r.json()

            t0 = _time.monotonic()
            data = _with_retry(_do_chunk, f"Bundle chunk {i + 1}/{len(chunks)}")
            net_elapsed += _time.monotonic() - t0
            chunk_count = data.get("count", 0)
            total_count += chunk_count
            newly_acked_bytes = 0
            for fname, fsize in chunk_files:
                if fname not in seen_files:
                    seen_files.add(fname)
                    newly_acked_bytes += fsize
            if on_progress and newly_acked_bytes > 0:
                on_progress(newly_acked_bytes)
            if len(chunks) > 1:
                logger.info(
                    f"  Chunk {i + 1}/{len(chunks)}: {len(compressed) / (1024 * 1024):.0f}MB -> {chunk_count} files"
                )

        stats = TransferStats(bytes_transferred=total_bytes, elapsed_seconds=net_elapsed)
        mb = total_bytes / (1024 * 1024)
        chunk_info = f", {len(chunks)} chunks" if len(chunks) > 1 else ""
        logger.info(
            f"Uploaded {total_count} files (bundle, {mb:.1f}MB gzip{chunk_info}, "
            f"{stats.mbps:.1f} MB/s) for {clip_name}/{pass_name}"
        )
        return total_count, stats

    def _build_tar_chunks(self, src_dir: str, files: list[str]) -> list[bytes]:
        """Build gzip-compressed tar chunks, each under _MAX_BUNDLE_BYTES."""
        return [compressed for compressed, _raw in self._build_tar_chunks_with_sizes(src_dir, files)]

    def _build_tar_chunks_with_sizes(self, src_dir: str, files: list[str]) -> list[tuple[bytes, int]]:
        """Build gzip-compressed tar chunks paired with each chunk's raw source bytes."""
        return [
            (compressed, sum(fsize for _fname, fsize in chunk_files))
            for compressed, chunk_files in self._build_tar_chunks_with_files(src_dir, files)
        ]

    def _build_tar_chunks_with_files(self, src_dir: str, files: list[str]) -> list[tuple[bytes, list[tuple[str, int]]]]:
        """Build gzip-compressed tar chunks paired with each chunk's (filename, raw_bytes) list.

        Only top-level regular files are included (nested directories are skipped)
        to match upload_directory, agent byte totals, and flat server extraction.
        Streams one chunk at a time instead of buffering the entire tar.
        Only one chunk is in memory at a time — peak RAM = one chunk (~90MB).
        """
        import gzip

        file_entries = [
            (fname, os.path.getsize(os.path.join(src_dir, fname)))
            for fname in files
            if os.path.isfile(os.path.join(src_dir, fname))
        ]
        if not file_entries:
            return []

        total_raw = sum(fsize for _fname, fsize in file_entries)
        total_mb = total_raw / (1024 * 1024)
        logger.info(f"Preparing {len(file_entries)} files ({total_mb:.0f}MB) for upload...")

        # Estimate compression ratio from first file to plan chunking
        first_path = os.path.join(src_dir, file_entries[0][0])
        sample_raw = open(first_path, "rb").read()
        sample_gz = gzip.compress(sample_raw, compresslevel=1)
        ratio = len(sample_raw) / max(1, len(sample_gz))
        raw_limit = int(self._MAX_BUNDLE_BYTES * ratio * 0.85)  # 85% safety margin

        # Split files into chunk groups by estimated size
        chunk_groups: list[list[tuple[str, int]]] = []
        current_group: list[tuple[str, int]] = []
        current_size = 0

        for fname, fsize in file_entries:
            if current_size + fsize > raw_limit and current_group:
                chunk_groups.append(current_group)
                current_group = []
                current_size = 0
            current_group.append((fname, fsize))
            current_size += fsize

        if current_group:
            chunk_groups.append(current_group)

        # Compress one chunk at a time (only one in memory)
        t0 = _time.time()
        chunks: list[tuple[bytes, list[tuple[str, int]]]] = []
        total_compressed = 0

        for group in chunk_groups:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                for fname, _fsize in group:
                    tar.add(os.path.join(src_dir, fname), arcname=fname, recursive=False)
            compressed = gzip.compress(buf.getvalue(), compresslevel=1)
            chunks.append((compressed, group))
            total_compressed += len(compressed)
            del buf  # free raw buffer immediately

        elapsed = _time.time() - t0
        comp_mb = total_compressed / (1024 * 1024)
        logger.info(
            f"Compressed {total_mb:.0f}MB → {comp_mb:.0f}MB "
            f"({total_mb / max(1, comp_mb):.1f}x, {len(chunks)} chunks) in {elapsed:.1f}s"
        )

        return chunks
