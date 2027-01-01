"""Managing my own node tokens, and alerts for a token used from a new address."""

from __future__ import annotations

import json
import smtplib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import psycopg2
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from tests.test_legacy_state_import_postgres import backend  # noqa: F401  (fixture)
from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401  (fixture)
from web.api import database, node_tokens
from web.api import email as email_mod
from web.api import orgs as orgs_mod
from web.api.auth import UserContext
from web.api.migrate import run_migrations
from web.api.routes import nodes as nodes_routes
from web.api.routes import nodes_mgmt
from web.api.state import InMemoryNodeState
from web.api.users import UserStore

HOME, MOVED, THIRD = "198.51.100.1", "203.0.113.9", "192.0.2.7"
REGISTER = {"host": "h", "gpu_name": "g", "vram_total_gb": 24, "vram_free_gb": 24}
USERS = ("creator", "member", "former", "orgadmin", "owner", "outsider", "platform")
NOT_ADMIN = ("member", "former", "outsider")
REAL_SEND_EMAIL = email_mod.send_email


@pytest.fixture(params=["json", "postgres"])
def env(request, monkeypatch):
    """One team org with every kind of user, on the JSON fallback and on Postgres."""
    if request.param == "postgres":
        request.getfixturevalue("backend")
        run_migrations()
    monkeypatch.setattr(orgs_mod, "_org_store", None)
    monkeypatch.setattr(node_tokens, "_store", None)
    monkeypatch.setattr("web.api.auth.AUTH_ENABLED", True)
    monkeypatch.setattr("web.api.auth.is_banned", lambda _user: False)
    monkeypatch.setattr("web.api.tier_guard.AUTH_ENABLED", True)
    monkeypatch.setattr(nodes_mgmt, "AUTH_ENABLED", True)

    users, orgs, tokens = UserStore(), orgs_mod.get_org_store(), node_tokens.get_node_token_store()
    monkeypatch.setattr("web.api.users.get_user_store", lambda: users)
    for name in USERS:
        users.record_signup(name, f"{name}@example.test")
        users.set_tier(name, "platform_admin" if name == "platform" else "contributor")
    org = orgs.create_org("Studio", "owner")
    for name in ("creator", "member", "former"):
        orgs.add_member(org.org_id, name)
    orgs.add_member(org.org_id, "orgadmin", role="admin")

    nodes = InMemoryNodeState()
    for target in (nodes_routes, nodes_mgmt):
        monkeypatch.setattr(target, "get_node_state", lambda: nodes)
    monkeypatch.setattr("web.api.deps.get_node_state", lambda: nodes)

    audits, mails, clock = [], [], [1_800_000_000.0]
    monkeypatch.setattr("web.api.audit.audit_log", lambda action, **kw: audits.append((action, kw)))
    monkeypatch.setattr(node_tokens, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(email_mod, "_SMTP_HOST", "smtp.test")
    monkeypatch.setattr(email_mod, "_FROM_EMAIL", "noreply@example.test")
    monkeypatch.setenv("CK_SITE_URL", "https://farm.example.test")
    monkeypatch.setattr(
        email_mod, "send_email", lambda to, subject, html, text=None: mails.append((to, subject, html, text))
    )

    app = FastAPI()

    @app.middleware("http")
    async def sign_in(req: Request, call_next):
        name = req.headers.get("X-Test-User")
        if name:
            tier = "platform_admin" if name == "platform" else "contributor"
            req.state.user = UserContext(user_id=name, email=f"{name}@example.test", tier=tier)
        return await call_next(req)

    app.include_router(nodes_mgmt.router)
    app.include_router(nodes_routes.router)
    client = TestClient(app)

    def call(method, path, user=None, body=None):
        return client.request(method, f"/api/farm{path}", headers={"X-Test-User": user} if user else {}, json=body)

    def register(token, name="rig", address=HOME):
        monkeypatch.setattr(nodes_routes, "_client_ip", lambda _request: address)
        return client.post(
            "/api/nodes/register",
            headers={"Authorization": f"Bearer {token}"},
            json={**REGISTER, "node_id": name, "name": name},
        )

    def sent():
        """Mails sent so far, once the mail threads are done."""
        for thread in threading.enumerate():
            if thread.name == "node-address-mail":
                thread.join(10)
        return mails

    def alert_of(token):
        return next(t for t in tokens.list_all() if t.token_hash == node_tokens.hash_token(token)).alert_dict()

    yield SimpleNamespace(
        orgs=orgs,
        users=users,
        tokens=tokens,
        nodes=nodes,
        org=org,
        audits=audits,
        clock=clock,
        client=client,
        call=call,
        register=register,
        sent=sent,
        alert_of=alert_of,
        new=lambda user="creator", label="box", org_id=org.org_id: tokens.generate(org_id, label, user),
    )
    sent()
    orgs_mod._org_store = None
    node_tokens._store = None


def _valid(env, record) -> bool:
    return env.tokens.validate(record.token) is not None


# --- Access -------------------------------------------------------------------------------


def _token_for(env, actor):
    """Everyone acts on creator's token, except the ex-member, who acts on their own."""
    record = env.new("former" if actor == "former" else "creator")
    env.orgs.remove_member(env.org.org_id, "former")
    env.tokens.validate(record.token, client_ip=HOME)
    env.tokens.validate(record.token, client_ip=MOVED)
    return record


@pytest.mark.parametrize("actor", USERS)
def test_who_may_revoke(env, actor):
    allowed = actor not in NOT_ADMIN
    record = _token_for(env, actor)
    response = env.call("DELETE", f"/tokens/{record.token_preview}", actor)
    assert response.status_code == (200 if allowed else 404)
    assert _valid(env, record) is not allowed
    assert ("node_token.revoked" in [a for a, _ in env.audits]) is allowed


@pytest.mark.parametrize("actor", USERS)
def test_only_the_creator_may_reroll(env, actor):
    mine = actor == "creator"
    record = _token_for(env, actor)
    response = env.call("POST", f"/tokens/{record.token_preview}/reroll", actor)
    assert response.status_code == (200 if mine else 404)
    assert _valid(env, record) is not mine
    assert ("node_token.rerolled" in [a for a, _ in env.audits]) is mine
    if not mine:
        assert response.json() == env.call("POST", "/tokens/nomatch1/reroll", actor).json()
        assert len(env.tokens.list_all()) == 1


def test_reroll_in_a_personal_organization(env):
    personal = env.orgs.ensure_personal_org("creator", "creator@example.test")
    record = env.new(org_id=personal.org_id)
    assert env.call("POST", f"/tokens/{record.token_preview}/reroll", "platform").status_code == 404
    assert env.call("POST", f"/tokens/{record.token_preview}/reroll", "creator").status_code == 200


@pytest.mark.parametrize("actor", USERS)
def test_only_the_creator_sees_and_dismisses_the_alert(env, actor):
    mine = actor == "creator"
    record = _token_for(env, actor)

    nodes = env.call("GET", "/my-nodes", actor)
    alerts = env.call("GET", "/my-nodes/alerts", actor)
    assert nodes.status_code == alerts.status_code == 200
    assert [n["token_preview"] for n in nodes.json()["nodes"]] == ([record.token_preview] if mine else [])
    assert [a["token_preview"] for a in alerts.json()["alerts"]] == ([record.token_preview] if mine else [])
    if not mine:
        assert MOVED not in nodes.text + alerts.text

    response = env.call("POST", f"/tokens/{record.token_preview}/alert/dismiss", actor)
    assert response.status_code == (200 if mine else 404)
    assert (env.alert_of(record.token) is None) is mine


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/my-nodes"),
        ("GET", "/my-nodes/alerts"),
        ("POST", "/tokens/{}/reroll"),
        ("POST", "/tokens/{}/alert/dismiss"),
        ("DELETE", "/tokens/{}"),
    ],
)
def test_signed_in_users_only(env, monkeypatch, method, path):
    record = env.new()
    assert env.call(method, path.format(record.token_preview)).status_code == 401
    monkeypatch.setattr("web.api.tier_guard.AUTH_ENABLED", False)  # login off: still nobody to own a token
    assert env.call(method, path.format(record.token_preview)).status_code == 401
    assert _valid(env, record)


