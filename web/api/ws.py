"""WebSocket endpoint and connection manager for real-time updates.

Supports JWT authentication (CRKY-13): when auth is enabled, the client's
first message must be {"type": "auth", "token": "<JWT>"}. An empty token means
"use my session cookie", which is accepted only from our own pages. The token is
never read from the URL, which ends up in proxy and access logs. Connections
without a valid token are closed. When auth is disabled, all connections
are accepted (backward compatible).

The server sends {"type": "ready"} once a connection is registered. The client
then picks what it wants with {"type": "subscribe", "topics": [...]}, which
replaces the previous set, or drops some with {"type": "unsubscribe", ...}. Each
is answered with {"type": "subscribed", "data": {"topics": [...]}}. Until it has
subscribed, a connection receives only these control frames. See ws_topics.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from . import distributed
from .shutdown import is_draining
from .ws_topics import MAX_TOPICS_PER_CONNECTION, topics_for, valid_topics

logger = logging.getLogger(__name__)

# Unique per-process — used for pub/sub echo suppression
_INSTANCE_ID = distributed.INSTANCE_ID

# Shared per-user WebSocket connection slots across API replicas.
_user_conn_semaphore = distributed.SharedSemaphore("ws_user", local_timeout=3600)

# Only publish job:progress to Redis at most once per this interval (seconds)
_PROGRESS_DEBOUNCE_INTERVAL = 0.5

# Global connection cap (prevents resource exhaustion via many accounts or unauthenticated mode)
MAX_TOTAL_CONNECTIONS = int(os.environ.get("CK_MAX_WS_CONNECTIONS", "500").strip())

# How long an accepted socket may wait before sending its auth message
AUTH_TIMEOUT_SECONDS = 5.0


# How often an open socket rechecks its account, in case no close message arrives
ACCOUNT_RECHECK_SECONDS = 30.0

# Rechecks share the database pool, which fails when empty instead of waiting
_MAX_CONCURRENT_RECHECKS = 3
_recheck_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _recheck_semaphore() -> asyncio.Semaphore:
    """The semaphore of the running loop; one cannot be shared between loops."""
    global _recheck_slots
    loop = asyncio.get_running_loop()
    if _recheck_slots is None or _recheck_slots[0] is not loop:
        _recheck_slots = (loop, asyncio.Semaphore(_MAX_CONCURRENT_RECHECKS))
    return _recheck_slots[1]


# RFC 6455 "service restart": the client should reconnect.
CLOSE_SERVICE_RESTART = 1012
RESTART_REASON = "Service restart"
_CLOSE_TIMEOUT = 5.0
# Shorter when closing one user's sockets: a client that never answers is not waited for
_USER_CLOSE_TIMEOUT = 2.0


@dataclass
class AuthenticatedConnection:
    """A WebSocket connection with optional user context."""

    ws: WebSocket
    user_id: str = ""
    org_ids: list[str] = field(default_factory=list)
    is_admin: bool = False
    expires_at: float = 0  # JWT exp claim — 0 means no expiry check
    topics: set[str] = field(default_factory=set)
    ws_slot: str | None = None
    session_id: str = ""  # GoTrue session, which survives token refreshes


class ConnectionManager:
    """Manages active WebSocket connections and broadcasts messages."""

    def __init__(self):
        self._connections: list[AuthenticatedConnection] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._progress_tracker: dict[str, float] = {}  # job_id -> last publish time (debounce)
        self._user_slots = _user_conn_semaphore

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # Max concurrent WebSocket connections per user (0 = unlimited)
    MAX_CONNECTIONS_PER_USER = 3

    def _acquire_user_slot(self, user_id: str, limit: int) -> tuple[bool, str | None]:
        """Try to acquire a shared Redis slot. Returns (used_redis, slot)."""
        try:
            if self._user_slots._client() is None:
                return False, None
            slot = self._user_slots.acquire(user_id, limit)
        except Exception:
            logger.warning("Redis unavailable for WebSocket user cap; falling back to local count", exc_info=True)
            return False, None
        if slot is not None:
            try:
                self._user_slots.keep_alive(user_id, slot)
            except Exception:
                logger.warning("Could not register keep-alive for WebSocket slot", exc_info=True)
        return True, slot

    def _release_user_slot(self, user_id: str, slot: str) -> None:
        try:
            self._user_slots.release(user_id, slot)
        except Exception:
            logger.warning("Could not release WebSocket slot", exc_info=True)

    async def connect(
        self,
        ws: WebSocket,
        user_id: str = "",
        org_ids: list[str] | None = None,
        is_admin: bool = False,
        expires_at: float = 0,
        accepted: bool = False,
        session_id: str = "",
    ) -> bool:
        """Register a WebSocket, accepting it unless already accepted. Returns False if rejected."""
        if is_draining():
            if not accepted:
                await ws.accept()
            await ws.close(code=CLOSE_SERVICE_RESTART, reason=RESTART_REASON)
            return False
        # Global connection limit (per-replica process memory cap)
        if MAX_TOTAL_CONNECTIONS > 0 and len(self._connections) >= MAX_TOTAL_CONNECTIONS:
            await ws.close(code=4029, reason="Server connection limit reached")
            return False
        # Per-user connection limit (shared across replicas when Redis is available)
        ws_slot: str | None = None
        if user_id and self.MAX_CONNECTIONS_PER_USER > 0:
            used_redis, ws_slot = await asyncio.to_thread(
                self._acquire_user_slot, user_id, self.MAX_CONNECTIONS_PER_USER
            )
            if used_redis:
                if ws_slot is None:
                    await ws.close(code=4029, reason="Too many connections")
                    return False
            else:
                user_conns = sum(1 for c in self._connections if c.user_id == user_id)
                if user_conns >= self.MAX_CONNECTIONS_PER_USER:
                    await ws.close(code=4029, reason="Too many connections")
                    return False
        try:
            if not accepted:
                await ws.accept()
            conn = AuthenticatedConnection(
                ws=ws,
                user_id=user_id,
                org_ids=org_ids or [],
                is_admin=is_admin,
                expires_at=expires_at,
                ws_slot=ws_slot,
                session_id=session_id,
            )
            self._connections.append(conn)
        except BaseException:
            if ws_slot is not None:
                await asyncio.to_thread(self._release_user_slot, user_id, ws_slot)
            raise
        logger.info(f"WebSocket connected ({len(self._connections)} total)")
        return True

    def _detach(self, ws: WebSocket) -> list[tuple[str, str]]:
        removed = [c for c in self._connections if c.ws is ws]
        if not removed:
            return []
        self._connections = [c for c in self._connections if c.ws is not ws]
        slots: list[tuple[str, str]] = []
        for conn in removed:
            if conn.ws_slot is not None:
                slots.append((conn.user_id, conn.ws_slot))
                conn.ws_slot = None
        logger.info(f"WebSocket disconnected ({len(self._connections)} total)")
        return slots

    def disconnect(self, ws: WebSocket) -> None:
        for user_id, slot in self._detach(ws):
            self._release_user_slot(user_id, slot)

    async def disconnect_async(self, ws: WebSocket) -> None:
        """disconnect() for async callers: the Redis call does not block the event loop."""
        for user_id, slot in self._detach(ws):
            await asyncio.to_thread(self._release_user_slot, user_id, slot)

    def subscribe(self, ws: WebSocket, requested: object) -> list[str]:
        """Replace a connection's topics. Returns the set now in effect."""
        return self._set_topics(ws, lambda _: valid_topics(requested))

    def unsubscribe(self, ws: WebSocket, requested: object) -> list[str]:
        """Drop topics from a connection. Returns the set still in effect."""
        removed = set(valid_topics(requested))
        return self._set_topics(ws, lambda current: [t for t in current if t not in removed])

    def _set_topics(self, ws: WebSocket, change: Callable[[set[str]], list[str]]) -> list[str]:
        for conn in self._connections:
            if conn.ws is ws:
                conn.topics = set(change(conn.topics)[:MAX_TOPICS_PER_CONNECTION])
                return sorted(conn.topics)
        return []

    async def close_user(self, user_id: str, code: int = 4003, keep_session: str = "") -> None:
        """Close a user's active sockets, except those of keep_session."""
        matches = [
            c for c in self._connections if c.user_id == user_id and not (keep_session and c.session_id == keep_session)
        ]
        reason = "Session ended" if code == 4001 else "Account suspended"
        # Removed first, so nothing more is sent to them while a close waits for its reply.
        closing = {id(c) for c in matches}
        self._connections = [c for c in self._connections if id(c) not in closing]
        await self._close_removed(matches, code, reason, _USER_CLOSE_TIMEOUT)

    async def close_all(self, code: int = CLOSE_SERVICE_RESTART, reason: str = RESTART_REASON) -> None:
        """Close every socket, so clients reconnect to another replica."""
        connections, self._connections = self._connections, []
        await self._close_removed(connections, code, reason, _CLOSE_TIMEOUT)

    async def _close_removed(
        self, connections: list[AuthenticatedConnection], code: int, reason: str, timeout: float
    ) -> None:
        """Close, all at once, connections already taken off the list."""

        async def _close(conn: AuthenticatedConnection) -> None:
            # Freed first: a client that never answers must not keep the user from reconnecting.
            if conn.ws_slot is not None:
                slot, conn.ws_slot = conn.ws_slot, None
                await asyncio.to_thread(self._release_user_slot, conn.user_id, slot)
            try:
                await asyncio.wait_for(conn.ws.close(code=code, reason=reason), timeout)
            except Exception:
                logger.debug("Could not close WebSocket", exc_info=True)

        if connections:
            await asyncio.gather(*(_close(c) for c in connections))
            logger.info(f"Closed {len(connections)} WebSocket(s) with code {code}")

    def close_user_sync(self, user_id: str, code: int = 4003, keep_session: str = "") -> None:
        """Schedule close_user from synchronous routes and notify other replicas."""
        if self._loop is not None and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self.close_user(user_id, code, keep_session), self._loop)
        self._publish_close_user(user_id, code, keep_session)

    def refresh_org_members_local(self, user_ids: list[str]) -> None:
        """Reload cached org_ids for local connections belonging to *user_ids*."""
        targets = set(user_ids)
        if not targets:
            return
        from .orgs import get_org_store

        org_store = get_org_store()
        by_user: dict[str, list[str]] = {}
        for conn in list(self._connections):
            if conn.user_id not in targets:
                continue
            if conn.user_id not in by_user:
                by_user[conn.user_id] = [o.org_id for o in org_store.list_user_orgs(conn.user_id)]
            conn.org_ids = list(by_user[conn.user_id])

    def refresh_org_members_sync(self, user_ids: list[str]) -> None:
        """Refresh org_ids for connected members locally and across replicas."""
        if not user_ids:
            return
        self.refresh_org_members_local(user_ids)
        try:
            r = distributed.shared_client()
            if r is not None:
                r.publish("ck:ws:refresh_org", json.dumps({"user_ids": list(user_ids)}))
        except Exception:
            logger.debug("Redis pub/sub refresh_org publish failed", exc_info=True)

    def _publish_close_user(self, user_id: str, code: int = 4003, keep_session: str = "") -> None:
        """Publish a close_user event so other replicas close the user's sockets."""
        try:
            r = distributed.shared_client()
            if r is None:
                return
            event = {"user_id": user_id, "code": code}
            if keep_session:
                event["keep_session"] = keep_session
            r.publish("ck:ws:close_user", json.dumps(event))
        except Exception:
            logger.debug("Redis pub/sub close_user publish failed", exc_info=True)

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    async def _broadcast(self, message: dict[str, Any], org_id: str | None, topics: list[str]) -> None:
        """Send to the connections subscribed to any of the topics, filtered by org_id."""
        # Org filtering: admins see all, others only see their orgs' events.
        # Empty org_ids means "sees nothing" (not "sees everything").
        await self._send(
            message,
            topics,
            lambda conn: not org_id or conn.is_admin or org_id in conn.org_ids,
        )

    async def _broadcast_admin_only(self, message: dict[str, Any], topics: list[str]) -> None:
        """Send to the admin connections subscribed to any of the topics."""
        await self._send(message, topics, lambda conn: conn.is_admin)

    async def _send(
        self,
        message: dict[str, Any],
        topics: list[str],
        allowed: Callable[[AuthenticatedConnection], bool],
    ) -> None:
        payload = json.dumps(message)
        dead: list[WebSocket] = []
        for conn in list(self._connections):  # snapshot to avoid mutation during iteration
            if conn.topics.isdisjoint(topics) or not allowed(conn):
                continue
            try:
                await conn.ws.send_text(payload)
            except Exception:
                dead.append(conn.ws)
        for ws in dead:
            await self.disconnect_async(ws)

    def broadcast_sync(self, message: dict[str, Any], org_id: str | None = None) -> None:
        """Thread-safe broadcast from the worker thread."""
        topics = topics_for(message)
        if self._connections and self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._broadcast(message, org_id, topics), self._loop)
            except RuntimeError:
                pass
        # Publish to Redis for cross-instance fan-out (CRKY-105 Phase 3)
        self._publish_to_redis(message, topics, org_id=org_id)

    def send_job_progress(
        self,
        job_id: str,
        clip_name: str,
        current: int,
        total: int,
        org_id: str | None = None,
        phase: str | None = None,
        phase_current: int | None = None,
        phase_total: int | None = None,
    ) -> None:
        data: dict[str, Any] = {"job_id": job_id, "clip_name": clip_name, "current": current, "total": total}
        if phase is not None:
            data["phase"] = phase
        if phase_current is not None:
            data["phase_current"] = phase_current
        if phase_total is not None:
            data["phase_total"] = phase_total
        self.broadcast_sync(
            {
                "type": "job:progress",
                "data": data,
            },
            org_id=org_id,
        )

    def send_job_status(
        self,
        job_id: str,
        status: str,
        error: str | None = None,
        org_id: str | None = None,
        clip_name: str | None = None,
    ) -> None:
        if status in ("completed", "cancelled", "failed"):
            self._progress_tracker.pop(job_id, None)
        self.broadcast_sync(
            {
                "type": "job:status",
                "data": {"job_id": job_id, "clip_name": clip_name, "status": status, "error": error},
            },
            org_id=org_id,
        )

    def send_job_warning(
        self, job_id: str, message: str, org_id: str | None = None, clip_name: str | None = None
    ) -> None:
        self.broadcast_sync(
            {
                "type": "job:warning",
                "data": {"job_id": job_id, "clip_name": clip_name, "message": message},
            },
            org_id=org_id,
        )

    def send_upload_progress(
        self,
        job_id: str,
        clip_name: str,
        pass_name: str,
        bytes_received: int,
        files_received: int,
        org_id: str | None = None,
    ) -> None:
        self.broadcast_sync(
            {
                "type": "job:upload_progress",
                "data": {
                    "job_id": job_id,
                    "clip_name": clip_name,
                    "pass_name": pass_name,
                    "bytes_received": bytes_received,
                    "files_received": files_received,
                },
            },
            org_id=org_id,
        )

    def send_clip_deleted(self, clip_name: str, org_id: str | None = None) -> None:
        self.broadcast_sync(
            {"type": "clip:deleted", "data": {"clip_name": clip_name}},
            org_id=org_id,
        )

    def send_clip_state_changed(self, clip_name: str, new_state: str, org_id: str | None = None) -> None:
        self.broadcast_sync(
            {
                "type": "clip:state_changed",
                "data": {"clip_name": clip_name, "new_state": new_state},
            },
            org_id=org_id,
        )

    def send_vram_update(self, vram: dict) -> None:
        msg = {"type": "vram:update", "data": vram}
        topics = topics_for(msg)
        if self._connections and self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._broadcast_admin_only(msg, topics), self._loop)
            except RuntimeError:
                pass
        self._publish_to_redis(msg, topics, admin_only=True)

    def _publish_to_redis(
        self,
        message: dict[str, Any],
        topics: list[str],
        org_id: str | None = None,
        admin_only: bool = False,
    ) -> None:
        """Publish a message to Redis pub/sub for cross-instance fan-out.

        Thread-safe. No-op when Redis is not configured.
        """
        from .redis_client import get_redis, is_redis_configured

        if not is_redis_configured():
            return

        # Debounce high-frequency progress events
        if message.get("type") == "job:progress":
            data = message.get("data")
            job_id = data.get("job_id", "") if isinstance(data, dict) else ""
            now = time.monotonic()
            if now - self._progress_tracker.get(job_id, 0.0) < _PROGRESS_DEBOUNCE_INTERVAL:
                return
            self._progress_tracker[job_id] = now

        try:
            r = get_redis()
            if r is None:
                return
            envelope = json.dumps(
                {
                    "instance_id": _INSTANCE_ID,
                    "org_id": org_id,
                    "admin_only": admin_only,
                    "topics": topics,
                    "message": message,
                }
            )
            r.publish("ck:ws:broadcast", envelope)
        except Exception:
            logger.debug("Redis pub/sub publish failed", exc_info=True)

    def send_node_update(self, node_data: dict, org_id: str | None = None) -> None:
        self.broadcast_sync(
            {
                "type": "node:update",
                "data": node_data,
            },
            org_id=org_id,
        )

    def send_node_offline(self, node_id: str, org_id: str | None = None) -> None:
        self.broadcast_sync(
            {
                "type": "node:offline",
                "data": {"node_id": node_id},
            },
            org_id=org_id,
        )


