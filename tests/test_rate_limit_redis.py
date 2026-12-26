import logging

import fakeredis
import pytest

from web.api import distributed, rate_limit


@pytest.fixture
def replicas(monkeypatch):
    server = fakeredis.FakeServer()
    clients = [fakeredis.FakeRedis(server=server, decode_responses=True) for _ in range(2)]
    current = iter(clients)
    monkeypatch.setattr(distributed, "shared_client", lambda: next(current))
    return clients


def test_request_job_auth_and_password_limits_shared(replicas, monkeypatch):
    counters = [rate_limit._SlidingWindow(name) for name in ("req", "job", "auth", "pw_change")]
    # Repeated lookups alternate clients as two independent replicas.
    clients = iter(replicas * 20)
    monkeypatch.setattr(distributed, "shared_client", lambda: next(clients))
    for counter, key in zip(counters, ("ip:x:req", "user:x:job", "ip:x:auth:/login", "user:x:pw_change"), strict=True):
        assert counter.check_and_record(key, 3, 60)[0]
        assert counter.check_and_record(key, 3, 60)[0]
        assert counter.check_and_record(key, 3, 60)[0]
        assert not counter.check_and_record(key, 3, 60)[0]


def test_all_denial_does_not_consume_other_key(replicas, monkeypatch):
    clients = iter(replicas * 10)
    monkeypatch.setattr(distributed, "shared_client", lambda: next(clients))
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
    import time

    time.sleep(0.07)
    assert counter.check_and_record("k", 5, 0.05)[0]


def test_redis_error_falls_back_and_warns_each_call(monkeypatch, caplog):
    counter = rate_limit._SlidingWindow("failure")
    monkeypatch.setattr(distributed, "shared_client", lambda: BrokenClient())
    with caplog.at_level(logging.WARNING, logger=rate_limit.__name__):
        assert counter.check_and_record("k", 2, 60)[0]
        assert counter.check_and_record("k", 2, 60)[0]
        assert not counter.check_and_record("k", 2, 60)[0]
    assert len([r for r in caplog.records if "Redis rate limit check failed" in r.message]) == 3


class BrokenClient:
    def eval(self, *args):
        raise RuntimeError("redis unavailable")


def test_no_redis_uses_memory(monkeypatch):
    counter = rate_limit._SlidingWindow("local")
    monkeypatch.setattr(distributed, "shared_client", lambda: None)
    assert counter.check_and_record("k", 1, 60)[0]
    assert not counter.check_and_record("k", 1, 60)[0]
