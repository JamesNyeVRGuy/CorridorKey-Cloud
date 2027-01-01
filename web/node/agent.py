"""Node agent — registers with the main machine, polls for jobs, processes them.

Supports multi-GPU: spawns one subprocess per GPU using the shared
gpu_subprocess module. Single-GPU mode runs inference in-process.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path

import httpx

from device_utils import check_gpu_available, check_gpu_torch_compat, enumerate_gpus, get_cpu_stats

from . import config
from .file_transfer import FileTransfer
from .log_buffer import buffer as log_buffer
from .token_state import TokenState
from .weight_sync import sync_weights

# Use 'spawn' start method to avoid CUDA re-initialization errors on Linux/Docker.
# fork() copies the parent's CUDA context, which can't be re-initialized in children.
_mp = multiprocessing.get_context("spawn")

logger = logging.getLogger(__name__)

_REFUSAL_LOG_SECONDS = 600
# A job result is retried for this long before the node gives up on it.
_RESULT_RETRY_SECONDS = 300
_RESULT_RETRY_MAX_DELAY = 30

_ROTATION_CHECK_SECONDS = 24 * 3600
# A lost or unsaved reply is retried a few times before waiting a day.
_ROTATION_RETRY_SECONDS = 60
_ROTATION_QUICK_RETRIES = 5


def _load_embedded_version() -> dict[str, str]:
    """Load version info from _version.env (embedded by CI in frozen builds)."""
    import sys

    # In frozen builds, _version.env is bundled by PyInstaller
    if getattr(sys, "frozen", False):
        version_path = os.path.join(sys._MEIPASS, "web", "node", "_version.env")
    else:
        version_path = os.path.join(os.path.dirname(__file__), "_version.env")

    if os.path.isfile(version_path):
        result = {}
        with open(version_path) as f:
            for line in f:
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    result[k.strip()] = v.strip()
        return result
    return {}


_EMBEDDED_VERSION = _load_embedded_version()


def _get_local_version() -> str:
    """Detect version: embedded semver tag > embedded commit > git (dev) > unknown.

    The release tag (e.g. node-v0.0.43) is the actionable version for users,
    so it's preferred when present. Non-release frozen builds and source runs
    fall back to a commit hash.
    """
    tag = _EMBEDDED_VERSION.get("CK_BUILD_TAG", "").strip()
    if tag:
        return tag.removeprefix("node-v")

    v = _EMBEDDED_VERSION.get("CK_BUILD_COMMIT")
    if v:
        return v[:12]

    try:
        import subprocess

        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


def _get_local_build_number() -> int:
    """Get build number: embedded (frozen) > git timestamp (dev) > 0."""
    bn = _EMBEDDED_VERSION.get("CK_BUILD_NUMBER")
    if bn:
        try:
            return int(bn)
        except ValueError:
            pass

    try:
        import subprocess

        result = subprocess.run(
            ["git", "log", "-1", "--format=%ct"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return int(result.stdout.strip()) if result.returncode == 0 else 0
    except Exception:
        return 0


class NodeAgent:
    """Lightweight agent that connects to the main CorridorKey server."""

    _prewarmed_service = None  # Loaded at startup, used by the first job

    def __init__(self, tray=None):
        self.node_id = config.NODE_ID
        self.name = config.NODE_NAME
        self.main_url = config.MAIN_URL.rstrip("/")
        self.shared_storage = config.SHARED_STORAGE or None
        self.poll_interval = config.POLL_INTERVAL
        self.heartbeat_interval = config.HEARTBEAT_INTERVAL
        # One FileTransfer per job thread: each carries its own job_id, and jobs
        # on different GPUs run concurrently (see the file_transfer property).
        self._transfer_local = threading.local()
        self.tray = tray  # Optional TrayApp instance for status updates

        self._stop = threading.Event()
        self._dismissed = False  # Set when server returns 410 (explicitly removed)
        self._gpu_indices = self._resolve_gpus()
        self._busy_gpus: set[int] = set()  # GPU indices currently processing
        self._job_runs: dict[str, int] = {}  # job id -> thread of its newest run
        self._busy_lock = threading.Lock()
        # Engine guard: one service must not run mixed-engine jobs concurrently.

        if self.tray:
            self.tray.set_server_url(self.main_url)

    @property
    def token_state(self) -> TokenState:
        """The one holder of the current node token, shared by every thread."""
        state = self.__dict__.get("_token_state")
        if state is None:
            state = self.__dict__.setdefault("_token_state", TokenState(config.AUTH_TOKEN, config.STATE_DIR))
        return state

    @property
    def file_transfer(self) -> FileTransfer:
        override = getattr(self, "_transfer_override", None)
        if override is not None:
            return override
        local = self.__dict__.setdefault("_transfer_local", threading.local())
        transfer = getattr(local, "transfer", None)
        if transfer is None:
            transfer = FileTransfer(self.main_url, self.node_id, auth_token=self.token_state.get)
            local.transfer = transfer
        return transfer

    @file_transfer.setter
    def file_transfer(self, value) -> None:
        # Used by tests to inject a fake shared by every thread.
        self._transfer_override = value

    def _resolve_gpus(self) -> list[int]:
        """Determine which GPUs to use based on config."""
        if config.NODE_GPUS == "auto":
            gpus = enumerate_gpus()
            return [g.index for g in gpus] if gpus else [0]
        return [int(x.strip()) for x in config.NODE_GPUS.split(",") if x.strip()]

    def _prewarm(self) -> None:
        """Pre-load the CorridorKey model into VRAM to avoid cold-start delay."""
        logger.info("Pre-warming model into VRAM...")
        os.environ["CUDA_VISIBLE_DEVICES"] = str(self._gpu_indices[0])
        try:
            import time as _time

            t0 = _time.monotonic()
            from backend.service import CorridorKeyService

            svc = CorridorKeyService()
            svc.detect_device()
            # Access the engine to trigger model loading
            logger.info("Pre-warming CorridorKey 2.0")
            engine = svc._get_engine()
            self._model_compiled = getattr(engine, "compiled", False)
            # The first job takes this over. Loading a second copy would run it out of VRAM.
            self._prewarmed_service = svc
            elapsed = _time.monotonic() - t0
            logger.info(f"Model pre-warmed in {elapsed:.1f}s (compiled={self._model_compiled})")
        except Exception as e:
            self._prewarmed_service = None
            self._release_gpu_memory()
            logger.warning(f"Pre-warm failed (will load on first job): {e}")

    @staticmethod
    def _release_gpu_memory() -> None:
        """Free what the last job left behind, so the next one sees the real free VRAM."""
        try:
            import gc

            import torch

            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception as e:
            logger.debug(f"GPU memory cleanup failed: {e}")

    def _host_ip(self) -> str:
        """Best-effort local IP for registration."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    def _api(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = kwargs.pop("headers", {})

        def send(token: str) -> httpx.Response:
            if token:
                headers["Authorization"] = f"Bearer {token}"
            with httpx.Client(timeout=30, headers=headers) as client:
                return getattr(client, method)(f"{self.main_url}{path}", **kwargs)

        token = self.token_state.get()
        response = send(token)
        if response.status_code == 401 and token and self._use_saved_token(token, response.status_code):
            response = send(self.token_state.get())
        return response

    def _use_saved_token(self, refused: str, status: int) -> bool:
        """Switch to a newer token from the state file, or say once why there is none."""
        if self.token_state.reload(refused):
            return True
        if self.__dict__.get("_no_newer_token") != refused:
            self._no_newer_token = refused
            reason = "was already replaced" if status == 409 else "was refused"
            logger.warning(
                f"This node's token {reason} and {self.token_state.path} holds no newer one. "
                "If another copy of this node uses the same token, give each copy its own."
            )
        return False

    def _note_auth(self, source: str, response: httpx.Response) -> None:
        """Say why the server refuses this node, without repeating it on every request."""
        if response.status_code not in (200, 401, 403):
            return
        with self.__dict__.setdefault("_auth_log_lock", threading.Lock()):
            refused = self.__dict__.setdefault("_refused_sources", set())
            logged_at = self.__dict__.get("_refusal_logged_at")
            if response.status_code == 200:
                refused.discard(source)
                if not refused and logged_at is not None:
                    self._refusal_logged_at = None
                    logger.info("The server accepts this node again")
                return
            refused.add(source)
            now = time.monotonic()
            if logged_at is not None and now - logged_at < _REFUSAL_LOG_SECONDS:
                return
            self._refusal_logged_at = now
            try:
                detail = response.json()["detail"]
            except Exception:
                detail = response.text[:200]
            logger.error(f"The server refuses this node ({response.status_code}): {detail}")

    def _register(self, *, restarted: bool = False) -> bool:
        """Register this node with the main server.

        restarted: this process just started, so the server can take back any
        job it still has down as running here.
        """
        gpus_info = enumerate_gpus()
        gpu_slots = []
        for g in gpus_info:
            if g.index in self._gpu_indices:
                gpu_slots.append(
                    {
                        "index": g.index,
                        "name": g.name,
                        "vram_total_gb": g.vram_total_gb,
                        "vram_free_gb": g.vram_free_gb,
                    }
                )

        # Backward-compat: also fill legacy single-GPU fields from first GPU
        first_gpu = gpu_slots[0] if gpu_slots else {}

        payload = {
            "node_id": self.node_id,
            "name": self.name,
            "host": self._host_ip(),
            "gpus": gpu_slots,
            "gpu_name": first_gpu.get("name", ""),
            "vram_total_gb": first_gpu.get("vram_total_gb", 0),
            "vram_free_gb": first_gpu.get("vram_free_gb", 0),
            # opaque_job_files_v1: takes jobs without clip names and uses the job-keyed file routes.
            "capabilities": ["cuda" if gpu_slots else "cpu", "opaque_job_files_v1"],
            "model_compiled": getattr(self, "_model_compiled", False),
            "shared_storage": self.shared_storage,
            "restarted": restarted,
            "accepted_types": [t.strip() for t in config.ACCEPTED_TYPES.split(",") if t.strip()],
            "security": {
                "running_as_root": getattr(os, "getuid", lambda: -1)() == 0,
                "hardened": os.environ.get("CK_NODE_HARDENED", "").strip().lower() in ("true", "1"),
                "uid": getattr(os, "getuid", lambda: -1)(),
                "read_only_fs": not os.access("/", os.W_OK),
                "agent_version": os.environ.get("CK_BUILD_COMMIT", "").strip() or _get_local_version(),
                "build_number": int(os.environ.get("CK_BUILD_NUMBER", "0").strip() or "0") or _get_local_build_number(),
            },
        }

        try:
            r = self._api("post", "/api/nodes/register", json=payload)
            r.raise_for_status()
            data = r.json()
            self.token_state.rotate_after = data.get("token_rotate_after")
            logger.info(f"Registered as '{self.name}' ({self.node_id}) with {len(gpu_slots)} GPU(s)")
            if self.tray:
                self.tray.set_status("idle")
                if gpu_slots:
                    g = gpu_slots[0]
                    self.tray.set_gpu_info(g.get("name", ""), g.get("vram_free_gb", 0))
            # Log any security warnings from the server
            for w in data.get("security_warnings", []):
                logger.warning(f"Server security warning: {w}")
            # Version mismatch warning
            if not data.get("version_match", True):
                server_v = data.get("server_version", "unknown")
                logger.warning(
                    f"Version mismatch: node {payload['security']['agent_version']}, "
                    f"server {server_v}. Consider updating the node."
                )
            return True
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                detail = e.response.json().get("detail", e.response.text)
            except Exception:
                detail = e.response.text
            logger.error(f"Registration failed ({e.response.status_code}): {detail}")
            return False
        except Exception as e:
            logger.error(f"Registration failed: {e}")
            return False

    def _rotate_token_if_due(self) -> None:
        """Replace the node token when the server says it is old enough. Never raises."""
        now = time.time()
        if now < getattr(self, "_next_rotation_check", 0.0):
            return
        self._next_rotation_check = now + _ROTATION_CHECK_SECONDS
        try:
            if not self.token_state.due(now):
                return
            retry = self._rotate_token()
        except Exception as e:
            logger.info(f"Token rotation failed, keeping the current token: {type(e).__name__}")
            retry = True
        failures = getattr(self, "_rotation_failures", 0) + 1 if retry else 0
        self._rotation_failures = failures
        if retry and failures <= _ROTATION_QUICK_RETRIES:
            self._next_rotation_check = now + _ROTATION_RETRY_SECONDS

    def _rotate_token(self) -> bool:
        """Ask for a new token and save it. Returns True if worth retrying soon."""
        problem = self.token_state.persistence_problem()
        if problem:
            # Rotating without somewhere to keep the result would strand the node on restart.
            logger.info(f"Not rotating the node token: {problem}")
            return False
        token = self.token_state.get()
        r = self._api("post", f"/api/nodes/{self.node_id}/rotate-token")
        if r.status_code == 425:
            logger.info("The server says the node token is not due for rotation yet")
            return False
        if r.status_code == 409:
            self._use_saved_token(token, r.status_code)
            return False
        if r.status_code != 200:
            logger.info(f"Token rotation not available ({r.status_code}), keeping the current token")
            return r.status_code >= 500
        data = r.json()
        self.token_state.replace(data["token"], data.get("rotate_after"))
        logger.info(f"Node token rotated; now using {data['token'][:8]}...")
        return False

    def _check_gpu_ready(self, gpu_index: int | None = None) -> bool:
        """Check if a specific GPU is available (not in use by other processes)."""
        idx = self._gpu_indices[0] if gpu_index is None else gpu_index
        available, reason = check_gpu_available(idx)
        if not available:
            logger.debug(f"GPU {idx} not available: {reason}")
        return available

    def _heartbeat(self) -> bool:
        try:
            # Report busy if any GPU is processing (includes download phase)
            with self._busy_lock:
                any_busy = len(self._busy_gpus) > 0
            if any_busy:
                status = "busy"
            else:
                gpu_ready = self._check_gpu_ready()
                status = "online" if gpu_ready else "busy"
            new_logs = log_buffer.get_new_lines()
            cpu = get_cpu_stats()
            r = self._api(
                "post",
                f"/api/nodes/{self.node_id}/heartbeat",
                json={
                    "vram_free_gb": 0,
                    "status": status,
                    "logs": new_logs,
                    "cpu_stats": cpu.to_dict(),
                },
            )
            self._note_auth("heartbeat", r)
            if r.status_code == 410:
                # Node was explicitly removed via UI — shut down gracefully
                logger.warning("Node was removed by an administrator — shutting down")
                self._dismissed = True
                return False
            if r.status_code == 404:
                # Server restarted and lost our registration — re-register
                logger.info("Server lost registration, re-registering...")
                self._register()
                return True
            return r.status_code == 200
        except Exception:
            return False

    def _poll_job(self, gpu_index: int | None = None) -> dict | None:
        """Poll for the next available job. Skips if target GPU is busy."""
        if not self._check_gpu_ready(gpu_index):
            return None
        try:
            params = {"gpu_index": gpu_index} if gpu_index is not None else None
            r = self._api("get", f"/api/nodes/{self.node_id}/next-job", params=params)
            if r.status_code == 404:
                # Not registered — heartbeat will handle re-registration
                return None
            self._note_auth("poll", r)
            r.raise_for_status()
            data = r.json()
            if data.get("reason") == "engine_unavailable":
                logger.info(data.get("message", "Waiting for a compatible inference engine"))
            return data.get("job")
        except Exception as e:
            logger.debug(f"Poll failed: {e}")
            return None

    def _report_progress(
        self,
        job_id: str,
        current: int,
        total: int,
        *,
        phase: str | None = None,
        phase_current: int | None = None,
        phase_total: int | None = None,
    ) -> bool:
        """Report progress. Returns False if the job was cancelled server-side."""
        if getattr(self, "tray", None) and current > 0:
            self.tray.set_progress(job_id, current, total)
        try:
            params: dict[str, str | int] = {"job_id": job_id, "current": current, "total": total}
            if phase is not None:
                params["phase"] = phase
            if phase_current is not None:
                params["phase_current"] = phase_current
            if phase_total is not None:
                params["phase_total"] = phase_total
            r = self._api("post", f"/api/nodes/{self.node_id}/job-progress", params=params)
            if r.status_code == 200:
                data = r.json()
                if data.get("status") == "cancelled":
                    logger.warning(f"Job {job_id} was cancelled by server")
                    return False
        except Exception as e:
            logger.debug("Failed to report progress for job %s: %s", job_id, e)
        # A lost report is not a cancel: keep working.
        return True

    def _is_cancelled(self, job_id: str) -> bool:
        """Quick check if a job was cancelled server-side (reuses progress endpoint)."""
        try:
            params = {"job_id": job_id, "current": 0, "total": 0}
            r = self._api("post", f"/api/nodes/{self.node_id}/job-progress", params=params)
            if r.status_code == 200:
                return r.json().get("status") == "cancelled"
        except Exception:
            pass
        return False

    def _report_warning(self, job_id: str, message: str) -> None:
        try:
            self._api(
                "post",
                f"/api/nodes/{self.node_id}/job-warning",
                json={"job_id": job_id, "message": message},
            )
        except Exception as e:
            logger.debug("Failed to report warning for job %s: %s", job_id, e)

    def _report_result(
        self,
        job_id: str,
        status: str,
        error: str | None = None,
        download_mbps: float = 0.0,
        upload_mbps: float = 0.0,
    ) -> None:
        if self.tray:
            if status == "completed":
                self.tray.job_completed(job_id, 0)
            elif status == "failed":
                self.tray.job_failed(job_id, error or "Unknown error")
            else:
                self.tray.set_status("idle")
        payload: dict = {"job_id": job_id, "status": status, "error_message": error}
        if download_mbps > 0:
            payload["download_mbps"] = round(download_mbps, 2)
        if upload_mbps > 0:
            payload["upload_mbps"] = round(upload_mbps, 2)
        self._send_result(job_id, payload)

    def _send_result(self, job_id: str, payload: dict) -> None:
        """Deliver a job result, riding out a server restart or update. Never raises.

        Runs on the job's own thread, so heartbeats carry on and the GPU stays
        taken until the server has the result.
        """
        deadline = time.monotonic() + _RESULT_RETRY_SECONDS
        delay = 2
        while True:
            # The server may have given this job to another GPU of this node
            # meanwhile. It would take this result as the newer run's.
            if self._job_runs.get(job_id, threading.get_ident()) != threading.get_ident():
                logger.warning(f"Not reporting job {job_id}: this node is running it again")
                return
            try:
                r = self._api("post", f"/api/nodes/{self.node_id}/job-result", json=payload)
            except Exception as e:
                problem = type(e).__name__
            else:
                if r.status_code == 200:
                    logger.info(f"Reported job {job_id} as {payload['status']}")
                    return
                problem = f"HTTP {r.status_code}"
                if r.status_code != 401 and r.status_code < 500:
                    logger.error(f"The server rejected the result of job {job_id} ({problem}); not retrying")
                    return
            if time.monotonic() + delay > deadline or self._stop.is_set():
                break
            logger.warning(f"Could not report job {job_id} ({problem}), retrying in {delay}s")
            if self._stop.wait(delay):
                break
            delay = min(delay * 2, _RESULT_RETRY_MAX_DELAY)
        logger.error(f"Gave up reporting the result of job {job_id} ({problem})")

    def _poll_for_gpus(self, gpu_indices: list[int]) -> tuple[int, dict | None]:
        """Ask for a job for each GPU in turn, stopping at the first one offered.

        The server only offers jobs that fit the GPU asked for, so a small card
        without a suitable job must not keep a bigger one from asking.
        """
        for gpu_index in gpu_indices:
            job_data = self._poll_job(gpu_index)
            if job_data:
                return gpu_index, job_data
        return gpu_indices[0], None

    def _process_job_on_gpu(self, job_data: dict, gpu_index: int) -> None:
        """Process a job on a specific GPU, then release the GPU slot."""
        from backend.errors import JobCancelledError

        from .file_transfer import TransferCancelled

        self._job_runs[job_data["id"]] = threading.get_ident()
        try:
            self._process_job(job_data, gpu_index)
        except TransferCancelled:
            logger.info(f"Job {job_data['id']} cancelled during file transfer")
            self._report_result(job_data["id"], "cancelled")
        except JobCancelledError:
            logger.info(f"Job {job_data['id']} cancelled during processing")
            self._report_result(job_data["id"], "cancelled")
        except Exception as e:
            logger.exception(f"Job processing failed: {e}")
            self._report_result(job_data["id"], "failed", str(e))
        finally:
            # A failed job's traceback keeps its tensors alive until here.
            self._release_gpu_memory()
            with self._busy_lock:
                if self._job_runs.get(job_data["id"]) == threading.get_ident():
                    del self._job_runs[job_data["id"]]
                self._busy_gpus.discard(gpu_index)

    def _verify_output_produced(self, job_type: str, clip_dir: str) -> None:
        """Raise if the expected output directory is empty after a run.

        Catches the "finished successfully but produced no frames" silent-
        failure case (CRKY-189) where torch ops skip on unsupported hardware,
        a lib crashes after emitting a success, or a shard ends up with zero
        input frames. Without this guard those jobs ride the normal completion
        path and show up as "completed 0 frames" in the user's UI.
        """
        if job_type == "inference" or job_type in ("gvm_alpha", "videomama_alpha"):
            # Inference writes at least one of FG/Matte/Comp/Processed. Consider
            # the run successful if any of these has content.
            candidates = [os.path.join(clip_dir, "Output", sub) for sub in ("Processed", "Matte", "FG", "Comp")]
            for d in candidates:
                if os.path.isdir(d) and any(os.path.isfile(os.path.join(d, f)) for f in os.listdir(d)):
                    return
            raise RuntimeError(
                f"Job finished but produced no output frames in any of "
                f"Output/{{FG,Matte,Comp,Processed}} under '{clip_dir}'. "
                "Likely a silent failure in the inference path."
            )
        return  # unknown job_type, skip the check

    def _process_job(self, job_data: dict, gpu_index: int = 0) -> None:
        """Process a job -- run inference using a GPU subprocess or in-process."""
        from .file_transfer import TransferStats

        job_id = job_data["id"]
        use_shared = job_data.get("use_shared_storage", False)
        # A server that knows this agent's capability sends no clip name; the
        # job id then names every local folder, log line and message. Older
        # servers still send the name and only have the clip-name routes.
        opaque = "clip_name" not in job_data
        if opaque:
            job_data = {**job_data, "clip_name": job_id, "opaque": True}
        clip_name = job_data["clip_name"]

        logger.info(f"Processing job {job_id}: {job_data['job_type']} for '{clip_name}' on GPU {gpu_index}")

        # Set job context for org-scoped file resolution (survives server restarts)
        if opaque:
            self.file_transfer.set_job_id(job_id, job_routes=True)
        else:
            self.file_transfer.set_job_id(job_id)

        dl_stats = TransferStats()
        ul_stats = TransferStats()

        clips_dir = None
        alias_dir = None
        try:
            if use_shared and opaque:
                alias_dir = clips_dir = self._alias_shared_clip(job_data.get("shared_clip_root"), job_id)
            elif use_shared:
                clips_dir = str(Path(job_data.get("shared_clip_root", "")).parent)
            else:
                clips_dir, dl_stats = self._download_job_files(job_data)
                if dl_stats.mbps > 0:
                    logger.info(f"Download complete: {dl_stats.mbps:.1f} MB/s")
                if job_data.get("params", {}).get("frame_range"):
                    job_data = {**job_data, "params": {**job_data["params"], "_frame_range_subset": True}}

            if len(self._gpu_indices) == 1:
                self._run_single_gpu(job_data, clips_dir)
            else:
                self._run_subprocess_gpu(job_data, clips_dir, gpu_index)

            clip_output_dir = os.path.join(clips_dir, clip_name)
            self._verify_output_produced(job_data.get("job_type", ""), clip_output_dir)
            if self._is_cancelled(job_id):
                logger.info(f"Job {job_id} cancelled before upload -- skipping result upload")
                self._report_result(job_id, "cancelled", download_mbps=dl_stats.mbps)
                return

            if not use_shared and clips_dir:
                out_cfg = job_data.get("params", {}).get("output_config", {})
                enabled_outputs = [
                    k
                    for k, enabled in [
                        ("fg", out_cfg.get("fg_enabled", False)),
                        ("matte", out_cfg.get("matte_enabled", False)),
                        ("comp", out_cfg.get("comp_enabled", True)),
                        ("processed", out_cfg.get("processed_enabled", True)),
                    ]
                    if enabled
                ] or None
                ul_stats = self._upload_results(
                    clip_name,
                    clips_dir,
                    job_type=job_data.get("job_type", ""),
                    job_id=job_id,
                    enabled_outputs=enabled_outputs,
                )
                if ul_stats.mbps > 0:
                    logger.info(f"Upload complete: {ul_stats.mbps:.1f} MB/s")

            self._report_result(job_id, "completed", download_mbps=dl_stats.mbps, upload_mbps=ul_stats.mbps)
        finally:
            if not use_shared and clips_dir:
                self._cleanup_temp(clips_dir)
            if alias_dir:
                # Removes the link only; rmtree never follows it into shared storage.
                self._cleanup_temp(alias_dir)

    def _alias_shared_clip(self, clip_root: str | None, job_id: str) -> str:
        """Link a shared-storage clip folder under the job id and return the link's parent.

        The folder path carries the clip name, so rendering goes through the
        link to keep that name out of logs and messages. Errors here must not
        echo the path either.
        """
        if not clip_root or not os.path.isdir(clip_root):
            raise RuntimeError(f"Shared clip folder for job {job_id} is not reachable from this node")
        alias_dir = tempfile.mkdtemp(prefix=f"ck-node-{job_id}-", dir=config.TEMP_DIR or None)
        link = os.path.join(alias_dir, job_id)
        try:
            try:
                os.symlink(clip_root, link, target_is_directory=True)
            except OSError:
                if os.name != "nt":
                    raise
                # Windows without the symlink privilege: a junction needs none.
                import _winapi

                _winapi.CreateJunction(os.path.abspath(clip_root), link)
        except OSError:
            shutil.rmtree(alias_dir, ignore_errors=True)
            raise RuntimeError(
                f"Could not create a folder link for job {job_id}. On Windows, shared storage must be a "
                "local or mapped NTFS path, or enable Developer Mode to allow symbolic links."
            ) from None
        return alias_dir

    def _download_job_files(self, job_data: dict) -> tuple:
        """Download input files for a job. Returns (clips_dir, TransferStats).

        Downloads multiple passes in parallel to reduce transfer time.
        """
        from .file_transfer import TransferStats

        clip_name = job_data["clip_name"]
        job_type = job_data["job_type"]
        params = job_data.get("params", {})

        # Only download frames within the shard's range
        frame_range = params.get("frame_range")
        fr = tuple(frame_range) if frame_range else None

        # Use configured temp dir (tmpfs in hardened mode) or system default
        from . import config

        temp_root = config.TEMP_DIR or None
        base_dir = tempfile.mkdtemp(prefix=f"ck-node-{clip_name}-", dir=temp_root)
        clip_dir = os.path.join(base_dir, clip_name)

        # Build list of passes to download
        passes: list[tuple[str, tuple[int, int] | None]] = []
        if job_type == "inference":
            # AlphaHint is clip-scoped: transfer all hint files so a single image
            # remains available for non-zero frame ranges and sequences are complete.
            passes = [("input", fr), ("alpha", None)]
        elif job_type == "gvm_alpha":
            passes = [("input", fr)]
        elif job_type == "videomama_alpha":
            passes = [("input", None), ("mask", None)]

        job_id = job_data["id"]

        max_input_bytes = int(os.environ.get("CK_MAX_NODE_INPUT_BYTES", str(10 * 1024**3)))
        total_bytes = 0
        last_report = time.monotonic()
        last_reported_bytes = 0
        last_cancel_check = 0.0
        cancelled = False
        t0 = time.monotonic()

        def cancel_fn() -> bool:
            nonlocal cancelled, last_cancel_check
            if cancelled:
                return True
            if not job_id:
                return False
            now = time.monotonic()
            if last_cancel_check and now - last_cancel_check < 0.5:
                return False
            last_cancel_check = now
            if self._is_cancelled(job_id):
                cancelled = True
            return cancelled

        def on_download_progress(pass_current: int, pass_total: int) -> None:
            nonlocal last_report, last_reported_bytes, last_cancel_check, cancelled
            if not job_id or pass_current <= 0:
                return
            raw_current = total_bytes + pass_current
            phase_total = (total_bytes + pass_total) if pass_total > 0 else 0
            phase_current = min(raw_current, phase_total) if phase_total > 0 else raw_current
            last_reported_bytes = max(last_reported_bytes, raw_current)
            now = time.monotonic()
            last_report = now
            last_cancel_check = now
            if (
                self._report_progress(
                    job_id,
                    0,
                    0,
                    phase="downloading",
                    phase_current=phase_current,
                    phase_total=phase_total,
                )
                is False
            ):
                cancelled = True

        if job_id:
            self._report_progress(
                job_id,
                0,
                0,
                phase="downloading",
                phase_current=0,
                phase_total=0,
            )
        try:
            for i, (pass_name, pass_fr) in enumerate(passes):
                remaining = max_input_bytes - total_bytes
                if remaining < 0:
                    raise RuntimeError(
                        f"Job input transfer including alpha hints exceeds limit ({max_input_bytes} bytes)"
                    )
                _count, stats = self.file_transfer.download_pass(
                    clip_name,
                    pass_name,
                    clip_dir,
                    frame_range=pass_fr,
                    is_cancelled=cancel_fn,
                    max_bytes=remaining,
                    on_progress=on_download_progress if job_id else None,
                )
                total_bytes += stats.bytes_transferred
                if total_bytes > max_input_bytes:
                    raise RuntimeError(
                        f"Job input transfer including alpha hints exceeds limit ({max_input_bytes} bytes)"
                    )
                if job_id and total_bytes > 0 and total_bytes > last_reported_bytes:
                    now = time.monotonic()
                    if now - last_report >= 0.5 or i == len(passes) - 1:
                        if (
                            self._report_progress(
                                job_id,
                                0,
                                0,
                                phase="downloading",
                                phase_current=total_bytes,
                                phase_total=0,
                            )
                            is False
                        ):
                            cancelled = True
                        last_reported_bytes = total_bytes
                        last_report = now
                        last_cancel_check = now
        except Exception:
            shutil.rmtree(base_dir, ignore_errors=True)
            raise
        combined = TransferStats(bytes_transferred=total_bytes, elapsed_seconds=time.monotonic() - t0)
        return base_dir, combined

    def _upload_results(
        self,
        clip_name: str,
        clips_dir: str,
        job_type: str = "",
        job_id: str = "",
        enabled_outputs: list[str] | None = None,
    ):
        """Upload output files back to the main machine. Checks cancellation between passes."""
        from .file_transfer import TransferStats, list_upload_files

        clip_dir = os.path.join(clips_dir, clip_name)

        # Inference outputs -- only upload enabled passes
        all_passes = {
            "fg": os.path.join(clip_dir, "Output", "FG"),
            "matte": os.path.join(clip_dir, "Output", "Matte"),
            "comp": os.path.join(clip_dir, "Output", "Comp"),
            "processed": os.path.join(clip_dir, "Output", "Processed"),
        }

        if enabled_outputs:
            output_map = {k: v for k, v in all_passes.items() if k in enabled_outputs}
            skipped = [k for k in all_passes if k not in enabled_outputs]
            if skipped:
                logger.info(f"Skipping disabled output passes: {', '.join(skipped)}")
        else:
            # Default: skip comp for remote nodes (server generates previews on demand)
            output_map = {k: v for k, v in all_passes.items() if k != "comp"}
            logger.info("Skipping comp pass upload (server generates previews on demand)")

        # Only upload alpha hints for jobs that generate them (GVM/VideoMaMa)
        cancel_fn = (lambda: self._is_cancelled(job_id)) if job_id else None

        total_raw_bytes = 0
        for dir_path in output_map.values():
            for fname in list_upload_files(dir_path):
                total_raw_bytes += os.path.getsize(os.path.join(dir_path, fname))

        uploaded_bytes = 0
        on_upload_progress = None
        if job_id and total_raw_bytes > 0:
            self._report_progress(
                job_id,
                0,
                0,
                phase="uploading",
                phase_current=0,
                phase_total=total_raw_bytes,
            )

            def on_upload_progress(delta_bytes: int) -> None:
                nonlocal uploaded_bytes
                if delta_bytes <= 0:
                    return
                uploaded_bytes = min(total_raw_bytes, uploaded_bytes + delta_bytes)
                self._report_progress(
                    job_id,
                    0,
                    0,
                    phase="uploading",
                    phase_current=uploaded_bytes,
                    phase_total=total_raw_bytes,
                )

        total_bytes = 0
        total_elapsed = 0.0
        for pass_name, dir_path in output_map.items():
            if os.path.isdir(dir_path):
                _count, stats = self.file_transfer.upload_directory(
                    clip_name,
                    pass_name,
                    dir_path,
                    is_cancelled=cancel_fn,
                    on_progress=on_upload_progress,
                )
                total_bytes += stats.bytes_transferred
                total_elapsed += stats.elapsed_seconds

        return TransferStats(bytes_transferred=total_bytes, elapsed_seconds=total_elapsed)

    def _cleanup_temp(self, clips_dir: str) -> None:
        """Remove temp directory after upload. Only deletes dirs we created."""
        from . import config

        allowed_roots = [tempfile.gettempdir()]
        if config.TEMP_DIR:
            allowed_roots.append(config.TEMP_DIR)
        if not any(clips_dir.startswith(r) for r in allowed_roots):
            return  # safety: don't delete non-temp paths
        try:
            shutil.rmtree(clips_dir)
            logger.debug(f"Cleaned up temp dir: {clips_dir}")
        except Exception as e:
            logger.warning(f"Failed to clean temp dir {clips_dir}: {e}")

    def _run_single_gpu(self, job_data: dict, clips_dir: str) -> None:
        """Run job in-process on a single GPU."""
        job_id = job_data["id"]

        # Set CUDA_VISIBLE_DEVICES for this process
        os.environ["CUDA_VISIBLE_DEVICES"] = str(self._gpu_indices[0])

        from backend.errors import JobCancelledError
        from backend.job_queue import GPUJob, JobType
        from backend.service import CorridorKeyService, InferenceParams, OutputConfig

        service, self._prewarmed_service = self._prewarmed_service, None
        if service is None:
            service = CorridorKeyService()
            service.detect_device()

        job_type = JobType(job_data["job_type"])
        clip_name = job_data["clip_name"]
        params = job_data.get("params", {})

        from web.shared.gpu_subprocess import find_job_clip

        clip = find_job_clip(service, clips_dir, clip_name, job_data.get("opaque", False))
        if clip is None:
            # Raise so _process_job_on_gpu catches it and reports failed.
            # Reporting failed inline and returning normally would fall
            # through to _process_job's upload + "completed" path and
            # clobber the failed state with a bogus "completed 0 frames".
            raise RuntimeError(f"Clip '{clip_name}' not found in {clips_dir}")

        job = GPUJob(job_type=job_type, clip_name=clip_name, params=params)
        job.id = job_id

        phase_state: dict[str, str | int | None] = {
            "phase": None,
            "phase_current": None,
            "phase_total": None,
        }
        frame_state = {"current": 0, "total": 0}

        def on_progress(cn: str, current: int, total: int) -> None:
            frame_state["current"] = current
            frame_state["total"] = total
            if not self._report_progress(
                job_id,
                current,
                total,
                phase=phase_state["phase"] if isinstance(phase_state["phase"], str) else None,
                phase_current=(phase_state["phase_current"] if isinstance(phase_state["phase_current"], int) else None),
                phase_total=phase_state["phase_total"] if isinstance(phase_state["phase_total"], int) else None,
            ):
                # Server cancelled this job — request_cancel sets
                # _cancel_requested which service.py checks per-frame
                job.request_cancel()

        def on_phase_progress(cn: str, phase: str, current: int, total: int) -> None:
            phase_state["phase"] = phase
            phase_state["phase_current"] = current
            phase_state["phase_total"] = total
            if phase == "keying":
                # on_progress fires immediately after with the frame count.
                return
            if not self._report_progress(
                job_id,
                frame_state["current"],
                frame_state["total"],
                phase=phase,
                phase_current=current,
                phase_total=total,
            ):
                job.request_cancel()

        def on_warning(message: str) -> None:
            logger.warning(f"Job {job_id}: {message}")
            self._report_warning(job_id, message)

        try:
            if job_type == JobType.INFERENCE:
                inf_params = InferenceParams.from_dict(params.get("inference_params", {}))
                output_config = OutputConfig.from_dict(params.get("output_config", {}))
                frame_range = params.get("frame_range")
                service.run_inference(
                    clip,
                    inf_params,
                    job=job,
                    on_progress=on_progress,
                    on_phase_progress=on_phase_progress,
                    on_warning=on_warning,
                    output_config=output_config,
                    frame_range=tuple(frame_range) if frame_range else None,
                )
            elif job_type == JobType.GVM_ALPHA:
                gvm_frame_range = params.get("frame_range")
                inf_params = InferenceParams.from_dict(params.get("inference_params", {}))
                if job_data.get("engine"):
                    inf_params.engine = job_data["engine"]
                service.run_gvm(
                    clip,
                    job=job,
                    on_progress=on_progress,
                    on_warning=on_warning,
                    frame_range=tuple(gvm_frame_range) if gvm_frame_range else None,
                    params=inf_params,
                    output_config=OutputConfig.from_dict(params.get("output_config", {})),
                )
            elif job_type == JobType.VIDEOMAMA_ALPHA:
                chunk_size = params.get("chunk_size", 50)
                inf_params = InferenceParams.from_dict(params.get("inference_params", {}))
                if job_data.get("engine"):
                    inf_params.engine = job_data["engine"]
                service.run_videomama(
                    clip,
                    job=job,
                    on_progress=on_progress,
                    on_warning=on_warning,
                    chunk_size=chunk_size,
                    params=inf_params,
                    output_config=OutputConfig.from_dict(params.get("output_config", {})),
                )

            # Don't report completed here — _process_job reports after upload
        except JobCancelledError:
            raise  # not a failure; _process_job_on_gpu reports it
        except Exception:
            # Log with job context then re-raise so _process_job_on_gpu
            # catches it and reports failed. Reporting "failed" inline
            # and falling through would let _process_job overwrite the
            # failed state with "completed" after running the upload
            # step on zero output — the exact "COMPLETED 0 frames 0 fps"
            # bug users saw when GVM crashed on PyInstaller metadata
            # lookups like "No package metadata was found for imageio".
            logger.exception(f"Job {job_id} failed during GPU execution")
            raise
        finally:
            service.unload_engines()

    def _run_subprocess_gpu(self, job_data: dict, clips_dir: str, gpu_index: int) -> None:
        """Run job in a subprocess on a specific GPU."""
        from backend.errors import JobCancelledError
        from web.shared.gpu_subprocess import gpu_worker_main

        task_queue = _mp.Queue()
        result_queue = _mp.Queue()

        proc = _mp.Process(target=gpu_worker_main, args=(gpu_index, task_queue, result_queue), daemon=True)
        proc.start()

        job_id = job_data["id"]
        failure: str | None = None
        cancelled = False

        try:
            # Wait for ready
            msg = result_queue.get(timeout=60)
            if msg.get("status") != "ready":
                failure = "GPU worker failed to start"
            else:
                # Send the job (already a dict, just need to wrap it)
                task_queue.put({"action": "run", "job": job_data, "clips_dir": clips_dir})

                while True:
                    try:
                        msg = result_queue.get(timeout=600)
                    except Exception:
                        failure = "Timed out waiting for GPU worker"
                        break

                    status = msg.get("status")
                    if status == "progress":
                        if not self._report_progress(job_id, msg.get("current", 0), msg.get("total", 0)):
                            cancelled = True
                            break
                    elif status == "warning":
                        self._report_warning(job_id, msg.get("message", ""))
                    elif status == "completed":
                        # Don't report completed here — _process_job reports after upload
                        break
                    elif status == "failed":
                        failure = msg.get("error", "Unknown error")
                        break
        finally:
            if cancelled:
                proc.terminate()  # it only reads "stop" between jobs
            else:
                task_queue.put({"action": "stop"})
            proc.join(timeout=10)
            if proc.is_alive():
                proc.terminate()

        if cancelled:
            raise JobCancelledError(job_data["clip_name"])
        if failure is not None:
            # Raise so _process_job_on_gpu catches it and reports failed.
            # Reporting inline here and returning normally would fall
            # through to _process_job's upload + "completed" path and
            # clobber the failure with "completed 0 frames".
            raise RuntimeError(failure)

    def _check_gpu_compatibility(self) -> bool:
        """Verify selected GPUs meet the minimum compute capability for this torch build.

        If any selected GPU is incompatible, log a clear error and return False.
        The caller should exit instead of proceeding to register — otherwise the
        node would accept jobs it can't run, silently fail them, and keep polling.
        """
        gpus = enumerate_gpus()
        selected = [g for g in gpus if g.index in self._gpu_indices]
        if not selected:
            # No GPUs detected or selected — fall through to normal flow,
            # torch / CPU-only mode will handle it.
            return True
        incompatible: list[str] = []
        for g in selected:
            ok, reason = check_gpu_torch_compat(g)
            if not ok:
                incompatible.append(reason)
        if incompatible:
            logger.error("Node GPU hardware is incompatible with this node build:")
            for msg in incompatible:
                logger.error(f"  - {msg}")
            logger.error(
                "See https://corridorkey.cloud/nodes/setup for supported hardware. "
                "The agent will exit instead of accepting jobs it cannot run."
            )
            return False
        return True

    def run(self) -> None:
        """Main loop — sync weights, register, then poll for jobs."""
        logger.info(f"CorridorKey Node Agent starting: {self.name} ({self.node_id})")
        logger.info(f"Main server: {self.main_url}")
        logger.info(f"GPUs: {self._gpu_indices}")
        if self.shared_storage:
            logger.info(f"Shared storage: {self.shared_storage}")

        # Hard gate: refuse to run if selected GPUs are below the torch build's
        # minimum compute capability. Without this the node accepts jobs and
        # silently fails them on every kernel launch (CRKY-188).
        if not self._check_gpu_compatibility():
            if self.tray:
                self.tray.set_status("error")
            return

        # Sync weights from main server before doing anything else
        logger.info("Checking model weights...")
        try:
            sync_weights(self.main_url)
        except Exception as e:
            logger.warning(f"Weight sync failed (will try to proceed): {e}")

        # Pre-warm model into VRAM. With several GPUs, jobs run in subprocesses that load their
        # own model, so a copy in this process would only take up memory.
        if config.PREWARM and len(self._gpu_indices) == 1:
            self._prewarm()

        # Register (retry until success)
        while not self._stop.is_set():
            if self._register(restarted=True):
                break
            logger.info(f"Retrying registration in {self.heartbeat_interval}s...")
            self._stop.wait(self.heartbeat_interval)

        if not self._stop.is_set():
            self._rotate_token_if_due()

        # Start heartbeat thread
        hb_thread = threading.Thread(target=self._heartbeat_loop, daemon=True, name="heartbeat")
        hb_thread.start()

        # Poll loop with backoff: start fast, slow down when idle, reset on job found
        _idle_polls = 0
        _MAX_IDLE_INTERVAL = 10.0  # max seconds between polls when idle
        logger.info(f"Polling for jobs... ({len(self._gpu_indices)} GPU(s) available)")
        while not self._stop.is_set() and not self._dismissed:
            # Tray pause — skip polling but keep heartbeat alive
            if self.tray and self.tray.paused:
                self._stop.wait(self.poll_interval)
                continue

            # Check if we have an idle GPU
            with self._busy_lock:
                idle_gpus = [g for g in self._gpu_indices if g not in self._busy_gpus]

            if not idle_gpus:
                self._stop.wait(self.poll_interval)
                continue

            ready_gpus = [g for g in idle_gpus if self._check_gpu_ready(g)]
            if not ready_gpus:
                self._stop.wait(self.poll_interval)
                continue

            gpu_index, job_data = self._poll_for_gpus(ready_gpus)
            if job_data:
                _idle_polls = 0  # reset backoff
                with self._busy_lock:
                    self._busy_gpus.add(gpu_index)
                # Process in a thread so we can accept more jobs on other GPUs
                t = threading.Thread(
                    target=self._process_job_on_gpu,
                    args=(job_data, gpu_index),
                    daemon=True,
                    name=f"gpu-job-{gpu_index}",
                )
                t.start()
            else:
                _idle_polls += 1
                # Backoff: 2s → 4s → 6s → 8s → 10s (cap)
                wait = min(self.poll_interval * _idle_polls, _MAX_IDLE_INTERVAL)
                self._stop.wait(wait)

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set() and not self._dismissed:
            self._stop.wait(self.heartbeat_interval)
            if not self._stop.is_set() and not self._dismissed:
                self._heartbeat()
                self._rotate_token_if_due()

    def stop(self) -> None:
        self._stop.set()
        # Don't unregister — let the heartbeat timeout mark us offline.
        # The user can manually remove the node from the UI if desired.
        logger.info("Node agent stopped")
