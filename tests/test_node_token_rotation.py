"""Node token rotation: the server endpoint and the agent."""

from __future__ import annotations

import json
import os
import stat
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import node_tokens
from web.api.auth import UserContext
from web.api.routes import nodes as nodes_routes
from web.api.routes import nodes_mgmt as mgmt_routes
from web.node import agent as agent_mod
from web.node import token_state as state_mod
from web.node.agent import NodeAgent
from web.node.token_state import TokenState

REGISTER = {"name": "n", "host": "h", "gpu_name": "g", "vram_total_gb": 24, "vram_free_gb": 24}
DAY = 24 * 3600


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def time(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(node_tokens, "time", clock)
    return clock


@pytest.fixture
def store(monkeypatch, clock):
    store = node_tokens.NodeTokenStore()
    monkeypatch.setattr(node_tokens, "_store", store)
    orgs = SimpleNamespace(get_org=lambda org_id, **_: org_id, list_deleted_orgs=lambda: [])
    monkeypatch.setattr("web.api.orgs.get_org_store", lambda: orgs)
    monkeypatch.setattr(mgmt_routes, "get_node_token_store", lambda: store)
    return store


@pytest.fixture
def audit(monkeypatch):
    events = []
    monkeypatch.setattr("web.api.audit.audit_log", lambda action, **kw: events.append((action, kw)))
    return events


class _NodeState:
    def __init__(self):
        self.nodes = {}

    def get_node(self, node_id):
        return self.nodes.get(node_id)

    def list_nodes(self):
        return list(self.nodes.values())

    def register(self, info):
        self.nodes[info.node_id] = info

    def update_node(self, node_id, node):
        self.nodes[node_id] = node

    def unregister(self, node_id, dismiss=False):
        self.nodes.pop(node_id, None)


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "")
    monkeypatch.setattr(nodes_routes, "_is_user_banned", lambda _owner: False)
    monkeypatch.setattr("web.api.auth.is_banned", lambda _owner: False)
    monkeypatch.setattr("web.api.auth.AUTH_ENABLED", True)
    state = _NodeState()
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: state)
    app = FastAPI()
    app.include_router(nodes_routes.router)
    return TestClient(app)


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _register(client, token):
    return client.post("/api/nodes/register", headers=_h(token), json={**REGISTER, "node_id": "node-1"})


def _ok(client, token):
    return client.get("/api/nodes/node-1/logs", headers=_h(token)).status_code


def _rotate(client, token):
    return client.post("/api/nodes/node-1/rotate-token", headers=_h(token))


@pytest.fixture
def node(client, store):
    """A registered node's token."""
    token = store.generate("org-a", "box", "user-a").token
    assert _register(client, token).status_code == 200
    return token


# --- Server --------------------------------------------------------------------------------


def test_register_says_when_to_rotate(client, store, clock, monkeypatch):
    record = store.generate("org-a", "box", "user-a")
    assert _register(client, record.token).json()["token_rotate_after"] == record.created_at + 30 * DAY
    monkeypatch.setenv("CK_NODE_TOKEN_ROTATE_DAYS", "0")
    assert _register(client, record.token).json()["token_rotate_after"] is None


def test_old_token_works_during_grace_then_is_rejected_and_audited(client, store, clock, audit, node):
    reply = _rotate(client, node)
    assert reply.status_code == 200
    new = reply.json()["token"]
    assert new != node and reply.json()["rotate_after"] == clock.now + 30 * DAY

    successor = store.validate(new)
    assert (successor.org_id, successor.node_id, successor.label, successor.created_by) == (
        "org-a",
        "node-1",
        "box",
        "user-a",
    )
    assert _ok(client, new) == 200 and _register(client, new).status_code == 200
    clock.now += 599
    assert _ok(client, node) == 200
    assert not audit or audit[-1][0] == "node_token.rotated"

    clock.now += 2
    for _ in range(3):
        assert _ok(client, node) == 401
    reuse = [kw for action, kw in audit if action == "node_token.used_after_rotation"]
    assert len(reuse) == 1 and reuse[0]["details"]["token_preview"] == node[:8]
    clock.now += 3600
    assert _ok(client, node) == 401
    assert [a for a, _ in audit].count("node_token.used_after_rotation") == 2
    assert _ok(client, new) == 200


def test_grace_period_is_configurable(client, store, clock, monkeypatch, node):
    monkeypatch.setenv("CK_NODE_TOKEN_ROTATION_GRACE_SECONDS", "5")
    assert _rotate(client, node).status_code == 200
    clock.now += 6
    assert _ok(client, node) == 401


def test_lost_reply_can_be_retried_without_extending_the_grace(client, store, clock, node):
    lost = _rotate(client, node).json()["token"]
    clock.now += 300
    assert _register(client, node).status_code == 200  # an unused successor does not block the node
    new = _rotate(client, node).json()["token"]
    assert store.validate(lost) is None
    assert _ok(client, new) == 200
    clock.now += 301
    assert _ok(client, node) == 401