def test_deleted_organization(env):
    record = _token_for(env, "creator")
    env.orgs.delete_org(env.org.org_id)
    assert env.call("GET", "/my-nodes", "creator").json() == {"nodes": []}
    assert env.call("GET", "/my-nodes/alerts", "creator").json() == {"alerts": []}
    for actor in ("creator", "owner", "orgadmin", "platform"):
        assert env.call("POST", f"/tokens/{record.token_preview}/reroll", actor).status_code == 404
        assert env.call("POST", f"/tokens/{record.token_preview}/alert/dismiss", actor).status_code == 404
    assert env.call("DELETE", f"/tokens/{record.token_preview}", "creator").status_code == 404
    assert env.call("DELETE", f"/tokens/{record.token_preview}", "owner").status_code == 200


def test_revoked_token_gives_404(env):
    record = _token_for(env, "creator")
    assert env.call("DELETE", f"/tokens/{record.token_preview}", "creator").status_code == 200
    assert env.call("POST", f"/tokens/{record.token_preview}/reroll", "creator").status_code == 404
    assert env.call("POST", f"/tokens/{record.token_preview}/alert/dismiss", "creator").status_code == 404
    assert env.call("GET", "/my-nodes/alerts", "creator").json() == {"alerts": []}
    (entry,) = env.call("GET", "/my-nodes", "creator").json()["nodes"]
    assert entry["revoked"] is True and entry["alert"] is None


