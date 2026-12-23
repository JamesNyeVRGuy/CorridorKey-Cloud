"""Which topics each WebSocket event belongs to, and which topics a client may ask for.

A connection only receives events that share a topic with its subscription.
Topics narrow delivery within what the connection may already see: the org and
admin checks in ws.py apply regardless of what is subscribed.
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

JOBS = "jobs"
UPLOADS = "uploads"
NODES = "nodes"
SYSTEM = "system"
CLIP_PREFIX = "clip:"
# Stands for "clip:<data.clip_name>" in EVENT_TOPICS
CLIP = "clip:*"

FIXED_TOPICS = frozenset({JOBS, UPLOADS, NODES, SYSTEM})

MAX_TOPICS_PER_CONNECTION = 50
# The characters backend.project.sanitize_stem leaves in a clip name. It cuts to
# 60; the cap leaves room for dedupe suffixes and for single-clip projects, whose
# name carries a timestamp prefix. A folder placed on disk by hand can fall
# outside this: its events then arrive through the other topics only.
CLIP_NAME = re.compile(r"[\w\-]+")
MAX_CLIP_NAME_LENGTH = 100

_logged_malformed = False

# Every event type the server emits must be listed here (see tests/test_ws_topics.py).
EVENT_TOPICS: dict[str, tuple[str, ...]] = {
    "job:progress": (JOBS, CLIP),
    "job:status": (JOBS, CLIP),
    "job:warning": (JOBS, CLIP),
    "job:upload_progress": (JOBS, UPLOADS, CLIP),
    "clip:state_changed": (JOBS, CLIP),
    "clip:deleted": (JOBS, CLIP),
    "node:update": (NODES,),
    "node:offline": (NODES,),
    "vram:update": (SYSTEM,),
}


def topics_for(message: dict[str, Any]) -> list[str]:
    """Topics of an outgoing event. An unlisted type has none, so nobody receives it.

    Never raises: an event with unusable data keeps its non-clip topics.
    """
    event_type = message.get("type")
    if not isinstance(event_type, str) or event_type not in EVENT_TOPICS:
        logger.warning("WebSocket event type %r has no topic, not delivered", event_type)
        return []
    data = message.get("data")
    clip_name = data.get("clip_name") if isinstance(data, dict) else None
    # A missing clip name is normal: not every job is found when it reports.
    if not isinstance(data, dict) or not isinstance(clip_name, str | None):
        _log_malformed(event_type)
        clip_name = None
    topics: list[str] = []
    for topic in EVENT_TOPICS[event_type]:
        if topic != CLIP:
            topics.append(topic)
        elif clip_name:
            topics.append(CLIP_PREFIX + clip_name)
    return topics


def _log_malformed(event_type: str) -> None:
    global _logged_malformed
    if not _logged_malformed:
        _logged_malformed = True
        logger.debug("WebSocket event %r has malformed data, no clip topic", event_type)


def is_valid_topic(topic: object) -> bool:
    if not isinstance(topic, str):
        return False
    if topic in FIXED_TOPICS:
        return True
    if not topic.startswith(CLIP_PREFIX):
        return False
    name = topic[len(CLIP_PREFIX) :]
    return len(name) <= MAX_CLIP_NAME_LENGTH and CLIP_NAME.fullmatch(name) is not None


def valid_topics(requested: object) -> list[str]:
    """The usable topics of a client request, without duplicates, in request order."""
    if not isinstance(requested, list):
        return []
    return list(dict.fromkeys(t for t in requested if is_valid_topic(t)))
