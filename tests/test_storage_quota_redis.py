"""Shared org disk-usage cache across API replicas."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import fakeredis
import pytest

from web.api import distributed, storage_quota


@pytest.fixture(autouse=True)
def _reset_local_cache(monkeypatch):
    storage_quota._usage_cache.clear()
    if hasattr(storage_quota, "_last_redis_warn"):
        monkeypatch.setattr(storage_quota, "_last_redis_warn", None)
    yield
    storage_quota._usage_cache.clear()


@pytest.fixture
def replicas():
    server = fakeredis.FakeServer()
    return [fakeredis.FakeRedis(server=server, decode_responses=True) for _ in range(2)]


@pytest.fixture
def clips_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(storage_quota, "get_base_clips_dir", lambda: str(tmp_path))
    return tmp_path


def _write_file(clips_dir: Path, org_id: str, name: str, size: int) -> None:
    org_dir = clips_dir / org_id
    org_dir.mkdir(parents=True, exist_ok=True)
    (org_dir / name).write_bytes(b"x" * size)


class _BrokenRedis:
    def __init__(self, *, fail_get: bool = False, fail_set: bool = False, fail_delete: bool = False):
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.fail_delete = fail_delete
        self.set_calls = 0

    def get(self, key: str):
        if self.fail_get:
            raise ConnectionError("redis get down")
        return None

    def set(self, key: str, value: str, ex: int | None = None):
        self.set_calls += 1
        if self.fail_set:
            raise ConnectionError("redis set down")

    def delete(self, key: str):
        if self.fail_delete:
            raise ConnectionError("redis delete down")


def test_shared_cache_avoids_rewalk_across_replicas(replicas, clips_dir, monkeypatch):
    replica_a, replica_b = replicas
    _write_file(clips_dir, "org_a", "a.bin", 120)

    real_walk = os.walk
    walk_calls = 0

    def counting_walk(*args, **kwargs):
        nonlocal walk_calls
        walk_calls += 1
        return real_walk(*args, **kwargs)

    monkeypatch.setattr(os, "walk", counting_walk)

    monkeypatch.setattr(distributed, "shared_client", lambda: replica_a)
    assert storage_quota.get_org_disk_usage("org_a") == 120
    assert walk_calls == 1

    # Simulate replica B having separate process memory.
    storage_quota._usage_cache.clear()
    monkeypatch.setattr(distributed, "shared_client", lambda: replica_b)
    assert storage_quota.get_org_disk_usage("org_a") == 120
    assert walk_calls == 1


def test_sets_expected_key_and_ttl(replicas, clips_dir, monkeypatch):
    replica_a, _ = replicas
    _write_file(clips_dir, "org_ttl", "clip.bin", 64)
    monkeypatch.setattr(distributed, "shared_client", lambda: replica_a)

    assert storage_quota.get_org_disk_usage("org_ttl") == 64
    key = "ck:quota:usage:org_ttl"
    assert replica_a.get(key) == "64"
    ttl = replica_a.ttl(key)
    assert 0 < ttl <= storage_quota._CACHE_TTL


def test_invalidate_on_replica_b_clears_replica_a_and_local_cache(replicas, clips_dir, monkeypatch):
    replica_a, replica_b = replicas
    _write_file(clips_dir, "org_inv", "first.bin", 100)

    monkeypatch.setattr(distributed, "shared_client", lambda: replica_a)
    assert storage_quota.get_org_disk_usage("org_inv") == 100
    assert replica_a.get("ck:quota:usage:org_inv") == "100"

    _write_file(clips_dir, "org_inv", "second.bin", 50)

    # Replica B has a local entry and invalidates both local and shared caches.
    storage_quota._usage_cache["org_inv"] = (time.time(), 100)
    monkeypatch.setattr(distributed, "shared_client", lambda: replica_b)
    storage_quota.invalidate_usage_cache("org_inv")
    assert replica_a.get("ck:quota:usage:org_inv") is None
    assert "org_inv" not in storage_quota._usage_cache

    monkeypatch.setattr(distributed, "shared_client", lambda: replica_a)
    assert storage_quota.get_org_disk_usage("org_inv") == 150


def test_missing_org_dir_returns_zero_without_caching(replicas, clips_dir, monkeypatch):
    replica_a, _ = replicas
    monkeypatch.setattr(distributed, "shared_client", lambda: replica_a)

    assert storage_quota.get_org_disk_usage("missing_org") == 0
    assert replica_a.get("ck:quota:usage:missing_org") is None


def test_redis_miss_ignores_stale_local_cache(replicas, clips_dir, monkeypatch):
    replica_a, _ = replicas
    _write_file(clips_dir, "org_stale", "clip.bin", 80)
    storage_quota._usage_cache["org_stale"] = (time.time(), 999)
    monkeypatch.setattr(distributed, "shared_client", lambda: replica_a)

    assert storage_quota.get_org_disk_usage("org_stale") == 80
    assert replica_a.get("ck:quota:usage:org_stale") == "80"


def test_corrupt_redis_value_recomputes_and_heals(replicas, clips_dir, monkeypatch, caplog):
    replica_a, _ = replicas
    _write_file(clips_dir, "org_bad", "clip.bin", 42)
    replica_a.set("ck:quota:usage:org_bad", "not-an-int", ex=30)
    monkeypatch.setattr(distributed, "shared_client", lambda: replica_a)

    with caplog.at_level(logging.WARNING, logger="web.api.storage_quota"):
        assert storage_quota.get_org_disk_usage("org_bad") == 42

    assert replica_a.get("ck:quota:usage:org_bad") == "42"
    assert len(caplog.records) == 1


def test_redis_get_error_falls_back_to_local_cache_and_throttles_warning(clips_dir, monkeypatch, caplog):
    _write_file(clips_dir, "org_err", "clip.bin", 90)
    broken = _BrokenRedis(fail_get=True)
    monkeypatch.setattr(distributed, "shared_client", lambda: broken)

    real_walk = os.walk
    walk_calls = 0

    def counting_walk(*args, **kwargs):
        nonlocal walk_calls
        walk_calls += 1
        return real_walk(*args, **kwargs)

    monkeypatch.setattr(os, "walk", counting_walk)

    with caplog.at_level(logging.WARNING, logger="web.api.storage_quota"):
        assert storage_quota.get_org_disk_usage("org_err") == 90
        assert storage_quota.get_org_disk_usage("org_err") == 90
        _write_file(clips_dir, "org_err2", "other.bin", 10)
        assert storage_quota.get_org_disk_usage("org_err2") == 10

    assert walk_calls == 2  # second call for org_err served from local fallback cache
    assert broken.set_calls == 0  # skipped set after get already failed
    assert len(caplog.records) == 1


def test_redis_set_error_falls_back_to_local_cache(clips_dir, monkeypatch, caplog):
    _write_file(clips_dir, "org_set", "clip.bin", 75)
    monkeypatch.setattr(distributed, "shared_client", lambda: _BrokenRedis(fail_set=True))

    with caplog.at_level(logging.WARNING, logger="web.api.storage_quota"):
        assert storage_quota.get_org_disk_usage("org_set") == 75

    assert storage_quota._usage_cache["org_set"][1] == 75
    assert len(caplog.records) == 1


def test_redis_delete_error_clears_local_cache(clips_dir, monkeypatch, caplog):
    storage_quota._usage_cache["org_del"] = (time.time(), 123)
    monkeypatch.setattr(distributed, "shared_client", lambda: _BrokenRedis(fail_delete=True))

    with caplog.at_level(logging.WARNING, logger="web.api.storage_quota"):
        storage_quota.invalidate_usage_cache("org_del")

    assert "org_del" not in storage_quota._usage_cache
    assert len(caplog.records) == 1


def test_single_instance_mode_uses_local_cache(clips_dir, monkeypatch):
    _write_file(clips_dir, "org_local", "clip.bin", 55)
    monkeypatch.setattr(distributed, "shared_client", lambda: None)

    assert storage_quota.get_org_disk_usage("org_local") == 55
    _write_file(clips_dir, "org_local", "extra.bin", 45)
    assert storage_quota.get_org_disk_usage("org_local") == 55

    storage_quota.invalidate_usage_cache("org_local")
    assert storage_quota.get_org_disk_usage("org_local") == 100