manager = ConnectionManager()


def _validate_ws_token(token: str) -> dict[str, Any] | None:
    """Validate a JWT for WebSocket auth. Returns claims or None."""
    from .auth import JWT_ALGORITHMS, JWT_SECRET

    try:
        import jwt as pyjwt

        return pyjwt.decode(token, JWT_SECRET, algorithms=JWT_ALGORITHMS, audience="authenticated")
    except Exception as e:
        logger.debug(f"WebSocket JWT validation failed: {e}")
        return None


def _handle_client_message(ws: WebSocket, raw: str) -> str | None:
    """Apply a subscription message. Returns the reply, or None for anything else."""
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(message, dict):
        return None
    if message.get("type") == "subscribe":
        topics = manager.subscribe(ws, message.get("topics"))
    elif message.get("type") == "unsubscribe":
        topics = manager.unsubscribe(ws, message.get("topics"))
    else:
        return None
    return json.dumps({"type": "subscribed", "data": {"topics": topics}})


# Sockets accepted but not yet authenticated. Bounded separately so they
# cannot take slots from registered connections. The count is per process, which
# is the whole API container: each one runs a single process.
_pending_auth = 0


async def _receive_auth_token(ws: WebSocket) -> str | None:
    """Read the first message. Returns None if it is not a usable auth message."""
    try:
        message = json.loads(await asyncio.wait_for(ws.receive_text(), AUTH_TIMEOUT_SECONDS))
    except (TimeoutError, ValueError, KeyError):  # KeyError: binary frame
        return None
    if not isinstance(message, dict) or message.get("type") != "auth":
        return None
    token = message.get("token")
    return token if isinstance(token, str) else None


