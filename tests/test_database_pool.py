"""Pooled connections that died while idle must be replaced, not handed to a request."""

from __future__ import annotations

import psycopg2
import psycopg2.pool
import pytest

from web.api import database


class FakeConn:
    def __init__(self):
        self.closed = 0
        self.dead = False
        self.autocommit = False
        self.checks = 0
        self.info = type("Info", (), {"transaction_status": 0})()

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, _sql):
        self.checks += 1
        if self.dead:
            self.closed = 2
            raise psycopg2.OperationalError("server closed the connection unexpectedly")

    def close(self):
        self.closed = 1


@pytest.fixture
def pool(monkeypatch):
    made: list[dict] = []

    def connect(*_args, **kwargs):
        made.append(kwargs)
        return FakeConn()

    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(database, "_POOL_MIN", 2)
    monkeypatch.setattr(database, "_POOL_MAX", 3)
    clock = [1000.0]
    monkeypatch.setattr(database.time, "monotonic", lambda: clock[0])
    pool = database._create_pool("postgresql://test")
    pool.made, pool.clock = made, clock
    return pool


def _use(pool, count):
    conns = [pool.getconn() for _ in range(count)]
    for conn in conns:
        pool.putconn(conn)
    return conns


def test_dead_idle_connections_are_replaced(pool):
    old = _use(pool, 2)
    for conn in old:
        conn.dead = True
    pool.clock[0] += 1000

    fresh = [pool.getconn() for _ in range(3)]  # the full pool is still usable
    assert not set(map(id, fresh)) & set(map(id, old))
    assert all(not conn.closed for conn in fresh)


def test_busy_connections_are_not_checked_every_time(pool):
    _use(pool, 1)
    conn = pool.getconn()
    assert conn.checks == 0
    pool.putconn(conn)
    pool.clock[0] += 1000
    assert pool.getconn().checks == 1


def test_connections_use_keepalives_shorter_than_swarms_timeout(pool):
    assert all(kwargs["keepalives"] == 1 and kwargs["keepalives_idle"] < 900 for kwargs in pool.made)
