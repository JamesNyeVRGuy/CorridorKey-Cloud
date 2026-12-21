"""Banned owners cannot use render nodes; unbanning restores the same token."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api.routes import nodes as nodes_routes
from web.api.users import UserStore

TOKEN = "tok-owner-1"


@pytest.fixture
def env(tmp_path, monkeypatch):
    from web.api import database as db_mod
    from web.api import node_tokens, persist

    persist.init(str(tmp_path))
    db_mod._backend = None
    store = UserStore()
    store.record_signup("owner-1", "o@example.com", name="o")
    store.set_tier("owner-1", "member", approved_by="admin-0")
    monkeypatch.setattr("web.api.users.get_user_store", lambda: store)
    record = SimpleNamespace(token=TOKEN, org_id="org-1", created_by="owner-1", node_id=None)
    fake_tokens = SimpleNamespace(
        validate=lambda t: record if t == TOKEN else None,
        list_all=lambda: [record],
        mark_used_by_node=lambda *a, **k: None,
    )
    monkeypatch.setattr(node_tokens, "get_node_token_store", lambda: fake_tokens)
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "")
    app = FastAPI()
    app.include_router(nodes_routes.router)
    yield TestClient(app), store
    db_mod._backend = None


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
    return getattr(client, method)(url, headers=HEADERS, **({"json": body} if body is not None else {}))


@pytest.mark.parametrize(("method", "url", "body"), CALLS)
def test_banned_owner_gets_403(env, method, url, body):
    client, store = env
    store.ban_user("owner-1", "admin-0", "abuse")
    resp = _call(client, method, url, body)
    assert resp.status_code == 403
    assert "suspended" in resp.json()["detail"]


@pytest.mark.parametrize(("method", "url", "body"), CALLS)
def test_unbanned_owner_passes_auth(env, method, url, body):
    client, _ = env
    assert _call(client, method, url, body).status_code != 403


def test_next_job_gives_no_job_when_banned(env):
    client, store = env
    store.ban_user("owner-1", "admin-0", "abuse")
    resp = client.get("/api/nodes/n1/next-job", headers=HEADERS)
    assert resp.status_code == 403
    assert "job" not in resp.json()


def test_unban_restores_same_token(env):
    client, store = env
    store.ban_user("owner-1", "admin-0", "abuse")
    assert (
        client.post("/api/nodes/n1/heartbeat", headers=HEADERS, json={"vram_free_gb": 1, "status": "idle"}).status_code
        == 403
    )
    store.unban_user("owner-1")
    resp = client.post("/api/nodes/n1/heartbeat", headers=HEADERS, json={"vram_free_gb": 1, "status": "idle"})
    assert resp.status_code != 403
