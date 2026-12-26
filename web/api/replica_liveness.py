"""API replica liveness heartbeats and local-claimer helpers.

With Redis configured, every API replica claims local jobs as
``local:<INSTANCE_ID>`` and keeps ``ck:api:<INSTANCE_ID>:alive`` renewed.
If a replica crashes or is killed, the key expires and the reaper on another
replica releases its orphaned jobs.

Without Redis, local claims remain ``"local"`` and heartbeats are no-ops.
"""

from __future__ import annotations

import logging
import threading
import time

from backend.job_queue import LOCAL_CLAIMER, LOCAL_CLAIMER_PREFIX, is_local_claimer

from . import distributed

logger = logging.getLogger(__name__)

HEARTBEAT_TTL = 60  # seconds
HEARTBEAT_INTERVAL = 20  # seconds

__all__ = [
    "HEARTBEAT_INTERVAL",
    "HEARTBEAT_TTL",
    "LOCAL_CLAIMER",
    "LOCAL_CLAIMER_PREFIX",
    "api_alive_key",
    "delete_heartbeat",
    "is_local_claimer",
    "is_replica_alive",
    "local_claimer_id",
    "local_instance_id",
    "start_heartbeat",
]


def api_alive_key(instance_id: str) -> str:
    """Redis key recording that an API replica is alive."""
    return f"ck:api:{instance_id}:alive"


def local_claimer_id() -> str:
    """Claimer ID for this process's local worker."""
    if distributed.shared_client() is not None:
        return f"{LOCAL_CLAIMER_PREFIX}{distributed.INSTANCE_ID}"
    return LOCAL_CLAIMER


def local_instance_id(claimer_id: str | None) -> str | None:
    """Extract the replica instance ID from ``local:<id>``, or None for legacy ``local``."""
    if claimer_id and claimer_id.startswith(LOCAL_CLAIMER_PREFIX):
        instance_id = claimer_id[len(LOCAL_CLAIMER_PREFIX) :]
        return instance_id or None
    return None


def is_replica_alive(instance_id: str, client=None) -> bool:
    """Return whether ``ck:api:<instance_id>:alive`` currently exists in Redis.

    Redis errors are propagated so callers can avoid reaping live jobs during
    a transient outage.
    """
    if client is None:
        client = distributed.shared_client()
    if client is None:
        return True
    return bool(client.exists(api_alive_key(instance_id)))


def start_heartbeat(stop_event: threading.Event) -> threading.Thread | None:
    """Write the initial liveness key and spawn the renewal daemon thread.

    The initial write happens synchronously before returning so the worker
    thread cannot claim a job before the key exists. No-op without Redis.
    """
    client = distributed.shared_client()
    if client is None:
        return None
    instance_id = distributed.INSTANCE_ID
    key = api_alive_key(instance_id)
    client.set(key, "1", ex=HEARTBEAT_TTL)

    def _loop() -> None:
        last_ok = time.monotonic()
        warned_expiry = False
        while not stop_event.wait(HEARTBEAT_INTERVAL):
            try:
                current = distributed.shared_client()
                if current is None:
                    continue
                current.set(key, "1", ex=HEARTBEAT_TTL)
                if warned_expiry:
                    logger.warning(
                        "Replica heartbeat restored for %s after %.0fs without Redis; "
                        "in-flight local jobs may have been reaped and re-run elsewhere",
                        instance_id,
                        time.monotonic() - last_ok,
                    )
                    warned_expiry = False
                last_ok = time.monotonic()
            except Exception:
                gap = time.monotonic() - last_ok
                if gap >= HEARTBEAT_TTL and not warned_expiry:
                    warned_expiry = True
                    logger.warning(
                        "Replica heartbeat for %s has not renewed for %.0fs (TTL %ds); "
                        "other replicas may reap and re-run its local jobs",
                        instance_id,
                        gap,
                        HEARTBEAT_TTL,
                        exc_info=True,
                    )
                else:
                    logger.debug("Replica heartbeat renewal failed for %s", instance_id, exc_info=True)

    thread = threading.Thread(target=_loop, daemon=True, name="replica-heartbeat")
    thread.start()
    return thread


def delete_heartbeat(client=None) -> None:
    """Best-effort removal of this replica's liveness key on graceful shutdown."""
    try:
        if client is None:
            client = distributed.shared_client()
        if client is None:
            return
        client.delete(api_alive_key(distributed.INSTANCE_ID))
    except Exception:
        logger.debug("Failed to delete replica heartbeat key", exc_info=True)