def test_replaced_token_cannot_displace_a_successor_in_use(client, store, node):
    new = _rotate(client, node).json()["token"]
    assert _ok(client, new) == 200
    assert _rotate(client, node).status_code == 409
    assert _ok(client, new) == 200


def test_rotation_needs_a_bound_token_for_that_node(client, store, monkeypatch, node):
    unbound = store.generate("org-a", "other", "user-a").token
    assert _rotate(client, unbound).status_code == 403
    assert client.post("/api/nodes/node-2/rotate-token", headers=_h(node)).status_code == 403
    monkeypatch.setattr("web.api.auth.AUTH_ENABLED", False)
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "fake-shared")
    assert _rotate(client, "fake-shared").status_code == 403


@pytest.mark.parametrize("which", [0, 1, 2])
def test_revoking_any_token_in_a_chain_revokes_them_all(client, store, node, which):
    chain = [node]
    for _ in range(2):
        chain.append(_rotate(client, chain[-1]).json()["token"])
        assert _ok(client, chain[-1]) == 200
    unrelated = store.generate("org-a", "other", "user-a").token

    assert store.revoke(node_tokens.hash_token(chain[which]))
    assert [store.validate(t) for t in chain] == [None, None, None]
    assert store.validate(unrelated) is not None


def test_removing_a_node_revokes_tokens_still_in_grace(client, store, monkeypatch, node):
    new = _rotate(client, node).json()["token"]
    monkeypatch.setattr(mgmt_routes, "_require_node_access", lambda *_a, **_k: SimpleNamespace(org_id="org-a"))
    monkeypatch.setattr(mgmt_routes, "get_node_state", _NodeState)
    app = FastAPI()
    app.include_router(mgmt_routes.router)
    assert TestClient(app).delete("/api/farm/node-1").status_code == 200
    assert store.validate(node) is None
    assert store.validate(new) is not None


def test_listing_shows_the_grace_period_and_then_drops_the_old_token(client, store, clock, monkeypatch, node):
    new = _rotate(client, node).json()["token"]
    viewer = UserContext(user_id="u-0", email="p@example.com", tier="platform_admin")
    monkeypatch.setattr(mgmt_routes, "get_current_user", lambda _req: viewer)
    orgs = SimpleNamespace(list_orgs=lambda: [SimpleNamespace(org_id="org-a")])
    monkeypatch.setattr(mgmt_routes, "get_org_store", lambda: orgs)
    app = FastAPI()
    app.include_router(mgmt_routes.router)

    def listed():
        rows = TestClient(app).get("/api/farm/tokens").json()["tokens"]
        return {row["token_preview"][:8]: row["expires_at"] for row in rows}

    assert listed() == {node[:8]: clock.now + 600, new[:8]: None}
    clock.now += 601
    assert listed() == {new[:8]: None}


def test_max_age_is_off_by_default(client, store, clock, node):
    clock.now += 3650 * DAY
    assert _ok(client, node) == 200


def test_max_age_refuses_only_tokens_that_never_rotated(client, store, clock, monkeypatch, node):
    rotated = _rotate(client, node).json()["token"]
    stale = store.generate("org-a", "stale", "user-a").token
    monkeypatch.setenv("CK_NODE_TOKEN_MAX_AGE_DAYS", "90")
    clock.now += 89 * DAY
    assert store.validate(stale) is not None
    clock.now += 2 * DAY
    assert store.validate(stale) is None
    assert _ok(client, rotated) == 200


# --- Agent ---------------------------------------------------------------------------------


def test_new_token_is_saved_privately_and_overrides_the_env_token(tmp_path, monkeypatch):
    state = TokenState("fake-env-token", str(tmp_path / "s"))
    state.replace("fake-rotated-token", 123.0)
    assert state.get() == "fake-rotated-token" and state.rotate_after == 123.0
    assert stat.S_IMODE(os.stat(state.path).st_mode) == 0o600
    assert os.listdir(tmp_path / "s") == ["node-token"]

    restarted = TokenState("fake-env-token", str(tmp_path / "s"))
    assert restarted.get() == "fake-rotated-token" and restarted.rotated_at == state.rotated_at
    restarted.replace("fake-third-token", None)  # still descends from the same env token
    assert TokenState("fake-env-token", str(tmp_path / "s")).get() == "fake-third-token"
    assert TokenState("", str(tmp_path / "s")).get() == "fake-third-token"
    # An operator who sets a new token gets it, not the stale file.
    assert TokenState("fake-replacement", str(tmp_path / "s")).get() == "fake-replacement"


def test_failed_save_keeps_the_old_token(tmp_path, monkeypatch):
    directory = tmp_path / "state"
    state = TokenState("fake-env-token", str(directory))

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(state_mod.os, "replace", fail)
    with pytest.raises(OSError):
        state.replace("fake-rotated-token", 1.0)
    assert state.get() == "fake-env-token"
    assert os.listdir(directory) == []


def test_unreadable_state_file_falls_back_to_the_env_token(tmp_path):
    (tmp_path / "node-token").write_text("not json")
    assert TokenState("fake-env-token", str(tmp_path)).get() == "fake-env-token"


