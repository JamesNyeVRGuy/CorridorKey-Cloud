import itertools
import logging
import time

import fakeredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import distributed, rate_limit


@pytest.fixture(autouse=True)
def _reset_rate_limit_state(monkeypatch):
    monkeypatch.setattr(rate_limit, "_request_counter", rate_limit._SlidingWindow("req"))
    monkeypatch.setattr(rate_limit, "_job_counter", rate_limit._SlidingWindow("job"))
    monkeypatch.setattr(rate_limit, "_auth_counter", rate_limit._SlidingWindow("auth"))
    monkeypatch.setattr(rate_limit, "_password_change_counter", rate_limit._SlidingWindow("pw_change"))
    monkeypatch.setattr(rate_limit, "_redis_retry_after", 0.0)


@pytest.fixture
def replicas(monkeypatch):
    server = fakeredis.FakeServer()
    clients = [fakeredis.FakeRedis(server=server, decode_responses=True) for _ in range(2)]
    turns = itertools.cycle(clients)
    monkeypatch.setattr(distributed, "shared_client", lambda: next(turns))
    return clients


def _make_app() -> TestClient:
    app = FastAPI()
    app.add_middleware(rate_limit.RateLimitMiddleware)

    @app.get("/api/items")
    def items():
        return {"ok": True}

    @app.post("/api/jobs")
    def create_job():
        return {"ok": True}

    @app.post("/api/auth/login")
    def login():
        return {"ok": True}

    return TestClient(app)


def test_request_job_auth_and_password_limits_shared(replicas):
    counters = [rate_limit._SlidingWindow(name) for name in ("req", "job", "auth", "pw_change")]
    for counter, key in zip(counters, ("ip:x:req", "user:x:job", "ip:x:auth:/login", "user:x:pw_change"), strict=True):
        assert counter.check_and_record(key, 3, 60)[0]
        assert counter.check_and_record(key, 3, 60)[0]
        assert counter.check_and_record(key, 3, 60)[0]
        assert not counter.check_and_record(key, 3, 60)[0]


def test_all_denial_does_not_consume_other_key(replicas):
    counter = rate_limit._SlidingWindow("pw_change")
    assert counter.check_and_record_all(["full", "shared"], 1, 60)
    assert not counter.check_and_record_all(["full", "shared"], 1, 60)
    assert counter.check_and_record("shared", 2, 60)[0]


def test_burst_expiry_and_key_ttl(replicas, monkeypatch):
    monkeypatch.setattr(distributed, "shared_client", lambda: replicas[0])
    counter = rate_limit._SlidingWindow("burst")
    for _ in range(5):
        assert counter.check_and_record("k", 5, 0.05)[0]
    assert not counter.check_and_record("k", 5, 0.05)[0]
    key = "ck:rl:burst:k"
    assert replicas[1].pttl(key) > 0
    time.sleep(0.07)
    assert counter.check_and_record("k", 5, 0.05)[0]


def test_redis_error_uses_shared_cooldown(replicas, monkeypatch, caplog):
    first = rate_limit._SlidingWindow("req")
    second = rate_limit._SlidingWindow("job")
    broken = BrokenClient()
    monkeypatch.setattr(distributed, "shared_client", lambda: broken)
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: 100.0)
    with caplog.at_level(logging.WARNING, logger=rate_limit.__name__):
        assert first.check_and_record("k", 2, 60)[0]
        assert first.check_and_record("k", 2, 60)[0]
        assert not first.check_and_record("k", 2, 60)[0]
        # Another counter and check_and_record_all share the same cooldown.
        assert second.check_and_record("other", 1, 60)[0]
        assert not second.check_and_record("other", 1, 60)[0]
        assert second.check_and_record_all(["a", "b"], 1, 60)
        assert not second.check_and_record_all(["a", "b"], 1, 60)
        monkeypatch.setattr(rate_limit.time, "monotonic", lambda: 104.9)
        assert not first.check_and_record("k", 2, 60)[0]
    assert broken.calls == 1
    assert len([r for r in caplog.records if "Redis rate limit check failed" in r.message]) == 1

    # After cooldown expires, Redis is retried and used again when healthy.
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: 105.0)
    with caplog.at_level(logging.WARNING, logger=rate_limit.__name__):
        assert not first.check_and_record("k", 2, 60)[0]
    assert broken.calls == 2
    assert len([r for r in caplog.records if "Redis rate limit check failed" in r.message]) == 2

    monkeypatch.setattr(distributed, "shared_client", lambda: replicas[0])
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: 110.0)
    # In-memory window for "k" is full, so True proves Redis is used again.
    assert first.check_and_record("k", 2, 60) == (True, 1)


def test_middleware_request_limit_shared(replicas, monkeypatch):
    monkeypatch.setattr(rate_limit, "DEFAULT_LIMIT", (4, 2))
    client = _make_app()
    responses = []
    for i in range(5):
        monkeypatch.setattr(distributed, "shared_client", lambda c=replicas[i % 2]: c)
        responses.append(client.get("/api/items"))
    assert [r.status_code for r in responses] == [200, 200, 200, 200, 429]
    assert "Rate limit exceeded" in responses[4].json()["detail"]


def test_middleware_job_limit_shared(replicas, monkeypatch):
    monkeypatch.setattr(rate_limit, "DEFAULT_LIMIT", (20, 3))
    client = _make_app()
    responses = []
    for i in range(4):
        monkeypatch.setattr(distributed, "shared_client", lambda c=replicas[i % 2]: c)
        responses.append(client.post("/api/jobs"))
    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert "Job submission rate limit exceeded" in responses[3].json()["detail"]


def test_middleware_auth_login_limit_shared(replicas, monkeypatch):
    monkeypatch.delenv("CK_AUTH_RATE_LIMIT", raising=False)
    client = _make_app()
    responses = []
    for i in range(11):
        monkeypatch.setattr(distributed, "shared_client", lambda c=replicas[i % 2]: c)
        responses.append(client.post("/api/auth/login"))
    assert [r.status_code for r in responses] == [200] * 10 + [429]
    assert responses[10].json()["code"] == "rate_limited"


def test_password_change_rate_limit_shared_and_isolated(replicas, monkeypatch):
    monkeypatch.setenv("CK_PASSWORD_CHANGE_RATE_LIMIT", "2")
    assert rate_limit.check_password_change_rate_limit("user-a", "10.0.0.1")
    assert rate_limit.check_password_change_rate_limit("user-a", "10.0.0.2")
    # Denied on user-a quota; must not consume 10.0.0.3 quota.
    assert not rate_limit.check_password_change_rate_limit("user-a", "10.0.0.3")
    assert rate_limit.check_password_change_rate_limit("user-b", "10.0.0.3")
    assert rate_limit.check_password_change_rate_limit("user-c", "10.0.0.3")
    assert not rate_limit.check_password_change_rate_limit("user-d", "10.0.0.3")


class BrokenClient:
    def __init__(self):
        self.calls = 0

    def eval(self, *args):
        self.calls += 1
        raise RuntimeError("redis unavailable")


def test_no_redis_uses_memory(monkeypatch):
    counter = rate_limit._SlidingWindow("local")
    monkeypatch.setattr(distributed, "shared_client", lambda: None)
    assert counter.check_and_record("k", 1, 60)[0]
    assert not counter.check_and_record("k", 1, 60)[0]
