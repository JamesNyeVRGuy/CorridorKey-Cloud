"""Which topics each WebSocket event belongs to, and which topics a client may ask for.

A connection only receives events that share a topic with its subscription.
Topics narrow delivery within what the connection may already see: the org and
admin checks in ws.py apply regardless of what is subscribed.
"""

from __future__ import annotations

import logging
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
MAX_CLIP_NAME_LENGTH = 255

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
    """Topics of an outgoing event. An unlisted type has none, so nobody receives it."""
    event_type = message.get("type", "")
    if event_type not in EVENT_TOPICS:
        logger.warning("WebSocket event type %r has no topic, not delivered", event_type)
        return []
    clip_name = message.get("data", {}).get("clip_name")
    topics: list[str] = []
    for topic in EVENT_TOPICS[event_type]:
        if topic != CLIP:
            topics.append(topic)
        elif clip_name:
            topics.append(CLIP_PREFIX + clip_name)
    return topics


def is_valid_topic(topic: object) -> bool:
    if not isinstance(topic, str):
        return False
    if topic in FIXED_TOPICS:
        return True
    return topic.startswith(CLIP_PREFIX) and 0 < len(topic) - len(CLIP_PREFIX) <= MAX_CLIP_NAME_LENGTH


def valid_topics(requested: object) -> list[str]:
    """The usable topics of a client request, without duplicates, in request order."""
    if not isinstance(requested, list):
        return []
    return list(dict.fromkeys(t for t in requested if is_valid_topic(t)))