async def websocket_endpoint(ws: WebSocket) -> None:
    """WebSocket endpoint with optional JWT authentication.

    When CK_AUTH_ENABLED=true, requires an auth message carrying a JWT
    (or an empty token plus the session cookie) within AUTH_TIMEOUT_SECONDS.
    When disabled, accepts all connections.
    """
    from .auth import AUTH_ENABLED, AccountStoreUnavailable, TokenRevoked, account_state
    from .session_cookies import access_cookie_name, origin_allowed

    user_id = ""
    org_ids: list[str] = []
    tier = ""
    expires_at: float = 0
    session_id = ""

    if AUTH_ENABLED:
        global _pending_auth
        if MAX_TOTAL_CONNECTIONS > 0 and _pending_auth >= MAX_TOTAL_CONNECTIONS:
            await ws.close(code=4029, reason="Server connection limit reached")
            return
        _pending_auth += 1
        try:
            await ws.accept()
            token = await _receive_auth_token(ws)
        except WebSocketDisconnect:
            return
        finally:
            _pending_auth -= 1
        if token == "" and origin_allowed(ws):
            token = ws.cookies.get(access_cookie_name(), "")
        if not token:
            logger.debug("WebSocket rejected: no auth message")
            await ws.close(code=4001, reason="Missing token")
            return
        claims = _validate_ws_token(token)
        if claims is None:
            logger.debug("WebSocket rejected: JWT validation failed")
            await ws.close(code=4001, reason="Invalid token")
            return
        user_id = claims.get("sub", "")
        if not user_id:
            await ws.close(code=4001, reason="Invalid token")
            return
        expires_at = claims.get("exp", 0)
        session_id = claims.get("session_id", "")
        try:
            tier, banned = account_state(user_id, claims)
        except TokenRevoked:
            await ws.close(code=4001, reason="Session ended")
            return
        except AccountStoreUnavailable:
            await ws.close(code=1013, reason="Try again later")  # clients reconnect
            return
        if banned:
            await ws.close(code=4003, reason="Account suspended")
            return

        # Look up org_ids from org store (JWT org_ids may be stale)
        try:
            from .orgs import get_org_store

            org_ids = [o.org_id for o in get_org_store().list_user_orgs(user_id)]
        except Exception as e:
            logger.warning("Org store unavailable for WebSocket auth: %s", type(e).__name__)
            await ws.close(code=1013, reason="Try again later")  # clients reconnect
            return

    is_admin = (tier == "platform_admin") if AUTH_ENABLED else True
    if not await manager.connect(
        ws,
        user_id=user_id,
        org_ids=org_ids,
        is_admin=is_admin,
        expires_at=expires_at,
        accepted=AUTH_ENABLED,
        session_id=session_id,
    ):
        return  # Connection was rejected (limit reached)

    # A ban or password change can land after the first account-state check and
    # before connect() registers the socket. Recheck after registration to close that window.
    if AUTH_ENABLED:
        code, reason = 4003, "Account suspended"
        try:
            _, banned = account_state(user_id, claims)
        except TokenRevoked:
            banned, code, reason = True, 4001, "Session ended"
        except AccountStoreUnavailable:
            banned, code, reason = True, 1013, "Try again later"
        if banned:
            try:
                await ws.close(code=code, reason=reason)
            finally:
                await manager.disconnect_async(ws)
            return

    async def _expiry_watchdog():
        """Close connection when the JWT expires or the account no longer accepts it."""
        if expires_at <= 0:
            return
        import time

        # Random first wait, so sockets that connected together do not recheck together.
        wait = random.uniform(0, ACCOUNT_RECHECK_SECONDS)
        while True:
            remaining = expires_at - time.time()
            if remaining <= 0:
                try:
                    await ws.close(code=4001, reason="Token expired")
                except Exception:
                    pass
                return
            await asyncio.sleep(min(remaining, wait))
            wait = ACCOUNT_RECHECK_SECONDS
            if not AUTH_ENABLED:
                continue
            try:
                async with _recheck_semaphore():
                    _, banned = await asyncio.to_thread(account_state, user_id, claims)
                if not banned:
                    continue
                code, reason = 4003, "Account suspended"
            except TokenRevoked:
                code, reason = 4001, "Session ended"
            except AccountStoreUnavailable:
                continue
            try:
                await ws.close(code=code, reason=reason)
            except Exception:
                pass
            return

    watchdog = asyncio.create_task(_expiry_watchdog()) if expires_at > 0 else None
    try:
        await ws.send_text(json.dumps({"type": "ready", "data": {}}))
        while True:
            reply = _handle_client_message(ws, await ws.receive_text())
            if reply:
                await ws.send_text(reply)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("WebSocket error", exc_info=True)
    finally:
        if watchdog and not watchdog.done():
            watchdog.cancel()
        await manager.disconnect_async(ws)
