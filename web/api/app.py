"""FastAPI application factory with lifespan management."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipResponder
from starlette.types import Message, Receive, Scope, Send

from backend.job_queue import GPUJob, JobStatus, JobType
from backend.project import projects_root

from . import media_sandbox, shutdown
from .cache_headers import APICacheControlMiddleware, install_api_error_cache_control
from .database import get_storage
from .deps import get_service, get_state
from .distributed import LockTimeout, LockUnavailable, SharedLock, api_replicas
from .legacy_state_import import check_no_legacy_state
from .metrics import router as metrics_router
from .reaper import start_reaper
from .replica_liveness import delete_heartbeat, start_heartbeat
from .routes import (
    admin,
    admin_users,
    auth,
    clips,
    jobs,
    nodes,
    nodes_mgmt,
    orgs,
    presets,
    preview,
    projects,
    system,
    upload,
)
from .status import router as status_router
from .worker import start_worker
from .ws import manager, websocket_endpoint

logger = logging.getLogger(__name__)

_NO_GZIP_CONTENT_TYPES = ("text/event-stream", "image/", "video/", "audio/", "application/zip")


class _MediaAwareGZipResponder(GZipResponder):
    """Skip gzip for already-compressed media and ZIP responses."""

    async def send_with_compression(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            ct = Headers(raw=message["headers"]).get("content-type", "").lower()
            await super().send_with_compression(message)
            if ct.startswith(_NO_GZIP_CONTENT_TYPES):
                self.content_type_is_excluded = True
            return
        await super().send_with_compression(message)


class _MediaAwareGZipMiddleware(GZipMiddleware):
    """Apply gzip only to compressible responses."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and "gzip" in Headers(scope=scope).get("Accept-Encoding", ""):
            responder = _MediaAwareGZipResponder(self.app, self.minimum_size, compresslevel=self.compresslevel)
            await responder(scope, receive, send)
            return
        await self.app(scope, receive, send)


_app_start_time = 0.0


_LOCALHOST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _is_production() -> bool:
    return os.environ.get("CK_ENVIRONMENT", "development").strip().lower() in ("production", "prod")


def _is_localhost_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOCALHOST_HOSTS


def _resolve_cors_origins() -> list[str]:
    """Build the CORS allow_origins list from environment.

    Precedence:
      1. CK_CORS_ORIGINS (comma-separated) overrides everything else.
      2. Otherwise derive from CK_SITE_URL / SITE_URL. Localhost origins
         (http://localhost:3000 and http://127.0.0.1:3000) are added only
         outside production (CK_ENVIRONMENT) or when the site URL itself is
         localhost.
      3. If CKWEB_FILE_BASE is set, its origin is appended (https:// assumed
         when it is a bare hostname) so cross-origin file-transfer preflights
         to the split host succeed.

    Empty and duplicate entries are dropped; order is preserved.
    """
    raw = os.environ.get("CK_CORS_ORIGINS", "").strip()
    if raw:
        candidates = [o.strip() for o in raw.split(",") if o.strip()]
    else:
        site_url = (
            os.environ.get("CK_SITE_URL", "").strip()
            or os.environ.get("SITE_URL", "").strip()
            or "https://corridorkey.cloud"
        ).rstrip("/")
        candidates = [site_url]
        if not _is_production() or _is_localhost_url(site_url):
            candidates.extend(("http://localhost:3000", "http://127.0.0.1:3000"))

    file_base = os.environ.get("CKWEB_FILE_BASE", "").strip().rstrip("/")
    if file_base:
        file_origin = file_base if "://" in file_base else f"https://{file_base}"
        candidates.append(file_origin)

    seen: set[str] = set()
    result: list[str] = []
    for o in candidates:
        if o and o not in seen:
            seen.add(o)
            result.append(o)
    return result


def _add_cors(app: FastAPI) -> None:
    """Allow the configured origins. "*" never comes with credentials."""
    from fastapi.middleware.cors import CORSMiddleware

    origins = _resolve_cors_origins()
    if not origins:
        return
    any_origin = "*" in origins
    if any_origin:
        logger.warning(
            "CK_CORS_ORIGINS contains *: cookies are not accepted from other origins, so previews on a "
            "separate file host won't load. List the allowed origins instead."
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if any_origin else origins,
        allow_methods=["*"],
        allow_headers=["*"],
        # With credentials, "*" would let any site on a shared domain read a signed-in user's data.
        allow_credentials=not any_origin,
    )


