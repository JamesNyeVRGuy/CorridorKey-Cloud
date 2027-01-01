"""Webhook system for job lifecycle events (CRKY-31).

Fires HTTP callbacks to configured URLs when jobs start, complete,
or fail. Supports Discord, Slack, and generic JSON webhooks.

Webhooks are per-org, managed by org admins. Delivery is async with
retry (3 attempts, exponential backoff).
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import socket
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


@dataclass
class Webhook:
    """A configured webhook."""

    id: str
    org_id: str
    url: str
    events: list[str]  # ["job_completed", "job_failed", "job_started", "node_offline", "node_online"]
    format: str = "json"  # "json", "discord", "slack"
    active: bool = True
    created_by: str = ""
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "org_id": self.org_id,
            "url": self.url,
            "events": self.events,
            "format": self.format,
            "active": self.active,
            "created_by": self.created_by,
            "created_at": self.created_at,
        }


_WEBHOOK_COLS = "id, org_id, url, events, format, active, created_by, created_at"


def _row_to_webhook(row: tuple) -> Webhook:
    return Webhook(
        id=row[0],
        org_id=row[1],
        url=row[2],
        events=list(row[3] or []),
        format=row[4] or "json",
        active=bool(row[5]),
        created_by=row[6] or "",
        created_at=float(row[7] or 0),
    )


def _load_webhooks() -> dict[str, dict]:
    from .database import get_storage

    return get_storage().get_setting("webhooks", {})


def _save_webhooks(hooks: dict[str, dict]) -> None:
    from .database import get_storage

    get_storage().set_setting("webhooks", hooks)


def _is_public_address(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for globally routable unicast addresses."""
    if isinstance(addr, ipaddress.IPv6Address):
        mapped = addr.ipv4_mapped or addr.sixtofour
        if mapped is not None:
            addr = mapped
    return addr.is_global and not (addr.is_multicast or addr.is_unspecified or addr.is_reserved)


