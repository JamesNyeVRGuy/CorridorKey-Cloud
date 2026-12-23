"""Topic subscriptions on /ws: what each connection receives."""

import ast
import asyncio
import json
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.project import sanitize_stem
from web.api import auth, redis_client, redis_pubsub, ws, ws_topics

API_DIR = Path(ws.__file__).parent

# Frames about the connection itself. They are not events and have no topic.
CONTROL_TYPES = {"ready", "subscribed"}


class FakeSocket:
    def __init__(self):
        self.received: list[dict] = []

    async def accept(self):
        pass

    async def send_text(self, payload):
        self.received.append(json.loads(payload))

    def types(self):
        return [m["type"] for m in self.received]


@pytest.fixture
def manager(monkeypatch):
    manager = ws.ConnectionManager()
    monkeypatch.setattr(ws, "manager", manager)
    monkeypatch.setattr(redis_client, "is_redis_configured", lambda: False)
    return manager


def _emit(manager, send):
    """Run one of the thread-safe send_* calls and let its delivery finish."""

    async def run():
        manager.set_loop(asyncio.get_running_loop())
        await asyncio.to_thread(send)
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(run())


def _connect(manager, *topics, org_ids=("o1",), is_admin=False) -> FakeSocket:
    sock = FakeSocket()
    asyncio.run(manager.connect(sock, org_ids=list(org_ids), is_admin=is_admin))
    if topics:
        manager.subscribe(sock, list(topics))
    return sock


def test_only_subscribed_topics_are_delivered(manager):
    jobs = _connect(manager, "jobs")
    nodes = _connect(manager, "nodes")
    silent = _connect(manager)
    silent_admin = _connect(manager, is_admin=True)
    _emit(manager, lambda: manager.send_job_status("j1", "running", org_id="o1", clip_name="a"))
    _emit(manager, lambda: manager.send_node_offline("n1", org_id="o1"))
    assert jobs.types() == ["job:status"]
    assert nodes.types() == ["node:offline"]
    assert silent.received == silent_admin.received == []


def test_clips_are_isolated(manager):
    a = _connect(manager, "clip:a")
    b = _connect(manager, "clip:b")
    _emit(manager, lambda: manager.send_job_progress("j1", "a", 1, 2, org_id="o1"))
    _emit(manager, lambda: manager.send_job_warning("j1", "slow", org_id="o1", clip_name="a"))
    _emit(manager, lambda: manager.send_clip_state_changed("a", "READY", org_id="o1"))
    _emit(manager, lambda: manager.send_clip_deleted("b", org_id="o1"))
    assert a.types() == ["job:progress", "job:warning", "clip:state_changed"]
    assert b.types() == ["clip:deleted"]


def test_an_event_matching_two_topics_is_sent_once(manager):
    sock = _connect(manager, "jobs", "uploads", "clip:a")
    _emit(manager, lambda: manager.send_upload_progress("j1", "a", "fg", 10, 1, org_id="o1"))
    assert sock.types() == ["job:upload_progress"]


def test_topics_never_cross_orgs(manager):
    outsider = _connect(manager, "jobs", "clip:a", "nodes", org_ids=("o2",))
    orgless = _connect(manager, "jobs", "clip:a", "nodes", org_ids=())
    _emit(manager, lambda: manager.send_job_status("j1", "running", org_id="o1", clip_name="a"))
    _emit(manager, lambda: manager.send_node_offline("n1", org_id="o1"))
    assert outsider.received == orgless.received == []


def test_system_events_stay_admin_only(manager):
    member = _connect(manager, "system")
    admin = _connect(manager, "system", is_admin=True)
    _emit(manager, lambda: manager.send_vram_update({"total": 1}))
    assert member.received == []
    assert admin.types() == ["vram:update"]


def test_subscribe_replaces_and_unsubscribe_removes(manager):
    sock = _connect(manager, "jobs", "nodes")
    assert manager.subscribe(sock, ["nodes", "clip:a"]) == ["clip:a", "nodes"]
    assert manager.unsubscribe(sock, ["nodes", "uploads"]) == ["clip:a"]
    assert manager.subscribe(sock, []) == []


@pytest.mark.parametrize(
    "topic",
    ["", "admin", "org:o1", "*", "clip:", "clip:" + "x" * 101, "JOBS", 5, None, ["jobs"]]
    + [f"clip:{name}" for name in ("a b", "a/b", "a\\b", "..", "a.mp4", "a:b", "a*", "a\n", "a\x00", "a\u202eb")],
)
def test_invalid_topics_are_dropped(manager, topic):
    sock = _connect(manager)
    assert manager.subscribe(sock, [topic, "jobs"]) == ["jobs"]


@pytest.mark.parametrize("requested", [None, "jobs", {"jobs": 1}])
def test_topics_must_be_a_list(manager, requested):
    assert manager.subscribe(_connect(manager, "jobs"), requested) == []


def test_limits(manager):
    sock = _connect(manager)
    assert manager.subscribe(sock, ["clip:" + "x" * 100]) == ["clip:" + "x" * 100]
    many = [f"clip:{i}" for i in range(200)]
    assert len(manager.subscribe(sock, many + many)) == ws_topics.MAX_TOPICS_PER_CONNECTION


