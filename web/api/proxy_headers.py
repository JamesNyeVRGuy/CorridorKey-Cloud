"""Outermost ASGI middleware for edge-forwarded headers under mTLS.

When a request arrives on the mTLS edge listener (matching the configured
TLS port with scheme ``https``/``wss``, and only while mTLS is enabled),
``caddy-edge`` has already authenticated with its client certificate. In that
case we apply ``X-Forwarded-For`` (rightmost valid IP), ``X-Forwarded-Proto``,
and ``X-Forwarded-Host`` to ``scope["client"]``, ``scope["scheme"]``, and the
``host`` header.

For every other request (internal listener, or edge listener when
``CK_API_MTLS=off``), forwarded headers are ignored.

In both cases, all ``X-Forwarded-*`` headers are stripped before the request
reaches downstream middleware or routes so nothing can re-parse client-supplied
values. Downstream code must read ``request.client.host``,
``request.url.scheme``, and ``request.url.netloc``.
"""

from __future__ import annotations

import ipaddress
import os

from starlette.types import ASGIApp, Receive, Scope, Send

DEFAULT_TLS_PORT = 3443
DEFAULT_INTERNAL_PORT = 3001
DEFAULT_EDGE_CLIENT_CN = "caddy-edge"

_TRUE_VALUES = frozenset({"", "on", "true", "1", "yes"})
_FALSE_VALUES = frozenset({"off", "false", "0", "no"})

_ALLOWED_HOST_FORBIDDEN = frozenset("\r\n\t /\\@?#")


def is_mtls_enabled(raw: str | None = None) -> bool:
    """Parse ``CK_API_MTLS`` (default: enabled). Raises ValueError on unknown values."""
    value = os.environ.get("CK_API_MTLS", "on") if raw is None else raw
    normalized = value.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid CK_API_MTLS value {value!r}; expected 'on' or 'off'.")


def parse_port(env_name: str, default: int) -> int:
    """Parse a TCP port from an environment variable."""
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {env_name} value {raw!r}; expected an integer port.") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid {env_name} value {port}; must be between 1 and 65535.")
    return port


def _extract_rightmost_ip(raw_xff: str) -> str | None:
    """Return the rightmost valid IP address from a comma-separated XFF value."""
    for part in reversed(raw_xff.split(",")):
        candidate = part.strip()
        if not candidate:
            continue
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            return None
    return None


def _normalize_scheme(scope_type: str, raw_proto: str) -> str | None:
    """Map an X-Forwarded-Proto value to an ASGI scheme for http or websocket."""
    proto = raw_proto.split(",")[-1].strip().lower()
    if scope_type == "websocket":
        if proto in ("https", "wss"):
            return "wss"
        if proto in ("http", "ws"):
            return "ws"
        return None
    if proto in ("https", "http"):
        return proto
    return None


def _validate_forwarded_host(raw_host: str) -> bytes | None:
    """Return sanitized ASCII host bytes, or None if invalid."""
    host = raw_host.split(",")[-1].strip()
    if not host or any(ch in _ALLOWED_HOST_FORBIDDEN for ch in host):
        return None
    try:
        encoded = host.encode("ascii")
    except UnicodeEncodeError:
        return None
    return encoded


class TrustedEdgeHeadersMiddleware:
    """Pure ASGI middleware that applies verified edge headers and strips X-Forwarded-*."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        mtls_enabled: bool | None = None,
        tls_port: int | None = None,
    ) -> None:
        self.app = app
        # Trust is opt-in: only the mTLS launcher (web/api/serve.py) passes
        # mtls_enabled=True after building a CERT_REQUIRED listener. An app created
        # any other way (plain uvicorn, tests) never honours forwarded headers.
        self.mtls_enabled = bool(mtls_enabled)
        self.tls_port = parse_port("CK_API_TLS_PORT", DEFAULT_TLS_PORT) if tls_port is None else tls_port

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        server = scope.get("server")
        server_port = server[1] if server and len(server) >= 2 else None
        scheme = scope.get("scheme", "")
        is_trusted_edge = self.mtls_enabled and server_port == self.tls_port and scheme in ("https", "wss")

        raw_headers = scope.get("headers") or []
        xff_values: list[str] = []
        xfp_value: str | None = None
        xfh_value: str | None = None
        cleaned_headers: list[tuple[bytes, bytes]] = []

        for key, value in raw_headers:
            lower_key = key.lower()
            if lower_key.startswith(b"x-forwarded-"):
                if is_trusted_edge:
                    decoded = value.decode("latin-1")
                    if lower_key == b"x-forwarded-for":
                        xff_values.append(decoded)
                    elif lower_key == b"x-forwarded-proto":
                        xfp_value = decoded
                    elif lower_key == b"x-forwarded-host":
                        xfh_value = decoded
                continue
            cleaned_headers.append((key, value))

        new_scope = dict(scope)

        if is_trusted_edge:
            if xff_values:
                client_ip = _extract_rightmost_ip(",".join(xff_values))
                if client_ip is not None:
                    existing_client = scope.get("client")
                    client_port = existing_client[1] if existing_client and len(existing_client) >= 2 else 0
                    new_scope["client"] = (client_ip, client_port)

            if xfp_value is not None:
                new_scheme = _normalize_scheme(scope_type, xfp_value)
                if new_scheme is not None:
                    new_scope["scheme"] = new_scheme

            if xfh_value is not None:
                new_host = _validate_forwarded_host(xfh_value)
                if new_host is not None:
                    cleaned_headers = [(k, v) for k, v in cleaned_headers if k.lower() != b"host"]
                    cleaned_headers.append((b"host", new_host))

        new_scope["headers"] = cleaned_headers
        await self.app(new_scope, receive, send)
