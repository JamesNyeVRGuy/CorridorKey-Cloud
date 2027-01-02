"""Background retry loop for waiting credit charges (CKC-148).

When a job finishes, its org debit and node credit are saved next to the
job transition in the queue (``ck:settlements`` in Redis). The request tries
to settle at once; this loop settles anything left behind by a database
error or an API crash, and deletes ledger rows older than 90 days that are
no longer waiting.

When nothing is waiting, one replica per interval makes a single Redis read.
"""

from __future__ import annotations

import logging
import threading
import time

from .distributed import run_once_per_interval

logger = logging.getLogger(__name__)

_SETTLEMENT_INTERVAL = 60
_SETTLEMENT_STARTUP_DELAY = 15
_STALE_WARNING_SECONDS = 3600
_PRUNE_INTERVAL = 24 * 3600
_RETENTION_DAYS = 90


def sweep_pending_settlements(queue, *, now: float | None = None) -> dict[str, int]:
    """Try to settle every waiting charge, oldest first.

    A failure on one charge is logged and leaves it waiting without blocking
    the others. Does not touch Postgres when nothing is waiting.
    """
    waiting = queue.pending_settlements()
    if not waiting:
        return {"pending": 0, "settled": 0, "already_settled": 0, "failed": 0}

    from .gpu_credits import settle

    ts = time.time() if now is None else now
    settled = 0
    already_settled = 0
    failed = 0
    for charge in waiting:
        sid = charge.get("id")
        job_id = charge.get("job_id")
        age = ts - float(charge.get("created_at") or ts)
        if age > _STALE_WARNING_SECONDS:
            logger.warning("Credit settlement %s for job %s has been waiting %.0fs", sid, job_id, age)
        try:
            won = settle(charge)
        except Exception:
            failed += 1
            logger.exception(
                "Retry failed for credit settlement %s (job %s, debit=%s %.1fs, credit=%s %.1fs)",
                sid,
                job_id,
                charge.get("debit_org"),
                float(charge.get("debit_seconds") or 0.0),
                charge.get("credit_org"),
                float(charge.get("credit_seconds") or 0.0),
            )
            continue
        if won:
            settled += 1
        else:
            already_settled += 1
        try:
            queue.remove_settlement(sid)
        except Exception:
            failed += 1
            logger.exception("Settled credit charge %s (job %s) but failed to remove it from queue", sid, job_id)
    return {"pending": len(waiting), "settled": settled, "already_settled": already_settled, "failed": failed}


def prune_old_settlements(queue, *, keep_days: int = _RETENTION_DAYS) -> int:
    """Delete ledger rows older than *keep_days*, never touching still-waiting charges."""
    from .gpu_credits import prune_settlements

    exclude_ids = {str(item["id"]) for item in queue.pending_settlements() if item.get("id")}
    return prune_settlements(keep_days=keep_days, exclude_ids=exclude_ids)


def settlement_loop(queue, stop_event: threading.Event) -> None:
    """Background thread: retry waiting credit settlements on interval."""
    logger.info("Credit settlement daemon started (interval=%ds)", _SETTLEMENT_INTERVAL)
    stop_event.wait(_SETTLEMENT_STARTUP_DELAY)
    last_prune = time.monotonic() - _PRUNE_INTERVAL
    while not stop_event.is_set():
        try:
            run_once_per_interval("credit-settlement", _SETTLEMENT_INTERVAL, lambda: sweep_pending_settlements(queue))
        except Exception:
            logger.exception("Credit settlement sweep failed")
        if time.monotonic() - last_prune >= _PRUNE_INTERVAL:
            try:
                run_once_per_interval("credit-settlement-prune", _PRUNE_INTERVAL, lambda: prune_old_settlements(queue))
                last_prune = time.monotonic()
            except Exception:
                logger.exception("Credit settlement cleanup failed")
        stop_event.wait(_SETTLEMENT_INTERVAL)


def start_settlement_scheduler(queue, stop_event: threading.Event) -> threading.Thread:
    """Start the credit settlement daemon thread."""
    thread = threading.Thread(
        target=settlement_loop,
        args=(queue, stop_event),
        daemon=True,
        name="credit-settlement-scheduler",
    )
    thread.start()
    return thread
