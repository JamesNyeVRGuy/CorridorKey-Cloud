"""Dual-listener launcher for the CorridorKey API.

Runs two ``uvicorn.Server`` instances on the same FastAPI app object inside a
single asyncio event loop:

- Edge listener: ``0.0.0.0:${CK_API_TLS_PORT:-3443}`` with mutual TLS
  (``ssl.CERT_REQUIRED`` + peer CN allowlist). Only clients presenting a valid
  clientAuth certificate signed by the configured CA can connect.
- Internal listener: plain HTTP on
  ``${CK_API_INTERNAL_BIND:-127.0.0.1}:${CK_API_INTERNAL_PORT:-3001}`` for
  container healthchecks and internal Prometheus scraping.

Fail closed: when mTLS is enabled (the default), missing or invalid certificate
files cause an immediate non-zero exit. ``CK_API_MTLS=off`` is a dev-only
escape hatch that serves the edge listener over plain HTTP while trusting NO
forwarded headers.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import ssl
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

import uvicorn

from . import shutdown
from .proxy_headers import (
    DEFAULT_EDGE_CLIENT_CN,
    DEFAULT_INTERNAL_PORT,
    DEFAULT_TLS_PORT,
    is_mtls_enabled,
    parse_port,
)
from .ws import manager

logger = logging.getLogger(__name__)

DEFAULT_TLS_BIND = "0.0.0.0"
DEFAULT_INTERNAL_BIND = "127.0.0.1"
DEFAULT_TLS_CERT = "/certs/api-server.crt"
DEFAULT_TLS_KEY = "/certs/api-server.key"
DEFAULT_TLS_CA = "/certs/ca.crt"
DEFAULT_KEEP_ALIVE = 300
# Time on top of the request drain for the lifespan shutdown to join its threads.
_LIFESPAN_GRACE_SECONDS = 12


@dataclass(frozen=True)
class ServerSettings:
    """Resolved listener and TLS configuration."""

    mtls_enabled: bool
    tls_bind: str
    tls_port: int
    internal_bind: str
    internal_port: int
    cert_file: str
    key_file: str
    ca_file: str
    allowed_client_cns: frozenset[str]
    timeout_keep_alive: int


def _parse_allowed_cns(raw: str) -> frozenset[str]:
    cns = frozenset(item.strip() for item in raw.split(",") if item.strip())
    if not cns:
        raise ValueError("CK_EDGE_CLIENT_CN must contain at least one common name.")
    return cns


def _parse_positive_int(env_name: str, default: int) -> int:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {env_name} value {raw!r}; expected an integer.") from exc
    if value <= 0:
        raise ValueError(f"Invalid {env_name} value {value}; must be positive.")
    return value


def load_settings() -> ServerSettings:
    """Load and validate server settings from environment variables."""
    mtls_enabled = is_mtls_enabled()
    tls_port = parse_port("CK_API_TLS_PORT", DEFAULT_TLS_PORT)
    internal_port = parse_port("CK_API_INTERNAL_PORT", DEFAULT_INTERNAL_PORT)
    if tls_port == internal_port:
        raise ValueError(f"CK_API_TLS_PORT and CK_API_INTERNAL_PORT must differ (both are {tls_port}).")
    return ServerSettings(
        mtls_enabled=mtls_enabled,
        tls_bind=os.environ.get("CK_API_TLS_BIND", DEFAULT_TLS_BIND).strip() or DEFAULT_TLS_BIND,
        tls_port=tls_port,
        internal_bind=os.environ.get("CK_API_INTERNAL_BIND", DEFAULT_INTERNAL_BIND).strip() or DEFAULT_INTERNAL_BIND,
        internal_port=internal_port,
        cert_file=os.environ.get("CK_API_TLS_CERT", DEFAULT_TLS_CERT).strip() or DEFAULT_TLS_CERT,
        key_file=os.environ.get("CK_API_TLS_KEY", DEFAULT_TLS_KEY).strip() or DEFAULT_TLS_KEY,
        ca_file=os.environ.get("CK_API_TLS_CA", DEFAULT_TLS_CA).strip() or DEFAULT_TLS_CA,
        allowed_client_cns=_parse_allowed_cns(os.environ.get("CK_EDGE_CLIENT_CN", DEFAULT_EDGE_CLIENT_CN)),
        timeout_keep_alive=_parse_positive_int("CK_API_KEEP_ALIVE", DEFAULT_KEEP_ALIVE),
    )


def _require_readable_file(path: str, label: str) -> None:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Missing mTLS {label} file: {path}")
    if not os.access(path, os.R_OK):
        raise PermissionError(f"Unreadable mTLS {label} file: {path}")


def build_ssl_context(cert_file: str, key_file: str, ca_file: str) -> ssl.SSLContext:
    """Create a strict server SSLContext requiring CA-signed client certs."""
    _require_readable_file(cert_file, "server certificate")
    _require_readable_file(key_file, "server private key")
    _require_readable_file(ca_file, "CA certificate")

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    try:
        ctx.load_verify_locations(cafile=ca_file)
    except (OSError, ssl.SSLError) as exc:
        raise ValueError(f"Invalid mTLS CA certificate {ca_file}: {exc}") from exc
    try:
        ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
    except (OSError, ssl.SSLError) as exc:
        raise ValueError(f"Invalid mTLS server certificate/key ({cert_file}, {key_file}): {exc}") from exc
    return ctx


def _extract_peer_cn(peercert: dict[str, Any] | None) -> str | None:
    if not peercert:
        return None
    for rdn in peercert.get("subject", ()):
        for attr_name, attr_value in rdn:
            if attr_name == "commonName":
                return str(attr_value)
    return None


def _wrap_protocol_with_cn_check(protocol_cls: type[Any], allowed_cns: frozenset[str]) -> type[Any]:
    """Return a uvicorn protocol subclass that verifies peer cert CN on connect."""

    class _MTLSCheckedProtocol(protocol_cls):  # type: ignore[valid-type, misc]
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            peercert = transport.get_extra_info("peercert")
            cn = _extract_peer_cn(peercert)
            if cn not in allowed_cns:
                peer = transport.get_extra_info("peername")
                logger.warning("Rejected mTLS client %s with unexpected CN %r", peer, cn)
                transport.close()
                return
            super().connection_made(transport)

    _MTLSCheckedProtocol.__name__ = f"MTLS{protocol_cls.__name__}"
    return _MTLSCheckedProtocol


class _ManagedServer(uvicorn.Server):
    """uvicorn.Server whose signal handlers are coordinated by the caller."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # uvicorn would otherwise exit on SIGTERM before WebSockets are closed.
        yield