@pytest.mark.parametrize(
    "filename",
    ["My Shot (final).v2.mov", "Étude-été 01.mp4", "撮影_テスト.mov", "x" * 200 + ".mp4"],
)
def test_names_the_app_creates_are_accepted(filename):
    stem = sanitize_stem(filename)
    for name in (stem, f"{stem}_12", f"261223_120000_abc123_{stem}"):
        assert ws_topics.is_valid_topic(f"clip:{name}"), name


@pytest.mark.parametrize(
    "data",
    [None, "a", ["a"], 7, {"clip_name": 7}, {"clip_name": ["a"]}, {"clip_name": {"a": 1}}],
)
def test_malformed_data_keeps_the_other_topics(data):
    assert ws_topics.topics_for({"type": "job:status", "data": data}) == ["jobs"]


@pytest.mark.parametrize("message", [{}, {"type": None}, {"type": ["job:status"]}, {"type": {}}])
def test_malformed_type_has_no_topics(message):
    assert ws_topics.topics_for(message) == []


def test_malformed_data_is_logged_once_at_debug(monkeypatch, caplog):
    monkeypatch.setattr(ws_topics, "_logged_malformed", False)
    with caplog.at_level(logging.DEBUG, logger=ws_topics.__name__):
        ws_topics.topics_for({"type": "job:status", "data": {"clip_name": None}})
        assert caplog.records == []
        for data in (None, {"clip_name": 7}):
            ws_topics.topics_for({"type": "job:status", "data": data})
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


def test_malformed_events_are_still_delivered(manager, monkeypatch):
    published: list[dict] = []

    class FakeRedis:
        def publish(self, _channel, payload):
            published.append(json.loads(payload))

    monkeypatch.setattr(redis_client, "is_redis_configured", lambda: True)
    monkeypatch.setattr(redis_client, "get_redis", FakeRedis)
    sock = _connect(manager, "jobs")
    _emit(manager, lambda: manager.broadcast_sync({"type": "job:progress", "data": None}))
    assert sock.types() == ["job:progress"]
    assert [p["topics"] for p in published] == [["jobs"]]


def test_protocol(manager, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    app = FastAPI()
    app.websocket("/ws")(ws.websocket_endpoint)
    with TestClient(app).websocket_connect("/ws") as sock:
        assert sock.receive_json()["type"] == "ready"
        for ignored in ("nonsense", "[]", '{"type": "auth", "token": ""}'):
            sock.send_text(ignored)
        sock.send_json({"type": "subscribe", "topics": ["jobs", "bogus"]})
        assert sock.receive_json() == {"type": "subscribed", "data": {"topics": ["jobs"]}}
        sock.send_json({"type": "unsubscribe", "topics": ["jobs"]})
        assert sock.receive_json() == {"type": "subscribed", "data": {"topics": []}}


def test_cross_replica_events_are_filtered_by_the_receiver(manager, monkeypatch):
    published: list[str] = []

    class FakeRedis:
        def publish(self, channel, payload):
            assert channel == "ck:ws:broadcast"
            published.append(payload)

    monkeypatch.setattr(redis_client, "is_redis_configured", lambda: True)
    monkeypatch.setattr(redis_client, "get_redis", FakeRedis)

    # The publishing replica has no sockets of its own.
    manager.send_job_status("j1", "running", org_id="o1", clip_name="a")
    manager.send_vram_update({"total": 1})
    status, vram = (json.loads(p) for p in published)
    assert status["topics"] == ["jobs", "clip:a"]
    assert vram["topics"] == ["system"]

    clip_a = _connect(manager, "clip:a", "system")
    clip_b = _connect(manager, "clip:b", "nodes")
    other_org = _connect(manager, "jobs", org_ids=("o2",))
    admin = _connect(manager, "system", is_admin=True)

    async def relay(instance_id):
        for envelope in (status, vram):
            await redis_pubsub._relay_broadcast(envelope, instance_id)

    asyncio.run(relay(status["instance_id"]))  # our own echo
    assert clip_a.received == admin.received == []

    asyncio.run(relay("another-instance"))
    assert clip_a.types() == ["job:status"]
    assert clip_b.received == other_org.received == []
    assert admin.types() == ["vram:update"]


def _emitted_types() -> set[str]:
    """Types of every {"type": ..., "data": ...} message built in web/api."""
    found: set[str] = set()
    for path in API_DIR.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Dict):
                continue
            entries = {k.value: v for k, v in zip(node.keys, node.values, strict=True) if isinstance(k, ast.Constant)}
            if {"type", "data"} <= entries.keys():
                value = entries["type"]
                assert isinstance(value, ast.Constant), f"{path.name}:{node.lineno}: event type must be a literal"
                found.add(value.value)
    return found


def test_every_event_type_has_a_topic():
    assert _emitted_types() - CONTROL_TYPES == set(ws_topics.EVENT_TOPICS)
    for event_type in ws_topics.EVENT_TOPICS:
        topics = ws_topics.topics_for({"type": event_type, "data": {"clip_name": "a"}})
        assert topics and all(ws_topics.is_valid_topic(t) for t in topics), event_type


def test_an_unlisted_type_reaches_nobody(manager):
    sock = _connect(manager, *ws_topics.FIXED_TOPICS, is_admin=True)
    _emit(manager, lambda: manager.broadcast_sync({"type": "new:event", "data": {}}))
    assert sock.received == []