def _validate_webhook_url(url: str, *, resolve: bool = True) -> None:
    """Validate webhook URL to prevent SSRF attacks.

    Rejects non-HTTP(S) schemes, credentials in the URL, internal service
    names, and any host that is (or resolves to) a non-public address:
    loopback, private ranges, link-local/metadata (169.254.x.x), CGNAT,
    multicast, reserved, and IPv4-mapped forms of those. Delivery checks the
    connected address again, so DNS changes after this check don't help.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Webhook URL must use http or https (got {parsed.scheme})")
    if not parsed.hostname:
        raise ValueError("Webhook URL must have a hostname")
    if parsed.username or parsed.password:
        raise ValueError("Webhook URL must not contain credentials")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as e:
        raise ValueError("Webhook URL has an invalid port") from e

    hostname = parsed.hostname.lower().rstrip(".")

    blocked_hosts = {"localhost", "metadata.google.internal", "metadata", "redis", "caddy", "kong"}
    # Docker-internal service names from the compose files
    blocked_prefixes = (
        "supabase-",
        "corridorkey-",
        "postgres",
        "grafana",
        "prometheus",
        "loki",
        "promtail",
    )
    if (
        hostname in blocked_hosts
        or hostname.endswith((".localhost", ".internal", ".local"))
        or any(hostname.startswith(p) for p in blocked_prefixes)
    ):
        raise ValueError(f"Webhook URL cannot target internal host: {hostname}")

    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public_address(literal):
            raise ValueError(f"Webhook URL cannot target private/reserved IP: {hostname}")
        return
    if "." not in hostname:
        raise ValueError(f"Webhook URL cannot target internal host: {hostname}")
    if not resolve:
        return
    try:
        infos = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except OSError as e:
        raise ValueError(f"Webhook host does not resolve: {hostname}") from e
    for info in infos:
        addr = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if not _is_public_address(addr):
            raise ValueError(f"Webhook URL cannot target private/reserved IP: {hostname}")


def _checked_create_connection(address, *args, **kwargs):
    """socket.create_connection that refuses non-public peers."""
    sock = socket.create_connection(address, *args, **kwargs)
    try:
        peer = ipaddress.ip_address(sock.getpeername()[0].split("%", 1)[0])
    except (OSError, ValueError):
        sock.close()
        raise
    if not _is_public_address(peer):
        sock.close()
        raise OSError(f"Webhook delivery blocked: {address[0]} connected to a non-public address")
    return sock


class _SafeHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _checked_create_connection


class _SafeHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _checked_create_connection


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_SafeHTTPConnection, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_SafeHTTPSConnection, req, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could point at an internal host, so don't follow any."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_webhook(req: urllib.request.Request, timeout: float):
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}),  # env proxies would bypass the peer check
        _SafeHTTPHandler(),
        _SafeHTTPSHandler(),
        _NoRedirect(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener.open(req, timeout=timeout)


def create_webhook(org_id: str, url: str, events: list[str], fmt: str, created_by: str) -> Webhook:
    """Create a new webhook for an org."""
    import secrets

    from .database import get_pg_conn

    _validate_webhook_url(url)
    hook_id = secrets.token_hex(8)
    hook = Webhook(
        id=hook_id,
        org_id=org_id,
        url=url,
        events=events,
        format=fmt,
        created_by=created_by,
        created_at=time.time(),
    )

    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute(
                f"""INSERT INTO ck.webhooks ({_WEBHOOK_COLS})
                    VALUES (%s, %s, %s, %s::jsonb, %s, TRUE, %s, %s)""",
                (
                    hook.id,
                    hook.org_id,
                    hook.url,
                    json.dumps(hook.events),
                    hook.format,
                    hook.created_by,
                    hook.created_at,
                ),
            )
            cur.close()
            return hook

    hooks = _load_webhooks()
    hooks[hook_id] = hook.to_dict()
    _save_webhooks(hooks)
    return hook


def list_webhooks(org_id: str) -> list[Webhook]:
    """List webhooks for an org."""
    from .database import get_pg_conn

    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute(
                f"SELECT {_WEBHOOK_COLS} FROM ck.webhooks WHERE org_id = %s",
                (org_id,),
            )
            rows = cur.fetchall()
            cur.close()
            return [_row_to_webhook(r) for r in rows]

    hooks = _load_webhooks()
    return [Webhook(**v) for v in hooks.values() if v.get("org_id") == org_id]


def delete_webhook(hook_id: str) -> bool:
    """Delete a webhook."""
    from .database import get_pg_conn

    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute("DELETE FROM ck.webhooks WHERE id = %s", (hook_id,))
            removed = cur.rowcount > 0
            cur.close()
            return removed

    hooks = _load_webhooks()
    if hook_id not in hooks:
        return False
    del hooks[hook_id]
    _save_webhooks(hooks)
    return True


def fire_event(event: str, org_id: str, data: dict[str, Any]) -> None:
    """Fire a webhook event for an org. Non-blocking — runs in a thread."""
    from .database import get_pg_conn
    from .orgs import get_org_store

    if org_id and get_org_store().get_org(org_id) is None:
        return

    matching: list[Webhook] = []
    with get_pg_conn() as conn:
        if conn is not None:
            cur = conn.cursor()
            cur.execute(
                f"""SELECT {_WEBHOOK_COLS} FROM ck.webhooks
                    WHERE org_id = %s AND active = TRUE AND events @> %s::jsonb""",
                (org_id, json.dumps([event])),
            )
            rows = cur.fetchall()
            cur.close()
            matching = [_row_to_webhook(r) for r in rows]
        else:
            hooks = _load_webhooks()
            matching = [
                Webhook(**v)
                for v in hooks.values()
                if v.get("org_id") == org_id and v.get("active") and event in v.get("events", [])
            ]

    if not matching:
        return

    for hook in matching:
        threading.Thread(target=_deliver, args=(hook, event, data), daemon=True).start()


def _deliver(hook: Webhook, event: str, data: dict[str, Any], retries: int = 3) -> bool:
    """Deliver a webhook with retry. Returns True once a delivery succeeds."""
    payload = _format_payload(hook.format, event, data)
    headers = {"Content-Type": "application/json"}

    try:
        # Hooks saved before stricter checks, or whose DNS has changed.
        _validate_webhook_url(hook.url)
    except ValueError as e:
        logger.warning(f"Webhook {hook.id} skipped: {e}")
        return False

    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                hook.url,
                data=json.dumps(payload).encode(),
                headers=headers,
                method="POST",
            )
            with _open_webhook(req, timeout=10):
                logger.debug(f"Webhook delivered: {event} -> {hook.url}")
                return True
        except Exception as e:
            if attempt < retries - 1:
                delay = (attempt + 1) ** 2  # 1s, 4s, 9s
                logger.debug(f"Webhook retry {attempt + 1}/{retries} for {hook.url}: {e}")
                time.sleep(delay)
            else:
                logger.warning(f"Webhook delivery failed after {retries} attempts: {hook.url} — {e}")
    return False


def _format_payload(fmt: str, event: str, data: dict[str, Any]) -> dict:
    """Format payload for the target platform."""
    if fmt == "discord":
        color = {"job_completed": 0x5DD879, "job_failed": 0xFF5252, "job_started": 0xFFF203}.get(event, 0x9D9C93)
        return {
            "embeds": [
                {
                    "title": event.replace("_", " ").title(),
                    "color": color,
                    "fields": [{"name": k, "value": str(v), "inline": True} for k, v in data.items()],
                    "footer": {"text": "CorridorKey"},
                }
            ]
        }
    elif fmt == "slack":
        return {
            "text": f"*{event.replace('_', ' ').title()}*",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": event.replace("_", " ").title()}},
                {"type": "section", "fields": [{"type": "mrkdwn", "text": f"*{k}:* {v}"} for k, v in data.items()]},
            ],
        }
    else:
        return {"event": event, "data": data, "timestamp": time.time()}