def _build_servers(
    app: Any,
    settings: ServerSettings,
    ssl_context: ssl.SSLContext | None,
) -> tuple[_ManagedServer, _ManagedServer]:
    """Construct edge and internal uvicorn.Server instances sharing ``app``."""
    edge_config = uvicorn.Config(
        app,
        host=settings.tls_bind,
        port=settings.tls_port,
        proxy_headers=False,
        timeout_keep_alive=settings.timeout_keep_alive,
        lifespan="on",
        timeout_graceful_shutdown=shutdown.drain_seconds(),
    )
    edge_config.load()
    if ssl_context is not None:
        edge_config.ssl = ssl_context
        edge_config.http_protocol_class = _wrap_protocol_with_cn_check(
            edge_config.http_protocol_class,
            settings.allowed_client_cns,
        )

    internal_config = uvicorn.Config(
        app,
        host=settings.internal_bind,
        port=settings.internal_port,
        proxy_headers=False,
        timeout_keep_alive=settings.timeout_keep_alive,
        lifespan="off",
        timeout_graceful_shutdown=shutdown.drain_seconds(),
    )
    return _ManagedServer(edge_config), _ManagedServer(internal_config)


async def run_dual_servers(
    app: Any,
    settings: ServerSettings,
    ssl_context: ssl.SSLContext | None,
) -> None:
    """Run the edge and internal uvicorn servers together until shutdown."""
    edge_server, internal_server = _build_servers(app, settings, ssl_context)
    loop = asyncio.get_running_loop()
    drain_task: asyncio.Task | None = None

    stop_requested = False

    def _request_shutdown() -> None:
        edge_server.should_exit = True
        internal_server.should_exit = True

    async def _drain_then_shutdown() -> None:
        try:
            await manager.close_all()
        finally:
            _request_shutdown()

    def _on_signal() -> None:
        nonlocal drain_task, stop_requested
        stop_requested = True
        if drain_task is not None:
            # Second signal: stop waiting for in-flight requests.
            edge_server.force_exit = internal_server.force_exit = True
            _request_shutdown()
            return
        logger.info("Shutting down: draining for up to %ss", shutdown.drain_seconds())
        shutdown.start_draining()
        drain_task = loop.create_task(_drain_then_shutdown(), name="ck-api-drain")

    previous_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except (NotImplementedError, RuntimeError):
            try:
                previous_handlers[sig] = signal.signal(sig, lambda *_: loop.call_soon_threadsafe(_on_signal))
            except ValueError:  # not the main thread
                pass

    edge_task = asyncio.create_task(edge_server.serve(), name="ck-api-edge")
    internal_task = asyncio.create_task(internal_server.serve(), name="ck-api-internal")
    tasks = {edge_task, internal_task}

    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        _request_shutdown()
        for task in done:
            exc = task.exception()
            if exc is not None:
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                raise exc
        if pending:
            await asyncio.gather(*pending)
        # uvicorn's serve() returns normally when lifespan startup fails (for
        # example no Postgres, or unmigrated JSON state). Exit non-zero like
        # uvicorn.run does, so orchestrators see a failed start.
        if not stop_requested and not (edge_server.started and internal_server.started):
            raise SystemExit(3)
    except asyncio.CancelledError:
        # Ask both servers to stop gracefully (finishing lifespan shutdown) and
        # only hard-cancel them if that does not complete in time.
        shutdown.start_draining()
        await manager.close_all()
        _request_shutdown()
        pending_tasks = [t for t in tasks if not t.done()]
        if pending_tasks:
            timeout = shutdown.drain_seconds() + _LIFESPAN_GRACE_SECONDS
            _, still_running = await asyncio.wait(pending_tasks, timeout=timeout)
            for t in still_running:
                t.cancel()
            await asyncio.gather(*still_running, return_exceptions=True)
        raise
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
        shutdown.reset()