MOUNTS = """\
1 0 0:1 / / rw - overlay overlay rw
2 1 0:2 / /app/.state rw - ext4 /dev/sda1 rw
3 1 0:3 / /tmp rw - tmpfs tmpfs rw
"""


@pytest.mark.parametrize(("directory", "persistent"), [("/app/.state", True), ("/tmp/s", False), ("/home/x", False)])
def test_volume_detection(tmp_path, monkeypatch, directory, persistent):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(MOUNTS)
    monkeypatch.setattr(state_mod, "_MOUNTINFO", str(mountinfo))
    assert state_mod._is_mounted_volume(directory) is persistent


def test_container_without_a_volume_does_not_rotate(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "_in_container", lambda: True)
    monkeypatch.setattr(state_mod, "_is_mounted_volume", lambda _d: False)
    assert "persistent volume" in TokenState("fake", str(tmp_path)).persistence_problem()
    monkeypatch.setattr(state_mod, "_is_mounted_volume", lambda _d: True)
    assert TokenState("fake", str(tmp_path)).persistence_problem() is None


@pytest.fixture
def agent(monkeypatch, node_state_dir):
    monkeypatch.setattr(agent_mod.config, "AUTH_TOKEN", "fake-env-token")
    monkeypatch.setattr(state_mod, "_in_container", lambda: False)
    clock = Clock()
    monkeypatch.setattr(agent_mod.time, "time", clock.time)
    agent = NodeAgent.__new__(NodeAgent)
    agent.main_url = "http://server"
    agent.node_id = "n1"
    agent.clock = clock
    agent.calls = []
    agent.replies = []

    def api(method, path, **_kwargs):
        agent.calls.append((method, path))
        reply = agent.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(reply[0], json=reply[1])

    agent._api = api
    agent.token_state.rotate_after = clock.now - 1
    return agent


ROTATED = (200, {"token": "fake-rotated-token", "rotate_after": 2_000_000_000.0})


def test_agent_rotates_when_due_and_checks_daily(agent):
    agent.token_state.rotate_after = agent.clock.now + 10
    agent._rotate_token_if_due()
    assert agent.calls == []
    agent.clock.now += DAY - 1
    agent._rotate_token_if_due()
    assert agent.calls == []
    agent.clock.now += 1
    agent.replies = [ROTATED]
    agent._rotate_token_if_due()
    assert agent.calls == [("post", "/api/nodes/n1/rotate-token")]
    assert agent.token_state.get() == "fake-rotated-token"
    with open(agent.token_state.path) as f:
        assert json.load(f)["token"] == "fake-rotated-token"


@pytest.mark.parametrize("status", [404, 405])
def test_old_server_keeps_the_token_and_waits_a_day(agent, caplog, status):
    caplog.set_level("INFO")
    agent.replies = [(status, {}), ROTATED]
    agent._rotate_token_if_due()
    assert agent.token_state.get() == "fake-env-token"
    assert "fake-env-token" not in caplog.text
    agent.clock.now += DAY - 1
    agent._rotate_token_if_due()
    assert len(agent.calls) == 1
    agent.clock.now += 1
    agent._rotate_token_if_due()
    assert agent.token_state.get() == "fake-rotated-token"
    assert "fake-rotated-token" not in caplog.text and "fake-rot..." in caplog.text


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), (502, {}), (200, {})])
def test_transient_failures_retry_quickly_then_daily(agent, failure):
    agent.replies = [failure] * 7
    for attempt in range(1, 7):
        agent._rotate_token_if_due()
        assert len(agent.calls) == attempt
        agent.clock.now += 60
    agent._rotate_token_if_due()
    assert len(agent.calls) == 6  # after five quick retries, back to once a day
    assert agent.token_state.get() == "fake-env-token"


def test_running_transfers_and_job_threads_use_the_rotated_token(agent, monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"files": []})

    real_client = httpx.Client
    monkeypatch.setattr(
        "web.node.file_transfer.httpx.Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    rotated = threading.Event()
    ready = threading.Barrier(3)

    def job():
        transfer = agent.file_transfer
        transfer.list_files("clip", "input")
        ready.wait()
        rotated.wait()
        transfer.list_files("clip", "input")

    threads = [threading.Thread(target=job) for _ in range(2)]
    for thread in threads:
        thread.start()
    ready.wait()
    agent.replies = [ROTATED]
    agent._rotate_token_if_due()
    rotated.set()
    for thread in threads:
        thread.join()
    assert seen == ["Bearer fake-env-token"] * 2 + ["Bearer fake-rotated-token"] * 2


def test_api_calls_send_the_current_token(monkeypatch, node_state_dir):
    monkeypatch.setattr(agent_mod.config, "AUTH_TOKEN", "fake-env-token")
    TokenState("fake-env-token", node_state_dir).replace("fake-saved-token", None)
    sent = []
    real_client = httpx.Client

    def handler(request):
        sent.append(request.headers["Authorization"])
        return httpx.Response(200)

    monkeypatch.setattr(
        agent_mod.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    agent = NodeAgent.__new__(NodeAgent)
    agent.main_url = "http://server"
    agent._api("get", "/x")
    assert sent == ["Bearer fake-saved-token"]
