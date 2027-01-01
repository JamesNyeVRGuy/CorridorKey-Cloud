"""Redis pub/sub subscriber for cross-instance WebSocket fan-out (CRKY-105 Phase 3).

Runs as an asyncio background task in the FastAPI event loop. Listens on
Redis channels and relays messages to local WebSocket connections via
ConnectionManager.

Channels:
    ck:ws:broadcast   — WS event fan-out across instances
    ck:ws:cancel      — cross-instance job cancellation
    ck:ws:close_user  — cross-instance disconnect (ban, password change)
    ck:ws:refresh_org — cross-instance org membership refresh
"""

from __future__ import annotations

import asyncio
import json
import logging

logger = logging.getLogger(__name__)

_subscriber_task: asyncio.Task | None = None
_close_tasks: set[asyncio.Task] = set()  # held so they are not garbage collected


async def _subscribe_loop(instance_id: str) -> None:
    """Main subscriber loop. Auto-reconnects on failure."""
    import redis.asyncio as aioredis

    from .redis_client import get_redis_url

    url = get_redis_url()
    if not url:
        return

    while True:
        r = None
        pubsub = None
        try:
            r = aioredis.from_url(url, decode_responses=True, socket_connect_timeout=5)
            pubsub = r.pubsub()
            await pubsub.subscribe("ck:ws:broadcast", "ck:ws:cancel", "ck:ws:close_user", "ck:ws:refresh_org")
            logger.info("Redis pub/sub subscriber connected")

            async for raw_message in pubsub.listen():
                if raw_message["type"] != "message":
                    continue

                channel = raw_message["channel"]
                try:
                    data = json.loads(raw_message["data"])
                except (json.JSONDecodeError, TypeError):
                    continue

                if channel == "ck:ws:broadcast":
                    await _relay_broadcast(data, instance_id)

                elif channel == "ck:ws:cancel":
                    _handle_cancel(data)

                elif channel == "ck:ws:close_user":
                    await _handle_close_user(data)

                elif channel == "ck:ws:refresh_org":
                    _handle_refresh_org(data)

        except asyncio.CancelledError:
            logger.info("Redis pub/sub subscriber shutting down")
            try:
                if pubsub:
                    await pubsub.unsubscribe()
                if r:
                    await r.aclose()
            except Exception:
                pass
            return
        except Exception:
            logger.warning("Redis pub/sub subscriber disconnected, reconnecting in 2s", exc_info=True)
            try:
                if r:
                    await r.aclose()
            except Exception:
                pass
            await asyncio.sleep(2)


async def _relay_broadcast(data: dict, instance_id: str) -> None:
    """Deliver another instance's event to the local connections subscribed to it."""
    from .ws import manager

    if data.get("instance_id") == instance_id:
        return  # echo suppression

    msg = data.get("message")
    if msg is None:
        return

    topics = data.get("topics") or []
    if data.get("admin_only"):
        await manager._broadcast_admin_only(msg, topics)
    else:
        await manager._broadcast(msg, data.get("org_id"), topics)


def _handle_cancel(data: dict) -> None:
    """Handle cross-instance job cancellation."""
    job_id = data.get("job_id")
    if not job_id:
        return
    from .worker import cancel_local_job

    if cancel_local_job(job_id):
        logger.info(f"Cross-instance cancel: job {job_id} flagged on local worker")


async def _handle_close_user(data: dict) -> None:
    """Close local WebSockets for a ban or password change on another replica."""
    if not isinstance(data, dict):
        return
    user_id = data.get("user_id")
    if not user_id:
        return
    raw_code = data.get("code", 4003)
    code = raw_code if isinstance(raw_code, int) else 4003
    from .ws import manager

    # Not awaited: a slow client must not delay the subscriber's other messages.
    task = asyncio.create_task(manager.close_user(user_id, code, str(data.get("keep_session") or "")))
    _close_tasks.add(task)
    task.add_done_callback(_close_tasks.discard)


def _handle_refresh_org(data: dict) -> None:
    """Reload cached org_ids for affected users after org delete or restore."""
    if not isinstance(data, dict):
        return
    user_ids = data.get("user_ids")
    if not isinstance(user_ids, list) or not user_ids:
        return
    from .ws import manager

    manager.refresh_org_members_local([str(u) for u in user_ids])


async def start_subscriber() -> None:
    """Start the pub/sub subscriber as a background task."""
    global _subscriber_task
    from .redis_client import is_redis_configured
    from .ws import _INSTANCE_ID

    if not is_redis_configured():
        return

    _subscriber_task = asyncio.create_task(
        _subscribe_loop(_INSTANCE_ID),
        name="redis-pubsub-subscriber",
    )
    logger.info(f"Redis pub/sub subscriber started (instance {_INSTANCE_ID[:8]})")


async def stop_subscriber() -> None:
    """Stop the subscriber task gracefully."""
    global _subscriber_task
    if _subscriber_task is not None and not _subscriber_task.done():
        _subscriber_task.cancel()
        try:
            await _subscriber_task
        except asyncio.CancelledError:
            pass
        _subscriber_task = None
        logger.info("Redis pub/sub subscriber stopped")
