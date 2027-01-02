"""Banned owners cannot use render nodes; unbanning restores the same token."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api.routes import nodes as nodes_routes
from web.api.users import UserStore

TOKEN = "tok-owner-1"


@pytest.fixture
def env(migrated_postgres, tmp_path, monkeypatch):
    from web.api import node_tokens

    store = UserStore()
    store.record_signup("owner-1", "o@example.com", name="o")
    store.set_tier("owner-1", "member", approved_by="admin-0")
    monkeypatch.setattr("web.api.users.get_user_store", lambda: store)
    record = SimpleNamespace(token_hash=TOKEN, org_id="org-1", created_by="owner-1", node_id=None, revoked=False)
    fake_tokens = SimpleNamespace(
        validate=lambda t, client_ip=None: record if t == TOKEN else None,
        list_all=lambda: [record],
        mark_used_by_node=lambda *a, **k: None,
    )
    monkeypatch.setattr(node_tokens, "get_node_token_store", lambda: fake_tokens)
    monkeypatch.setattr("web.api.orgs.get_org_store", lambda: SimpleNamespace(list_deleted_orgs=lambda: []))
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "")
    app = FastAPI()
    app.include_router(nodes_routes.router)
    yield TestClient(app), store, record


HEADERS = {"Authorization": f"Bearer {TOKEN}"}
REGISTER = {"node_id": "n1", "name": "n1", "host": "h", "gpu_name": "g", "vram_total_gb": 24, "vram_free_gb": 24}
CALLS = [
    ("post", "/api/nodes/register", REGISTER),
    ("post", "/api/nodes/n1/heartbeat", {"vram_free_gb": 10, "status": "idle"}),
    ("get", "/api/nodes/n1/next-job", None),
    ("post", "/api/nodes/n1/job-progress?job_id=j&current=1&total=2", None),
    ("post", "/api/nodes/n1/job-result", {"job_id": "j", "status": "completed"}),
    ("post", "/api/nodes/n1/files/clip/fg/bundle", None),
    ("post", "/api/nodes/n1/files/clip/fg/a.exr", None),
]


def _call(client, method, url, body):
    if url.endswith("/a.exr"):
        return getattr(client, method)(url, headers=HEADERS, files={"file": ("a.exr", b"data")})
    return getattr(client, method)(url, headers=HEADERS, **({"json": body} if body is not None else {}))


@pytest.mark.parametrize(("method", "url", "body"), CALLS)
def test_banned_owner_gets_403(env, method, url, body):
    client, store, _ = env
    store.ban_user("owner-1", "admin-0", "abuse")
    resp = _call(client, method, url, body)
    assert resp.status_code == 403
    assert "suspended" in resp.json()["detail"]


@pytest.mark.parametrize(("method", "url", "body"), CALLS)
def test_unbanned_owner_passes_auth(env, method, url, body):
    client, _, record = env
    record.node_id = "n1"  # registered: routes other than /register need a bound token
    assert _call(client, method, url, body).status_code != 403


@pytest.mark.parametrize(("method", "url", "body"), CALLS)
def test_unreadable_account_is_a_503_not_a_ban(env, monkeypatch, method, url, body):
    """The node drops a finished job's result after a 403, but retries after a 503."""
    client, store, record = env
    record.node_id = "n1"

    def unavailable(_user_id):
        raise RuntimeError("no database")

    monkeypatch.setattr(store, "get_user", unavailable)
    resp = _call(client, method, url, body)
    assert resp.status_code == 503
    assert "suspended" not in resp.json()["detail"]


def test_next_job_gives_no_job_when_banned(env):
    client, store, _ = env
    store.ban_user("owner-1", "admin-0", "abuse")
    resp = client.get("/api/nodes/n1/next-job", headers=HEADERS)
    assert resp.status_code == 403
    assert "job" not in resp.json()


def test_unban_restores_same_token(env):
    client, store, record = env
    record.node_id = "n1"
    store.ban_user("owner-1", "admin-0", "abuse")
    assert (
        client.post("/api/nodes/n1/heartbeat", headers=HEADERS, json={"vram_free_gb": 1, "status": "idle"}).status_code
        == 403
    )
    store.unban_user("owner-1")
    resp = client.post("/api/nodes/n1/heartbeat", headers=HEADERS, json={"vram_free_gb": 1, "status": "idle"})
    assert resp.status_code != 403


LEGACY_HEADERS = {"Authorization": "Bearer legacy-secret"}
LEGACY_CALLS = [
    ("post", "/api/nodes/n1/heartbeat", {"vram_free_gb": 10, "status": "idle"}),
    ("get", "/api/nodes/n1/next-job", None),
    ("post", "/api/nodes/n1/job-progress?job_id=j&current=1&total=2", None),
    ("post", "/api/nodes/n1/job-result", {"job_id": "j", "status": "completed"}),
    ("post", "/api/nodes/n1/files/clip/fg/bundle", None),
    ("post", "/api/nodes/n1/files/clip/fg/a.exr", None),
]


@pytest.mark.parametrize(("method", "url", "body"), LEGACY_CALLS)
def test_banned_registered_owner_rejected_with_legacy_secret(env, monkeypatch, method, url, body):
    client, store, record = env
    record.node_id = "n1"
    store.ban_user("owner-1", "admin-0", "abuse")
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "legacy-secret")
    kwargs = {"files": {"file": ("a.exr", b"data")}} if url.endswith("/a.exr") else {}
    if body is not None:
        kwargs["json"] = body
    resp = getattr(client, method)(url, headers=LEGACY_HEADERS, **kwargs)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Node token owner is suspended"


def test_legacy_registration_rejected_for_registered_banned_owner(env, monkeypatch):
    client, store, record = env
    record.node_id = "n1"
    store.ban_user("owner-1", "admin-0", "abuse")
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "legacy-secret")
    resp = client.post("/api/nodes/register", headers=LEGACY_HEADERS, json=REGISTER)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Node token owner is suspended"


def test_legacy_next_job_does_not_assign_to_banned_owner(env, monkeypatch):
    from web.api.nodes import NodeInfo

    client, store, record = env
    record.node_id = "n1"
    store.ban_user("owner-1", "admin-0", "abuse")
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "legacy-secret")

    class NodeState:
        node = NodeInfo(node_id="n1", name="n1", host="h", owner_user_id="owner-1")

        def get_node(self, node_id):
            return self.node if node_id == "n1" else None

    class Queue:
        claimed = False

        def claim_job(self, *args, **kwargs):
            self.claimed = True
            return None

    state = NodeState()
    queue = Queue()
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: state)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
    resp = client.get("/api/nodes/n1/next-job", headers=LEGACY_HEADERS)
    assert resp.status_code == 403
    assert not queue.claimed