def test_org_admins_still_do_not_see_addresses(env):
    record = _token_for(env, "creator")
    listed = env.call("GET", f"/tokens?org_id={env.org.org_id}", "orgadmin")
    assert record.token_preview in listed.text
    assert HOME not in listed.text and MOVED not in listed.text and "alert" not in listed.text


# --- My nodes -----------------------------------------------------------------------------


def test_my_nodes_listing(env):
    personal = env.orgs.ensure_personal_org("creator", "creator@example.test")
    old = env.new(label="old", org_id=personal.org_id)
    env.clock[0] += 10
    new = env.new(label="new")
    env.new("member")
    assert env.register(new.token, "rig").status_code == 200

    entries = env.call("GET", "/my-nodes", "creator").json()["nodes"]
    assert entries[0] == {
        "token_preview": new.token[:8],
        "label": "new",
        "org_id": env.org.org_id,
        "org_name": "Studio",
        "personal": False,
        "created_at": env.clock[0],
        "last_used_at": entries[0]["last_used_at"],
        "node_id": "rig",
        "node_name": "rig",
        "node_status": "online",
        "last_ip": HOME,
        "revoked": False,
        "alert": None,
    }
    assert entries[1]["token_preview"] == old.token[:8] and entries[1]["personal"] is True
    assert entries[1]["last_used_at"] == 0 and entries[1]["node_status"] is None and entries[1]["last_ip"] is None
    assert len(entries) == 2
    assert new.token not in json.dumps(entries) and new.token_hash not in json.dumps(entries)

    env.nodes.set_busy("rig", "job-1")
    assert env.call("GET", "/my-nodes", "creator").json()["nodes"][0]["node_status"] == "busy"
    env.nodes.get_node("rig").last_heartbeat = 0
    assert env.call("GET", "/my-nodes", "creator").json()["nodes"][0]["node_status"] == "offline"


def test_node_taken_over_by_someone_else_is_not_shown(env):
    mine = env.new()
    env.register(mine.token, "rig")
    env.tokens.revoke(mine.token_hash)
    node = env.nodes.get_node("rig")
    node.org_id, node.owner_user_id, node.name = "other", "outsider", "secret name"
    (entry,) = env.call("GET", "/my-nodes", "creator").json()["nodes"]
    assert entry["node_name"] is None and entry["node_status"] == "offline"


# --- Lifetime and re-roll -----------------------------------------------------------------


def test_recreated_container_registers_again_after_years(env):
    record = env.new()
    assert env.register(record.token).status_code == 200
    env.nodes._registry._nodes.clear()
    env.clock[0] += 5 * 365 * 86400
    assert env.register(record.token).status_code == 200


