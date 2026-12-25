"""Graceful shutdown state.

On SIGTERM the server marks itself as draining, closes WebSockets with 1012 so
clients reconnect elsewhere, refuses new uploads and lets in-flight requests
finish for a bounded time.
"""

from __future__ import annotations

import logging
import os
import threading

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

DEFAULT_DRAIN_SECONDS = 25
_UPLOAD_METHODS = ("POST", "PUT", "PATCH")

_draining = threading.Event()


def drain_seconds() -> int:
    """How long in-flight requests may take to finish (CK_SHUTDOWN_DRAIN_SECONDS)."""
    raw = os.environ.get("CK_SHUTDOWN_DRAIN_SECONDS", "").strip()
    if not raw:
        return DEFAULT_DRAIN_SECONDS
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        logger.warning("Invalid CK_SHUTDOWN_DRAIN_SECONDS %r; using %d", raw, DEFAULT_DRAIN_SECONDS)
        return DEFAULT_DRAIN_SECONDS
    return value


def is_draining() -> bool:
    return _draining.is_set()


def start_draining() -> None:
    _draining.set()


def reset() -> None:
    """Accept work again (a new app lifespan in the same process)."""
    _draining.clear()


class DrainMiddleware:
    """Refuse new uploads while draining, before any of the body is read."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and is_draining() and _is_upload(scope):
            response = JSONResponse(
                {"detail": "Server is restarting, try again"},
                status_code=503,
                headers={"Retry-After": "5", "Connection": "close"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _is_upload(scope: Scope) -> bool:
    if scope.get("method") not in _UPLOAD_METHODS:
        return False
    if scope.get("path", "").startswith("/api/upload/"):
        return True
    return any(k == b"content-type" and v.startswith(b"multipart/") for k, v in scope.get("headers", []))