def _save_history_snapshot(queue) -> None:
    """Serialize and persist the job history."""
    history = queue.history_snapshot
    get_storage().save_job_history(
        [
            {
                "id": j.id,
                "job_type": j.job_type.value,
                "clip_name": j.clip_name,
                "status": j.status.value,
                "error_message": j.error_message,
                "claimed_by": j.claimed_by,
                "current_frame": j.current_frame,
                "total_frames": j.total_frames,
                "billable_frames": j.billable_frames,
                "started_at": j.started_at,
                "completed_at": j.completed_at,
                "submitted_by": j.submitted_by,
                "org_id": j.org_id,
            }
            for j in history
        ]
    )


# Resolve clips directory from env or default to Projects/
CLIPS_DIR = os.environ.get("CK_CLIPS_DIR", "").strip()


def _resolve_clips_dir() -> str:
    if CLIPS_DIR:
        return os.path.abspath(CLIPS_DIR)
    return projects_root()


def _check_replica_config() -> None:
    """Refuse to run several replicas without the shared state they need."""
    replicas = api_replicas()
    if replicas > 1:
        from .redis_client import get_redis, is_redis_configured

        if not is_redis_configured():
            raise RuntimeError(
                f"CK_API_REPLICAS is {replicas} but CK_REDIS_URL is not set. "
                "Multiple API replicas need Redis to share locks and limits."
            )
        get_redis()  # fail now if Redis is unreachable


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: detect device, start worker. Shutdown: stop worker."""
    import time as _time

    from .email import validate_startup_config

    validate_startup_config()
    shutdown.reset()

    global _app_start_time
    _app_start_time = _time.time()
    clips_dir = _resolve_clips_dir()
    os.makedirs(clips_dir, exist_ok=True)

    clips.set_clips_dir(clips_dir)
    preview.set_clips_dir(clips_dir)

    # Run database migrations if Postgres is configured (CRKY-49)
    from .migrate import run_migrations

    app.state.migration_error = None
    migration_configured = bool((os.environ.get("CK_MIGRATION_URL") or os.environ.get("CK_DATABASE_URL", "")).strip())
    migrated = True
    if migration_configured:
        # Replicas start together; Alembic must not run twice at once.
        with SharedLock("migrations", timeout=600):
            migrated = run_migrations()
    if not migrated:
        app.state.migration_error = "Database migrations failed; see the log above, and check CK_MIGRATION_URL."
        logger.error(app.state.migration_error)

    # Postgres is required: raises here, at startup, when it is not available.
    get_storage()
    # The JSON storage backend is gone; unmigrated state must be imported by hand first.
    check_no_legacy_state(clips_dir)

    # Set base clips dir for org isolation (CRKY-10)
    from .clip_retention import ensure_clips_root_id
    from .org_isolation import set_base_clips_dir

    set_base_clips_dir(clips_dir)
    try:
        ensure_clips_root_id(clips_dir)
    except OSError:
        logger.warning("Could not initialize clips root marker in %s", clips_dir, exc_info=True)

    # Restore persisted settings before starting workers
    from .worker import restore_settings

    restore_settings()

    # Decode user and node media only in the sandbox.
    media_sandbox.install()

    service = get_service()
    device = service.detect_device()
    logger.info(f"Device: {device}, Clips dir: {clips_dir}")

    loop = asyncio.get_running_loop()
    manager.set_loop(loop)

    # Start Redis pub/sub subscriber for cross-instance WS fan-out (CRKY-105 Phase 3)
    from .redis_pubsub import start_subscriber, stop_subscriber

    await start_subscriber()

    state = get_state()
    queue = state.jobs

    # Restore job history from storage
    saved_history = get_storage().load_job_history()
    if saved_history:
        restored: list[GPUJob] = []
        for jd in saved_history:
            job = GPUJob(
                job_type=JobType(jd["job_type"]),
                clip_name=jd["clip_name"],
                params=jd.get("params", {}),
            )
            job.id = jd["id"]
            job.status = JobStatus(jd["status"])
            job.error_message = jd.get("error_message")
            job.claimed_by = jd.get("claimed_by")
            job.current_frame = jd.get("current_frame", 0)
            job.total_frames = jd.get("total_frames", 0)
            raw_billable = jd.get("billable_frames")
            job.billable_frames = None if raw_billable is None else max(0, int(raw_billable))
            job.started_at = jd.get("started_at", 0)
            job.completed_at = jd.get("completed_at", 0)
            job.submitted_by = jd.get("submitted_by")
            job.org_id = jd.get("org_id")
            job.min_vram_gb = float(jd.get("min_vram_gb", 0) or 0)
            restored.append(job)
        queue.restore_history(restored)
        logger.info(f"Restored {len(saved_history)} jobs from history")

    # Save history and fire webhooks on job completion. Charging happens where
    # the finished job object is known (worker.py / routes/nodes.py / reaper.py).
    def _persist_history(_clip_name: str) -> None:
        try:
            _save_history_snapshot(queue)
        except Exception:
            logger.warning("Failed to save job history snapshot", exc_info=True)
        # Fire webhook (CRKY-31)
        try:
            history = queue.history_snapshot
            if history:
                job = history[-1]
                if job.org_id:
                    from .webhooks import fire_event

                    fire_event(
                        "job_completed",
                        job.org_id,
                        {
                            "job_id": job.id,
                            "clip_name": job.clip_name,
                            "job_type": job.job_type.value,
                            "frames": job.total_frames,
                        },
                    )
        except Exception:
            pass

    def _persist_history_err(_clip_name: str, _error: str) -> None:
        try:
            _save_history_snapshot(queue)
        except Exception:
            logger.warning("Failed to save job history snapshot", exc_info=True)
        # Fire webhook for failure (CRKY-31)
        try:
            history = queue.history_snapshot
            if history:
                job = history[-1]
                if job.org_id:
                    from .webhooks import fire_event

                    fire_event(
                        "job_failed",
                        job.org_id,
                        {
                            "job_id": job.id,
                            "clip_name": job.clip_name,
                            "job_type": job.job_type.value,
                            "error": _error,
                        },
                    )
        except Exception:
            pass

    queue.on_completion = _persist_history
    queue.on_error = _persist_history_err

    stop_event = threading.Event()
    heartbeat_thread = start_heartbeat(stop_event)
    worker_thread, stop_event = start_worker(service, queue, clips_dir, stop_event=stop_event)
    reaper_thread = start_reaper(queue, state.nodes, stop_event)

    # One-shot heal for approved users who lost their personal org
    # (manual prune, earlier dedup pass, etc). Idempotent, cheap.
    try:
        from .orgs import heal_missing_personal_orgs

        # One replica is enough; two at once could create duplicate orgs.
        heal_lock = SharedLock("heal-personal-orgs")
        if heal_lock.acquire(blocking=False):
            try:
                heal_missing_personal_orgs()
            finally:
                heal_lock.release()
    except Exception:
        logger.warning("Personal org heal failed on startup", exc_info=True)

    # Start clip retention cleanup daemon (CRKY-115)
    from .clip_retention import start_cleanup

    start_cleanup(clips_dir, stop_event)

    # Start monthly credit grant daemon (CRKY-185)
    from .credit_scheduler import start_grant_scheduler

    start_grant_scheduler(stop_event)

    app.state.clips_dir = clips_dir
    app.state.worker_thread = worker_thread
    app.state.reaper_thread = reaper_thread
    app.state.stop_event = stop_event

    # Start status page sampler (CRKY-51)
    from .status import start_status_sampler

    start_status_sampler(interval=60)

    yield

    # serve.py has already drained and closed sockets; this covers plain uvicorn.
    shutdown.start_draining()
    await manager.close_all()

    # Stop status sampler
    from .status import stop_status_sampler

    stop_status_sampler()

    await stop_subscriber()

    stop_event.set()
    worker_thread.join(timeout=5)
    reaper_thread.join(timeout=5)
    if heartbeat_thread is not None:
        heartbeat_thread.join(timeout=2)
    delete_heartbeat()
    logger.info("Worker and reaper threads joined")
    media_sandbox.uninstall()


def create_app(*, mtls_enabled: bool | None = None, tls_port: int | None = None) -> FastAPI:
    """Application factory — call with uvicorn --factory."""
    # Structured logging (CRKY-50): JSON or text based on CK_LOG_FORMAT
    from .logging_config import configure_logging

    configure_logging()

    # Initialize Sentry error monitoring (no-op if CK_SENTRY_DSN not set)
    from .sentry_setup import init_sentry

    init_sentry()

    # OpenAPI documentation configuration (CRKY-32)
    from .openapi_config import API_DESCRIPTION, API_VERSION, DOCS_PUBLIC, TAG_METADATA

    app = FastAPI(
        title="CorridorKey API",
        version=API_VERSION,
        description=API_DESCRIPTION,
        openapi_tags=TAG_METADATA,
        docs_url="/docs" if DOCS_PUBLIC else None,
        redoc_url="/redoc" if DOCS_PUBLIC else None,
        openapi_url="/openapi.json" if DOCS_PUBLIC else None,
        lifespan=lifespan,
    )

    _check_replica_config()

    @app.exception_handler(LockTimeout)
    async def _lock_timeout(request, exc):
        return JSONResponse({"detail": "Resource is busy, try again"}, status_code=503, headers={"Retry-After": "5"})

    @app.exception_handler(LockUnavailable)
    async def _lock_unavailable(request, exc):
        return JSONResponse(
            {"detail": "Lock service temporarily unavailable, try again"},
            status_code=503,
            headers={"Retry-After": "5"},
        )

    from .auth import AUTH_ENABLED, JWT_SECRET, AuthMiddleware

    if AUTH_ENABLED and not JWT_SECRET:
        raise RuntimeError(
            "CK_AUTH_ENABLED is true but CK_JWT_SECRET is not set. "
            "An empty JWT secret allows forged tokens. Set CK_JWT_SECRET "
            "to the same value as your Supabase JWT_SECRET."
        )

    # Middleware order (Starlette is LIFO: last added runs first on inbound).
    # Inbound request:  TrustedEdgeHeaders -> APIVersion -> CORS -> GZip -> Auth -> RateLimit -> Route
    # Outbound response: reverse of the above.
    #
    # RateLimit reads user context injected by Auth, so Auth must run before
    # RateLimit on the inbound path. Add RateLimit first (innermost), then
    # Auth. GZip, CORS, APIVersion, and TrustedEdgeHeaders are added afterwards.
    from .rate_limit import RateLimitMiddleware

    app.add_middleware(shutdown.DrainMiddleware)  # innermost: after auth and CORS
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(AuthMiddleware)
    app.add_middleware(_MediaAwareGZipMiddleware, minimum_size=1000)

    _add_cors(app)

    if AUTH_ENABLED:
        logger.info("Auth enabled — JWT validation active on API routes")
        if os.environ.get("CK_AUTH_TOKEN", "").strip():
            logger.warning(
                "CK_AUTH_TOKEN is set on the server but ignored because CK_AUTH_ENABLED is on: "
                "every node needs its own per-node token (Nodes → Add Node)."
            )

    # API version header middleware (CRKY-32)
    from .api_version import APIVersionMiddleware

    app.add_middleware(APIVersionMiddleware)

    # Wraps auth, CORS and rate limiting so their error responses are covered too.
    app.add_middleware(APICacheControlMiddleware)

    # Outermost: apply X-Forwarded-* only on the mTLS edge listener and strip them always.
    from .proxy_headers import TrustedEdgeHeadersMiddleware

    app.add_middleware(TrustedEdgeHeadersMiddleware, mtls_enabled=mtls_enabled, tls_port=tls_port)

    # Protected API docs — when DOCS_PUBLIC=false, serve docs behind JWT auth (CRKY-32)
    if not DOCS_PUBLIC:
        from .docs_routes import mount_protected_docs

        mount_protected_docs(app)
        logger.info("API docs behind auth (set CK_DOCS_PUBLIC=true for open access)")
    else:
        logger.info("API docs publicly accessible at /docs and /redoc")

    # Server version (public)
    @app.get("/api/version")
    def get_version():
        """Return the server version string. No auth required."""
        from .version import API_VERSION, BUILD_COMMIT, VERSION_STRING

        return {"version": VERSION_STRING, "api": API_VERSION, "commit": BUILD_COMMIT}

    # Health check (CRKY-21)
    @app.get("/api/health")
    async def health_check(deep: bool = False):
        """Health check for Docker/load balancers.

        Default (fast): checks worker thread + uptime only. Never blocks.
        With ?deep=true: also checks database, GoTrue, and disk space.
        Docker health checks should use the fast path.
        """
        import time

        from starlette.responses import JSONResponse

        checks: dict = {}
        healthy = True

        migration_error = getattr(app.state, "migration_error", None)
        if migration_error:
            checks["migrations"] = {"status": "error", "detail": migration_error}
            healthy = False

        # Worker thread (instant check)
        worker_thread = getattr(app.state, "worker_thread", None)
        if worker_thread:
            alive = worker_thread.is_alive()
            checks["worker"] = {"status": "ok" if alive else "error"}
            if not alive:
                healthy = False
        else:
            checks["worker"] = {"status": "skipped"}

        checks["uptime_seconds"] = round(time.time() - _app_start_time, 1)

        # Deep checks — only when explicitly requested (monitoring dashboards)
        if deep:
            import shutil

            # Database
            try:
                storage = get_storage()
                storage.get_setting("_health_check")
                checks["database"] = {"status": "ok", "backend": "postgres", **getattr(storage, "pool_stats", {})}
            except Exception as e:
                checks["database"] = {"status": "error", "detail": str(e)}
                healthy = False

            # GoTrue
            gotrue_url = os.environ.get("CK_GOTRUE_INTERNAL_URL", os.environ.get("CK_GOTRUE_URL", "")).strip()
            if gotrue_url:
                try:
                    import urllib.request

                    req = urllib.request.Request(f"{gotrue_url}/health", method="GET")
                    with urllib.request.urlopen(req, timeout=3):
                        checks["gotrue"] = {"status": "ok"}
                except Exception as e:
                    checks["gotrue"] = {"status": "error", "detail": str(e)}
                    healthy = False

            # Disk
            clips_dir = getattr(app.state, "clips_dir", "")
            if clips_dir and os.path.isdir(clips_dir):
                usage = shutil.disk_usage(clips_dir)
                free_gb = round(usage.free / (1024**3), 1)
                checks["disk"] = {"status": "ok" if free_gb > 1.0 else "warning", "free_gb": free_gb}
                if free_gb < 1.0:
                    healthy = False

        status_code = 200 if healthy else 503
        return JSONResponse(content={"healthy": healthy, "checks": checks}, status_code=status_code)

    # Public banner endpoint (no auth required — shown on landing page)
    @app.get("/api/banner")
    def public_banner():
        from .routes.admin import _get_active_banner

        return _get_active_banner()

    # API routes
    app.include_router(auth.router)
    app.include_router(metrics_router)
    app.include_router(clips.router)
    app.include_router(jobs.router)
    app.include_router(system.router)
    app.include_router(system.weights_router)  # No auth on purpose: public model weights
    app.include_router(preview.router)
    app.include_router(projects.router)
    app.include_router(nodes.router)
    app.include_router(nodes_mgmt.router)
    app.include_router(upload.router)
    app.include_router(orgs.router)
    app.include_router(presets.router)
    app.include_router(admin_users.router)  # before admin: /users/overview must beat any /users/{id} route
    app.include_router(admin.router)
    app.include_router(status_router)

    # WebSocket
    app.websocket("/ws")(websocket_endpoint)

    # Serve built Svelte SPA from web/frontend/build/
    static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend", "build")
    if os.path.isdir(static_dir):
        # Mount static assets (JS, CSS, images) — but NOT as catch-all
        app.mount("/_app", StaticFiles(directory=os.path.join(static_dir, "_app")), name="spa-assets")

        index_html = os.path.join(static_dir, "index.html")

        # SPA catch-all: any non-API, non-asset GET request serves index.html
        @app.get("/{path:path}", include_in_schema=False)
        async def spa_fallback(request: Request, path: str):
            # Don't intercept API or WebSocket paths
            if path.startswith("api/") or path == "ws":
                return
            # Serve actual static files if they exist (favicon, etc.)
            # Use realpath to prevent path traversal (e.g., ../../etc/passwd)
            if path:
                file_path = os.path.realpath(os.path.join(static_dir, path))
                static_real = os.path.realpath(static_dir)
                if file_path.startswith(static_real + os.sep) and os.path.isfile(file_path):
                    return FileResponse(file_path)
            return FileResponse(index_html)
    else:
        logger.warning(f"SPA build directory not found at {static_dir} — serving API only")

    install_api_error_cache_control(app)
    return app