def test_reroll_keeps_the_node_and_its_settings(env):
    old = env.new(label="rig label")
    env.register(old.token, "rig")
    headers = {"X-Test-User": "owner"}
    schedule = {"enabled": True, "start": "20:00", "end": "06:00"}
    assert env.client.put("/api/farm/rig/schedule", json=schedule, headers=headers).status_code == 200
    assert env.client.put("/api/farm/rig/visibility", json={"visibility": "shared"}, headers=headers).status_code == 200

    created = env.call("POST", f"/tokens/{old.token_preview}/reroll", "creator")
    body = created.json()
    token = body.pop("token")
    assert set(created.json()) == set(env.new().to_dict())  # same body as POST /tokens
    assert (body["label"], body["org_id"], body["created_by"]) == ("rig label", env.org.org_id, "creator")
    assert body["node_id"] is None and body["token_preview"] == token[:8] + "..."
    assert token not in json.dumps(env.audits)

    assert env.register(old.token, "rig").status_code == 401
    env.nodes._registry._nodes.clear()  # also after a server restart
    assert env.register(token, "rig", MOVED).status_code == 200
    node = env.nodes.get_node("rig")
    assert node.name == "rig" and node.visibility == "shared"
    assert schedule.items() <= node.schedule.to_dict().items()
    assert env.alert_of(token) is None  # its first address


def test_rerolled_token_works_for_a_renamed_node(env):
    old = env.new()
    env.register(old.token, "rig")
    token = env.call("POST", f"/tokens/{old.token_preview}/reroll", "creator").json()["token"]
    assert env.register(token, "renamed").status_code == 200


def test_simultaneous_rerolls_have_one_winner(env):
    record = env.new()
    ready = threading.Barrier(6)

    def reroll(_):
        ready.wait()
        return env.tokens.reroll(record.token_hash)

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(reroll, range(6)))
    assert sum(r is not None for r in results) == 1
    assert len(env.tokens.list_all()) == 2


def test_losing_a_reroll_race_gives_404(env, monkeypatch):
    record = env.new()
    monkeypatch.setattr(env.tokens, "reroll", lambda _hash: None)
    assert env.call("POST", f"/tokens/{record.token_preview}/reroll", "creator").status_code == 404


# --- Alerts -------------------------------------------------------------------------------


def _use(env, record, *addresses):
    for address in addresses:
        assert env.tokens.validate(record.token, client_ip=address) is not None


def test_new_address_opens_an_alert_once(env):
    record = env.new()
    _use(env, record, HOME, HOME)
    assert env.alert_of(record.token) is None and env.sent() == []  # the first address never alerts

    _use(env, record, MOVED, MOVED, None)
    opened = {"ip": MOVED, "previous_ip": HOME, "at": env.clock[0], "both_active": False}
    assert env.call("GET", "/my-nodes/alerts", "creator").json() == {
        "alerts": [{"token_preview": record.token_preview, "label": "box", "node_name": None, **opened}]
    }
    assert env.call("GET", "/my-nodes", "creator").json()["nodes"][0]["alert"] == opened
    assert [a for a, _ in env.audits] == ["node_token.ip_changed"]

    path = f"/tokens/{record.token_preview}/alert/dismiss"
    assert env.call("POST", path, "creator").json() == {"status": "dismissed"}
    env.clock[0] += 30 * 86400
    _use(env, record, HOME, MOVED, HOME)
    assert env.alert_of(record.token) is None and len(env.sent()) == 1


def test_dismiss_leaves_an_alert_about_a_newer_address_open(env):
    record = env.new()
    path = f"/tokens/{record.token_preview}/alert/dismiss"
    _use(env, record, HOME, MOVED, THIRD)

    response = env.call("POST", path, "creator", {"ip": MOVED})
    assert response.status_code == 409 and "another new address" in response.json()["detail"]
    assert env.alert_of(record.token)["ip"] == THIRD
    assert env.call("POST", path, "orgadmin", {"ip": MOVED}).status_code == 404

    for _ in range(2):  # a second click finds nothing left to close
        assert env.call("POST", path, "creator", {"ip": THIRD}).json() == {"status": "dismissed"}
        assert env.alert_of(record.token) is None


@pytest.mark.parametrize("body", [None, {}, {"ip": None}])
def test_dismiss_without_an_address_closes_any_alert(env, body):
    record = env.new()
    _use(env, record, HOME, MOVED, THIRD)
    path = f"/tokens/{record.token_preview}/alert/dismiss"
    assert env.call("POST", path, "creator", body).status_code == 200
    assert env.alert_of(record.token) is None


