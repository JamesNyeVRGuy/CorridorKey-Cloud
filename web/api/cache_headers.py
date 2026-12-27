"""Default ``Cache-Control`` for API responses.

Every ``/api`` response can be per-user, so a shared cache must not store it.
A route that sets its own ``Cache-Control`` (previews, media cookie, status
badge) keeps it.
"""

from __future__ import annotations

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

API_DEFAULT_CACHE_CONTROL = "private, no-store"


class APICacheControlMiddleware:
    """Pure ASGI, so streaming and file responses pass through unbuffered."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/api" or path.startswith("/api/")):
            await self.app(scope, receive, send)
            return

        async def send_with_default(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "cache-control" not in headers:
                    headers["Cache-Control"] = API_DEFAULT_CACHE_CONTROL
            await send(message)

        await self.app(scope, receive, send_with_default)


class APIErrorCacheControlWrapper:
    """Stamp Starlette-generated API 500 responses outside error handling."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/api" or path.startswith("/api/")):
            await self.app(scope, receive, send)
            return

        async def send_with_error_default(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 500:
                headers = MutableHeaders(scope=message)
                if "cache-control" not in headers:
                    headers["Cache-Control"] = API_DEFAULT_CACHE_CONTROL
            await send(message)

        await self.app(scope, receive, send_with_error_default)


def install_api_error_cache_control(app: Starlette) -> None:
    """Wrap the built middleware stack while retaining the FastAPI instance."""
    build = app.build_middleware_stack
    app.build_middleware_stack = lambda: APIErrorCacheControlWrapper(build())
