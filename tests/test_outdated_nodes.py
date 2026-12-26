"""Nodes without the v2 models must not be given jobs, with either node state backend."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import fakeredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import version
from web.api.routes import nodes as nodes_routes

V1_BUILD = 1781895601  # last node image before v2
V2_BUILD = version.OLDEST_SUPPORTED_NODE_BUILD


class _Queue:
    def __init__(self):
        self.claims = []

    def claim_job(self, node_id, **_kwargs):
        self.claims.append(node_id)
        return None


@pytest.fixture(params=["memory", "redis"])
def server(request, monkeypatch):
    if request.param == "redis":
        from web.api import redis_state

        client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        monkeypatch.setattr(redis_state, "get_redis", lambda: client)
        state = redis_state.RedisNodeState()
    else:
        from web.api.state import InMemoryNodeState

        state = InMemoryNodeState()
    queue = _Queue()
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: state)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(nodes_routes, "_check_node_auth", lambda _request: None)
    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda _request, _node_id: None)
    monkeypatch.setattr(nodes_routes, "_get_node_owner_id", lambda _request, _node_id: None)
    monkeypatch.setattr(nodes_routes, "_restore_node_config", lambda _node: None)
    monkeypatch.setattr(nodes_routes.manager, "send_node_update", lambda *_a, **_k: None)
    monkeypatch.setattr(version, "MIN_NODE_BUILD", V2_BUILD)
    app = FastAPI()
    app.include_router(nodes_routes.router)
    return SimpleNamespace(http=TestClient(app), queue=queue)


def _register(server, build, agent="abc"):
    r = server.http.post(
        "/api/nodes/register",
        json={
            "node_id": "n1",
            "name": "n1",
            "host": "h",
            "vram_total_gb": 24,
            "security": {"build_number": build, "agent_version": agent},
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["version_match"]


def _poll(server):
    r = server.http.get("/api/nodes/n1/next-job")
    assert r.status_code == 200, r.text
    return r.json()


def test_v1_node_gets_no_jobs_until_it_updates(server):
    assert _register(server, V1_BUILD) is False
    assert _poll(server) == {"job": None, "reason": "outdated"}
    assert server.queue.claims == []

    # The same node after its image was updated.
    assert _register(server, V2_BUILD) is True
    assert _poll(server) == {"job": None}
    assert server.queue.claims == ["n1"]

    # And back again: a re-register must not keep the old answer.
    assert _register(server, V1_BUILD) is False
    assert _poll(server)["reason"] == "outdated"


@pytest.fixture
def reload_version(monkeypatch):
    def load(**env):
        for key in ("CK_BUILD_NUMBER", "CK_BUILD_COMMIT", "CK_MIN_NODE_BUILD"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return importlib.reload(version)

    yield load
    monkeypatch.undo()
    importlib.reload(version)


def test_a_newer_server_keeps_accepting_v2_nodes(reload_version):
    v = reload_version(CK_BUILD_NUMBER=str(V2_BUILD + 10**7), CK_BUILD_COMMIT="abc")
    assert v.node_version_ok(V2_BUILD, "older")
    assert not v.node_version_ok(V1_BUILD, "older")
    assert not v.node_version_ok(0, "")
    assert not v.node_version_ok(0, "unknown")
    assert v.node_version_ok(0, v.VERSION_STRING)


def test_minimum_can_be_raised_or_turned_off(reload_version):
    build = str(V2_BUILD + 10)
    raised = reload_version(CK_BUILD_NUMBER=build, CK_BUILD_COMMIT="abc", CK_MIN_NODE_BUILD=build)
    assert not raised.node_version_ok(V2_BUILD, "x")
    off = reload_version(CK_BUILD_NUMBER=build, CK_BUILD_COMMIT="abc", CK_MIN_NODE_BUILD="0")
    assert off.node_version_ok(V1_BUILD, "x")
