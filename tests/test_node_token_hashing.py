"""Node tokens at rest, the shared secret with login on, and new-address alerts."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import database, node_tokens
from web.api.auth import UserContext
from web.api.routes import nodes as nodes_routes
from web.api.routes import nodes_mgmt as mgmt_routes

SHARED = "fake-shared-secret"
REGISTER = {"name": "n", "host": "h", "gpu_name": "g", "vram_total_gb": 24, "vram_free_gb": 24}


@pytest.fixture
def store(migrated_postgres, monkeypatch):
    """The real token store on a fresh migrated Postgres database."""
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO ck.orgs (org_id, name, owner_id) VALUES ('org-a', 'Org A', 'user-a')")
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


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", SHARED)
    monkeypatch.setattr(nodes_routes, "_is_user_banned", lambda _owner: False)
    monkeypatch.setattr("web.api.auth.is_banned", lambda _owner: False)
    state = _NodeState()
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: state)
    app = FastAPI()
    app.include_router(nodes_routes.router)
    return TestClient(app)


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _register(client, token, node_id="node-1"):
    return client.post("/api/nodes/register", headers=_h(token), json={**REGISTER, "node_id": node_id})


def _auth_on(monkeypatch, on=True):
    monkeypatch.setattr("web.api.auth.AUTH_ENABLED", on)


# --- At rest -------------------------------------------------------------------------------


def test_raw_token_is_returned_once_and_never_stored(store):
    record = store.generate("org-a", "box", "user-a")
    assert record.to_dict()["token"] == record.token
    assert record.to_dict()["token_preview"] == record.token[:8] + "..."

    stored = store.validate(record.token, client_ip="198.51.100.1")
    assert stored.token == ""
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT token_hash FROM ck.node_tokens")
        assert cur.fetchall() == [(node_tokens.hash_token(record.token),)]
        for table in ("node_tokens", "settings"):
            cur.execute(f"SELECT COALESCE(string_agg(t::text, ' '), '') FROM ck.{table} t")
            assert record.token not in cur.fetchone()[0]
    for listed in (stored.to_safe_dict(), stored.to_safe_dict(include_ips=True)):
        assert "token" not in listed and "token_hash" not in listed


def test_register_binds_and_takeover_is_refused_by_hash(client, store, monkeypatch):
    _auth_on(monkeypatch)
    first = store.generate("org-a", "a", "user-a").token
    second = store.generate("org-a", "b", "user-a").token

    assert _register(client, first).status_code == 200
    assert store.validate(first).node_id == "node-1"
    assert _register(client, first).status_code == 200  # its own token may re-register
    assert _register(client, second).status_code == 403


def test_revoke_by_preview(store, monkeypatch):
    record = store.generate("org-a", "box", "user-a")
    viewer = UserContext(user_id="u-0", email="p@example.com", tier="platform_admin")
    monkeypatch.setattr(mgmt_routes, "get_current_user", lambda _req: viewer)
    app = FastAPI()
    app.include_router(mgmt_routes.router)
    client = TestClient(app)

    assert client.delete("/api/farm/tokens/nomatch1").status_code == 404
    assert client.delete(f"/api/farm/tokens/{record.token[:8]}").status_code == 200
    assert store.validate(record.token) is None


# --- Shared secret -------------------------------------------------------------------------


def test_shared_secret_is_refused_when_auth_is_on(client, monkeypatch):
    _auth_on(monkeypatch)
    r = _register(client, SHARED)
    assert r.status_code == 401
    assert "per-node token" in r.json()["detail"]


def test_shared_secret_works_when_auth_is_off(client, monkeypatch):
    _auth_on(monkeypatch, False)
    assert _register(client, SHARED).status_code == 200


@pytest.mark.parametrize("shared", ["", SHARED])
def test_no_token_is_refused_when_auth_is_on(client, monkeypatch, shared):
    """Including a fresh install, where no node token exists yet."""
    _auth_on(monkeypatch)
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", shared)
    assert client.get("/api/nodes").status_code == 401


def test_no_token_is_allowed_when_auth_is_off_and_nothing_is_configured(client, monkeypatch):
    _auth_on(monkeypatch, False)
    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "")
    assert client.get("/api/nodes").status_code == 200


# --- New-address alerts --------------------------------------------------------------------


def test_address_change_is_audited_once(store, audit, caplog):
    token = store.generate("org-a", "box", "user-a").token

    for _ in range(2):
        record = store.validate(token, client_ip="198.51.100.1")
    assert audit == []  # the first address is not a change
    assert record.last_ip == "198.51.100.1" and record.last_ip_changed_at == 0

    for _ in range(3):
        record = store.validate(token, client_ip="203.0.113.9")
    assert [action for action, _ in audit] == ["node_token.ip_changed"]
    details = audit[0][1]["details"]
    assert (details["old_ip"], details["new_ip"]) == ("198.51.100.1", "203.0.113.9")
    assert details["token_preview"] == token[:8]
    assert record.last_ip_changed_at > 0
    assert token[:8] in caplog.text and token not in caplog.text

    changed_at = record.last_ip_changed_at
    assert store.validate(token, client_ip="203.0.113.9").last_ip_changed_at == changed_at
    assert store.validate(token).last_ip == "203.0.113.9"  # unknown address changes nothing


def test_request_address_is_recorded(client, store, monkeypatch):
    _auth_on(monkeypatch)
    token = store.generate("org-a", "box", "user-a").token
    _register(client, token)
    assert store.list_all()[0].last_ip == "testclient"


def _listing(store, monkeypatch, *, tier, org_admin=True):
    viewer = UserContext(user_id="u-1", email="v@example.com", tier=tier)
    monkeypatch.setattr(mgmt_routes, "get_current_user", lambda _req: viewer)
    monkeypatch.setattr(
        mgmt_routes,
        "get_org_store",
        lambda: SimpleNamespace(is_org_admin=lambda *_: org_admin, get_org=lambda org_id: org_id),
    )
    app = FastAPI()
    app.include_router(mgmt_routes.router)
    return TestClient(app).get("/api/farm/tokens?org_id=org-a").json()["tokens"][0]


@pytest.mark.parametrize(("tier", "sees_ips"), [("platform_admin", True), ("member", False)])
def test_token_list_shows_addresses_only_to_platform_admins(store, audit, monkeypatch, tier, sees_ips):
    token = store.generate("org-a", "box", "user-a").token
    store.validate(token, client_ip="198.51.100.1")
    assert _listing(store, monkeypatch, tier=tier)["ip_changed_recently"] is False

    store.validate(token, client_ip="203.0.113.9")
    entry = _listing(store, monkeypatch, tier=tier)
    assert entry["ip_changed_recently"] is True
    assert ("last_ip" in entry) is sees_ips and ("last_ip_changed_at" in entry) is sees_ips
    assert ("203.0.113.9" in json.dumps(entry)) is sees_ips


def test_old_address_change_is_no_longer_recent():
    record = node_tokens.NodeToken(token_hash="h", org_id="o", label="l", created_by="u", last_ip_changed_at=1.0)
    assert record.to_safe_dict()["ip_changed_recently"] is False


def test_address_audit_is_limited_to_one_an_hour(store, audit, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(node_tokens, "time", SimpleNamespace(time=lambda: now[0]))
    token = store.generate("org-a", "box", "user-a").token

    for i in range(10):
        record = store.validate(token, client_ip=f"198.51.100.{i}")
    assert len(audit) == 1
    assert record.last_ip == "198.51.100.9" and record.last_ip_changed_at == now[0]

    now[0] += 3599
    store.validate(token, client_ip="203.0.113.1")
    assert len(audit) == 1
    now[0] += 1
    store.validate(token, client_ip="198.51.100.1")  # known by now
    assert len(audit) == 1
    store.validate(token, client_ip="203.0.113.2")
    assert len(audit) == 2


def test_concurrent_requests_from_a_new_address_give_one_alert(store, audit):
    token = store.generate("org-a", "box", "user-a").token
    store.validate(token, client_ip="198.51.100.1")

    barrier = threading.Barrier(8)

    def run():
        barrier.wait()
        store.validate(token, "203.0.113.9")

    threads = [threading.Thread(target=run) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [action for action, _ in audit] == ["node_token.ip_changed"]


def test_revoke_by_preview_prefers_a_live_token(store, monkeypatch):
    dead = store.generate("org-a", "dead", "user-a")
    live = store.generate("org-a", "live", "user-a")
    store.revoke(dead.token_hash)
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE ck.node_tokens SET token_preview = %s WHERE token_hash = %s",
            (dead.token_preview, live.token_hash),
        )
    viewer = UserContext(user_id="u-0", email="p@example.com", tier="platform_admin")
    monkeypatch.setattr(mgmt_routes, "get_current_user", lambda _req: viewer)
    app = FastAPI()
    app.include_router(mgmt_routes.router)

    assert TestClient(app).delete(f"/api/farm/tokens/{dead.token_preview}").status_code == 200
    assert store.validate(live.token) is None


def test_operations_fail_closed_without_postgres():
    store = node_tokens.NodeTokenStore()
    for call in (
        lambda: store.generate("org-a", "box", "user-a"),
        lambda: store.mark_used_by_node("h", "n1"),
        lambda: store.list_for_org("org-a"),
        store.list_all,
        lambda: store.list_for_creator("user-a"),
        lambda: store.reroll("h"),
        lambda: store.dismiss_alert("h"),
        lambda: store.defer_alert_email("h", 1.0),
        lambda: store.revoke("h"),
        lambda: store.delete("h"),
    ):
        with pytest.raises(RuntimeError, match="Postgres"):
            call()
    assert store.validate("any-token") is None


@pytest.mark.parametrize(("shared", "warned"), [(SHARED, True), ("", False)])
def test_startup_warns_that_the_shared_secret_is_ignored(monkeypatch, caplog, shared, warned):
    from web.api.app import create_app

    _auth_on(monkeypatch)
    monkeypatch.setattr("web.api.auth.JWT_SECRET", "fake-jwt-secret-0123456789abcdefghij")
    monkeypatch.setenv("CK_AUTH_TOKEN", shared)
    caplog.set_level("WARNING")
    create_app()
    assert ("CK_AUTH_TOKEN is set on the server but ignored" in caplog.text) is warned