def test_dismiss_decides_on_the_latest_alert(env):
    """The alert moves to a newer address while the dismiss is already waiting for the row."""
    if not isinstance(database._backend, database.PostgresBackend):
        pytest.skip("Postgres only")
    record = env.new()
    _use(env, record, HOME, MOVED)
    blocker, watcher = (psycopg2.connect(database._backend._url) for _ in range(2))
    watcher.autocommit = True
    try:
        with ThreadPoolExecutor(1) as pool, blocker.cursor() as cur, watcher.cursor() as waiting:
            cur.execute("UPDATE ck.node_tokens SET alert = alert || jsonb_build_object('ip', %s::text)", (THIRD,))
            dismiss = pool.submit(env.tokens.dismiss_alert, record.token_hash, MOVED)
            deadline, count = time.monotonic() + 10, 0
            while not count and time.monotonic() < deadline:
                waiting.execute("SELECT COUNT(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
                count = waiting.fetchone()[0]
            blocker.commit()
            assert dismiss.result() is False
        assert count == 1
    finally:
        blocker.close()
        watcher.close()
    assert env.alert_of(record.token)["ip"] == THIRD


def test_both_active(env):
    record = env.new()
    _use(env, record, HOME, MOVED, MOVED)
    assert env.alert_of(record.token)["both_active"] is False
    _use(env, record, HOME)
    assert env.alert_of(record.token)["both_active"] is True
    assert env.alert_of(record.token)["ip"] == MOVED


def test_moving_connection_updates_the_alert_without_both_active(env):
    record = env.new()
    _use(env, record, HOME, MOVED)
    env.clock[0] += 60
    _use(env, record, THIRD, THIRD)
    assert env.alert_of(record.token) == {
        "ip": THIRD,
        "previous_ip": MOVED,
        "at": env.clock[0],
        "both_active": False,
    }


def test_both_active_survives_a_newer_address(env):
    record = env.new()
    _use(env, record, HOME, MOVED, HOME, THIRD)
    assert env.alert_of(record.token)["ip"] == THIRD and env.alert_of(record.token)["both_active"] is True


def test_ipv6_is_compared_by_64(env):
    record = env.new()
    _use(env, record, "2001:db8:0:1::1", "2001:db8:0:1:aaaa::2")
    assert env.alert_of(record.token) is None
    _use(env, record, "2001:db8:0:2::1", "2001:db8:0:2::2")
    alert = env.alert_of(record.token)
    assert alert["ip"] == "2001:db8:0:2::1" and alert["both_active"] is False


def test_known_addresses_are_bounded_and_drop_the_least_recently_used(env):
    record = env.new()
    for i in range(node_tokens.MAX_KNOWN_IPS + 5):
        env.clock[0] += 1
        _use(env, record, f"10.0.0.{i}")
        env.clock[0] += 1
        _use(env, record, HOME)
    known = env.tokens.list_all()[0].known_ips
    assert len(known) == node_tokens.MAX_KNOWN_IPS
    assert HOME in known and "10.0.0.24" in known and "10.0.0.0" not in known


def test_odd_addresses_never_fail_a_request(env):
    record = env.new()
    _use(env, record, "", "testclient", "not an ip % ' \"", "::ffff:198.51.100.1")
    assert node_tokens.address_key("::ffff:198.51.100.1") == HOME


def test_one_mail_for_many_concurrent_requests(env):
    record = env.new()
    _use(env, record, HOME)
    ready = threading.Barrier(8)

    def use(i):
        ready.wait()
        _use(env, record, MOVED if i % 2 else THIRD)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(use, range(8)))
    assert len(env.sent()) == 1


