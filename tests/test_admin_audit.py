"""Audit log filters and the distinct-actions endpoint."""

from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api.routes import admin as admin_routes
from web.api.tier_guard import require_admin


class FakeCursor:
    def __init__(self, log, rows):
        self.log, self.rows, self._last = log, rows, ""

    def execute(self, sql, params=None):
        self._last = sql
        self.log.append((sql, list(params) if params is not None else None))

    def fetchone(self):
        return (7,)

    def fetchall(self):
        return self.rows["actions"] if "DISTINCT" in self._last else self.rows["entries"]

    def close(self):
        pass


@pytest.fixture
def client(monkeypatch):
    log: list = []
    rows = {"actions": [("user.banned",), ("credits.granted",)], "entries": []}
    state = {"conn": True}

    @contextmanager
    def fake_conn():
        yield SimpleConn() if state["conn"] else None

    class SimpleConn:
        def cursor(self):
            return FakeCursor(log, rows)

    monkeypatch.setattr("web.api.database.get_pg_conn", fake_conn)
    app = FastAPI()
    app.include_router(admin_routes.router)
    app.dependency_overrides[require_admin] = lambda: None
    return TestClient(app), log, state


def test_no_filters_has_no_where(client):
    c, log, _ = client
    r = c.get("/api/admin/audit")
    assert r.status_code == 200 and r.json()["total"] == 7
    assert "WHERE" not in log[0][0] and "WHERE" not in log[1][0]
    assert log[1][1] == [100, 0]


def test_filters_and_together_in_both_queries(client):
    c, log, _ = client
    r = c.get(
        "/api/admin/audit",
        params={
            "action": "user.banned",
            "actor": ["a", "b"],
            "q": "x",
            "since": "2026-01-01T00:00:00+00:00",
            "until": "2026-02-01T00:00:00+00:00",
            "limit": 10,
            "offset": 5,
        },
    )
    assert r.status_code == 200
    since = datetime(2026, 1, 1, tzinfo=timezone.utc)
    until = datetime(2026, 2, 1, tzinfo=timezone.utc)
    expected = ["user.banned", ["a", "b"], *["%x%"] * 5, since, until]
    for sql, params in log:
        assert "action = %s AND actor_user_id = ANY(%s) AND (" in sql
        assert "timestamp >= %s AND timestamp < %s" in sql
        assert params[: len(expected)] == expected
    assert log[1][1][-2:] == [10, 5]


def test_like_wildcards_escaped(client):
    c, log, _ = client
    c.get("/api/admin/audit", params={"q": "50%_a\\b"})
    assert log[0][1][0] == "%50\\%\\_a\\\\b%"


def test_limit_clamped_and_offset_floored(client):
    c, log, _ = client
    c.get("/api/admin/audit", params={"limit": 10000, "offset": -4})
    assert log[1][1] == [200, 0]
    c.get("/api/admin/audit", params={"limit": 0})
    assert log[3][1][0] == 1


def test_actor_list_capped_at_50(client):
    c, log, _ = client
    c.get("/api/admin/audit", params={"actor": [f"u{i}" for i in range(80)]})
    assert len(log[0][1][0]) == 50


def test_invalid_datetime_is_422(client):
    c, _, _ = client
    assert c.get("/api/admin/audit", params={"since": "nope"}).status_code == 422


def test_actions_sorted_and_empty_without_pg(client):
    c, _, state = client
    assert c.get("/api/admin/audit/actions").json() == {"actions": ["credits.granted", "user.banned"]}
    state["conn"] = False
    assert c.get("/api/admin/audit/actions").json() == {"actions": []}


def test_actions_requires_admin(monkeypatch):
    from fastapi import HTTPException

    def deny():
        raise HTTPException(status_code=403, detail="no")

    app = FastAPI()
    app.include_router(admin_routes.router)
    app.dependency_overrides[require_admin] = deny
    assert TestClient(app).get("/api/admin/audit/actions").status_code == 403