def _serve_once(sockets: list[Any] | None = None) -> None:
    """Entry point for both normal startup and uvicorn ChangeReload workers."""
    del sockets
    settings = load_settings()
    ssl_context: ssl.SSLContext | None = None
    if settings.mtls_enabled:
        ssl_context = build_ssl_context(settings.cert_file, settings.key_file, settings.ca_file)
        logger.info(
            "Edge listener mTLS enabled on %s:%d (allowed CNs: %s)",
            settings.tls_bind,
            settings.tls_port,
            ", ".join(sorted(settings.allowed_client_cns)),
        )
    else:
        logger.warning(
            "CK_API_MTLS=off: edge listener on %s:%d is plain HTTP; "
            "all X-Forwarded-* headers will be ignored and stripped.",
            settings.tls_bind,
            settings.tls_port,
        )

    logger.info("Internal listener (plain HTTP) on %s:%d", settings.internal_bind, settings.internal_port)

    from .app import create_app

    app = create_app(mtls_enabled=settings.mtls_enabled, tls_port=settings.tls_port)
    asyncio.run(run_dual_servers(app, settings, ssl_context))


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint (``python -m web.api.serve``)."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(name)s: %(message)s")

    parser = argparse.ArgumentParser(description="Run CorridorKey API with mTLS edge + internal listeners.")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload (development only).")
    parser.add_argument("--reload-dir", action="append", default=[], help="Directory to watch with --reload.")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
        if settings.mtls_enabled:
            build_ssl_context(settings.cert_file, settings.key_file, settings.ca_file)
    except (FileNotFoundError, PermissionError, ValueError, ssl.SSLError, OSError) as exc:
        logger.error("Failed to start API server: %s", exc)
        return 1

    try:
        if args.reload:
            from uvicorn.supervisors import ChangeReload

            reload_config = uvicorn.Config(
                "web.api.app:create_app",
                factory=True,
                reload=True,
                reload_dirs=args.reload_dir or ["web"],
            )
            ChangeReload(reload_config, target=_serve_once, sockets=[]).run()
        else:
            _serve_once()
    except KeyboardInterrupt:
        return 0
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    except Exception as exc:
        logger.error("API server terminated with error: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