def test_overlapping_requests_decide_on_the_latest_row(env):
    """Every request reads the row before the first one commits, as with several API replicas."""
    if not isinstance(database._backend, database.PostgresBackend):
        pytest.skip("Postgres only")
    record = env.new()
    _use(env, record, HOME)
    blocker, watcher = (psycopg2.connect(database._backend._url) for _ in range(2))
    watcher.autocommit = True
    try:
        with ThreadPoolExecutor(5) as pool, blocker.cursor() as cur, watcher.cursor() as waiting:
            cur.execute("SELECT 1 FROM ck.node_tokens FOR UPDATE")
            requests = [pool.submit(_use, env, record, MOVED) for _ in range(5)]
            deadline = time.monotonic() + 10
            count = 0
            while count < 5 and time.monotonic() < deadline:
                waiting.execute("SELECT COUNT(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
                count = waiting.fetchone()[0]
            blocker.commit()
            for request in requests:
                request.result()
        assert count == 5
    finally:
        blocker.close()
        watcher.close()
    assert len(env.sent()) == 1
    assert [a for a, _ in env.audits] == ["node_token.ip_changed"]
    assert env.alert_of(record.token)["previous_ip"] == HOME


def test_one_mail_a_day(env):
    record = env.new()
    _use(env, record, HOME, MOVED)
    env.clock[0] += 86399
    _use(env, record, THIRD)
    assert len(env.sent()) == 1
    env.clock[0] += 1
    _use(env, record, "192.0.2.8")
    assert len(env.sent()) == 2


@pytest.mark.parametrize("gone", ["left", "deleted"])
def test_mail_goes_to_the_org_owner_once_the_creator_is_gone(env, gone):
    record = env.new()
    if gone == "left":
        env.orgs.remove_member(env.org.org_id, "creator")
    else:
        env.users.delete_user("creator")
    _use(env, record, HOME, MOVED)
    assert [to for to, *_ in env.sent()] == ["owner@example.test"]


def test_mail_content(env):
    record = env.new(label="<b>box</b>\r\nBcc: x@example.test")
    env.register(record.token, "rig", HOME)
    env.register(record.token, "rig", MOVED)
    ((to, subject, html, text),) = env.sent()
    assert to == "creator@example.test" and "\n" not in subject
    when = time.strftime("%Y-%m-%d at %H:%M UTC", time.gmtime(env.clock[0]))
    for part in (html, text):
        assert HOME in part and MOVED in part and when in part and "rig" in part
        assert "https://farm.example.test/nodes#my-nodes" in part
        assert "If you moved this node or your internet address changed, you can ignore this." in part
        assert "If not, re-roll or revoke the token" in part
        assert record.token[:9] not in part and record.token_hash not in part
    assert "<b>box" not in html and "&lt;b&gt;box" in html


@pytest.mark.parametrize("broken", ["thread", "lookup", "smtp"])
def test_mail_trouble_does_not_affect_the_node(env, monkeypatch, broken):
    def fail(*_a, **_k):
        raise RuntimeError("broken")

    record = env.new()
    _use(env, record, HOME)
    if broken == "thread":
        monkeypatch.setattr(node_tokens, "_start_new_address_email", fail)
    elif broken == "lookup":
        monkeypatch.setattr(node_tokens, "_alert_recipient", fail)
    else:
        monkeypatch.setattr(email_mod, "send_email", REAL_SEND_EMAIL)
        monkeypatch.setattr(smtplib, "SMTP", fail)
    assert env.register(record.token, "rig", MOVED).status_code == 200
    env.sent()
    assert env.alert_of(record.token)["ip"] == MOVED


def test_slow_mail_server_does_not_delay_the_node(env, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(email_mod, "send_email", lambda *_a: release.wait(10))
    record = env.new()
    try:
        _use(env, record, HOME, MOVED)  # returns while the mail is still being sent
        assert any(t.name == "node-address-mail" for t in threading.enumerate())
    finally:
        release.set()


def test_without_smtp_nothing_is_sent(env, monkeypatch, caplog):
    monkeypatch.setattr(email_mod, "_SMTP_HOST", "")
    record = env.new()
    _use(env, record, HOME, MOVED)
    assert env.sent() == [] and "SMTP" not in caplog.text
    assert env.alert_of(record.token)["ip"] == MOVED


def test_normal_request_is_a_single_statement(env, monkeypatch):
    if not isinstance(database._backend, database.PostgresBackend):
        pytest.skip("Postgres only")
    record = env.new()
    _use(env, record, HOME)
    used = []
    real = database.get_pg_conn
    monkeypatch.setattr(database, "get_pg_conn", lambda: used.append(1) or real())
    _use(env, record, HOME)
    assert used == [1]
