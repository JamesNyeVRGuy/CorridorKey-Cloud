"""Running several API replicas: shared views, single-run loops, graceful shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import fakeredis
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from backend.job_queue import GPUJob, JobType
from web.api import (
    auth,
    credit_scheduler,
    distributed,
    gpu_credits,
    log_buffer,
    reaper,
    serve,
    shutdown,
    status,
    worker,
)
from web.api.distributed import SharedLock, run_once_per_interval
from web.api.routes import system
from web.api.state import InMemoryJobState
from web.api.ws import manager, websocket_endpoint


@pytest.fixture(autouse=True)
def _not_draining():
    shutdown.reset()
    yield
    shutdown.reset()


@pytest.fixture
def other(monkeypatch):
    """Point this process at a fake Redis; return another replica's client."""
    server = fakeredis.FakeServer()
    mine, theirs = (fakeredis.FakeRedis(server=server, decode_responses=True) for _ in range(2))
    monkeypatch.setattr(distributed, "shared_client", lambda: mine)
    return theirs


class TestRunOncePerInterval:
    def test_second_replica_skips_within_the_interval(self, other):
        ran = []
        assert run_once_per_interval("x", 60, lambda: ran.append(1))
        assert not run_once_per_interval("x", 60, lambda: ran.append(2))
        assert ran == [1]

    def test_runs_again_after_the_interval(self, other):
        ran = []
        run_once_per_interval("x", 0.05, lambda: ran.append(1))
        time.sleep(0.1)
        run_once_per_interval("x", 0.05, lambda: ran.append(2))
        assert ran == [1, 2]

    def test_failure_leaves_the_next_tick_free(self, other):
        def fail():
            raise ValueError("boom")

        with pytest.raises(ValueError):
            run_once_per_interval("x", 60, fail)
        assert run_once_per_interval("x", 60, lambda: None)

    def test_without_redis_it_always_runs(self):
        assert run_once_per_interval("solo", 60, lambda: None)
        assert run_once_per_interval("solo", 60, lambda: None)


class _Ticks:
    """A stop event that lets a loop run a fixed number of ticks without sleeping."""

    def __init__(self, waits: int):
        self.left = waits

    def is_set(self) -> bool:
        return self.left <= 0

    def wait(self, timeout=None) -> bool:
        self.left -= 1
        return self.is_set()


def _drive_reaper(monkeypatch, ran):
    monkeypatch.setattr(reaper, "_reap_once", lambda queue, nodes: ran.append(1))
    reaper.reaper_loop(None, None, _Ticks(2))


def _drive_grants(monkeypatch, ran):
    monkeypatch.setattr(gpu_credits, "MONTHLY_CREDITS", 100)
    monkeypatch.setattr(
        gpu_credits,
        "run_monthly_grant_cycle",
        lambda: ran.append(1) or {"period": "p", "granted": 0, "skipped": 0},
    )
    credit_scheduler.grant_loop(_Ticks(2))


def _drive_sampler(monkeypatch, ran):
    ticked = threading.Event()
    original = distributed.run_once_per_interval

    def spy(*args):
        try:
            return original(*args)
        finally:
            ticked.set()

    monkeypatch.setattr(distributed, "run_once_per_interval", spy)
    monkeypatch.setattr(status, "record_snapshot", lambda: ran.append(1))
    status.start_status_sampler(interval=60)
    assert ticked.wait(3)
    status.stop_status_sampler()
    status._sample_thread.join(timeout=3)


@pytest.mark.parametrize(
    ("name", "drive"),
    [
        ("reaper", _drive_reaper),
        ("credit-grant", _drive_grants),
        ("status-sampler", _drive_sampler),
    ],
)
class TestLoopsRunOnOneReplica:
    def test_runs_when_no_one_else_has(self, other, monkeypatch, name, drive):
        ran = []
        drive(monkeypatch, ran)
        assert ran == [1]

    def test_skips_while_another_replica_is_running_it(self, other, monkeypatch, name, drive):
        leader = SharedLock(f"loop:{name}", client=other)
        assert leader.acquire(blocking=False)
        ran = []
        try:
            drive(monkeypatch, ran)
        finally:
            leader.release()
        assert ran == []

    def test_skips_when_another_replica_ran_it_this_interval(self, other, monkeypatch, name, drive):
        other.set(f"ck:ran:{name}", "them", ex=3600)
        ran = []
        drive(monkeypatch, ran)
        assert ran == []


class TestSharedStatus:
    def test_history_and_incidents_are_shared_and_capped(self, other, monkeypatch):
        states = iter(["operational", "degraded", "operational"])
        monkeypatch.setattr(
            status,
            "_compute_status",
            lambda: status.StatusSnapshot(timestamp=time.time(), status=next(states)),
        )
        monkeypatch.setattr(status, "_MAX_HISTORY", 2)
        for _ in range(3):
            status.record_snapshot()

        stored = [json.loads(x) for x in other.lrange(status._HISTORY_KEY, 0, -1)]
        assert [s["status"] for s in stored] == ["degraded", "operational"]
        assert status.get_history(10) == stored
        assert [i["type"] for i in status.get_incidents()] == ["degradation", "recovery"]
        assert 0 < other.ttl(status._HISTORY_KEY) <= status._HISTORY_TTL
        assert 0 < other.ttl(status._INCIDENTS_KEY) <= status._INCIDENTS_TTL

    def test_unreachable_redis_reads_as_empty(self, monkeypatch):
        server = fakeredis.FakeServer()
        server.connected = False
        client = fakeredis.FakeRedis(server=server, decode_responses=True)
        monkeypatch.setattr(distributed, "shared_client", lambda: client)
        assert status.get_history() == []
        assert status.get_incidents() == []


class TestSharedDownloadStatus:
    def test_visible_to_other_replicas(self, other):
        system._set_download_status("moge", "complete")
        assert json.loads(other.get("ck:download:moge")) == {"status": "complete", "error": None}
        assert system._get_download_status("moge")["status"] == "complete"
        assert other.ttl("ck:download:moge") > 0

    def test_downloading_needs_a_live_holder(self, other):
        holder = SharedLock("download:moge", client=other)
        assert holder.acquire(blocking=False)
        system._set_download_status("moge", "downloading")
        assert system._get_download_status("moge")["status"] == "downloading"
        holder.release()  # the downloading replica went away
        assert system._get_download_status("moge")["status"] == "failed"

    def test_second_replica_does_not_download_again(self, other, monkeypatch, tmp_path):
        calls = []
        monkeypatch.setattr(system.subprocess, "run", lambda *a, **k: calls.append(1))
        holder = SharedLock("download:moge", client=other)
        assert holder.acquire(blocking=False)
        try:
            system._run_download("moge", ["true"], str(tmp_path))
        finally:
            holder.release()
        assert calls == []


class TestMergedLogs:
    @pytest.fixture(autouse=True)
    def _clean(self):
        log_buffer._unsent.clear()
        yield
        log_buffer._unsent.clear()

    def test_merges_replicas_in_time_order(self, other, monkeypatch):
        other.rpush("ck:logs:bbbbbbbb", "2026-01-01 10:00:00,000 [bbbbbbbb] x INFO first")
        other.rpush("ck:logs:bbbbbbbb", "2026-01-01 10:00:02,000 [bbbbbbbb] x INFO third")
        me = distributed.INSTANCE_ID[:8]
        log_buffer._unsent.append(f"2026-01-01 10:00:01,000 [{me}] x INFO second")

        lines = log_buffer.get_recent_logs(10)
        assert [line.rsplit(" ", 1)[1] for line in lines] == ["first", "second", "third"]
        assert len(log_buffer.get_recent_logs(2)) == 2
        assert other.ttl(f"ck:logs:{me}") > 0

    def test_list_is_capped(self, other, monkeypatch):
        monkeypatch.setattr(log_buffer, "_MAX_LINES", 3)
        log_buffer._unsent.extend(str(i) for i in range(5))
        log_buffer.flush()
        assert other.lrange(f"ck:logs:{distributed.INSTANCE_ID[:8]}", 0, -1) == ["2", "3", "4"]

    @pytest.mark.parametrize("shared", [True, False])
    def test_lines_are_labelled_only_with_redis(self, monkeypatch, shared):
        monkeypatch.setattr(distributed, "is_redis_configured", lambda: shared)
        monkeypatch.setattr(log_buffer, "_flusher", threading.current_thread())  # no real thread
        before = list(logging.root.handlers)
        log_buffer.install()
        handler = next(h for h in logging.root.handlers if h not in before)
        logging.root.removeHandler(handler)
        line = handler.format(logging.LogRecord("n", logging.INFO, __file__, 1, "hi", None, None))
        assert (f"[{distributed.INSTANCE_ID[:8]}]" in line) is shared


class TestLocalGpuWorker:
    def _run(self, monkeypatch, replicas: str) -> list[JobType]:
        monkeypatch.setenv("CK_API_REPLICAS", replicas)
        monkeypatch.setattr(worker, "_local_gpu_enabled", True)
        monkeypatch.setattr(worker, "_local_claim_delay", 0.0)
        monkeypatch.setattr(worker, "_settings_loaded_at", None)
        monkeypatch.setattr(worker, "_settings_refreshing", False)
        monkeypatch.setattr(worker, "_detect_local_gpu_count", lambda: 1)
        monkeypatch.setattr(worker, "_can_start_gpu_job", lambda: True)
        monkeypatch.setattr(worker, "local_gpu_capable", lambda force=False: (True, None))
        ran: list[JobType] = []
        monkeypatch.setattr(worker, "_run_job", lambda service, job, queue, clips: ran.append(job.job_type))

        queue = InMemoryJobState()
        queue.submit(GPUJob(job_type=JobType.VIDEO_EXTRACT, clip_name="a"))
        queue.submit(GPUJob(job_type=JobType.INFERENCE, clip_name="b"))
        stop = threading.Event()
        thread = threading.Thread(target=worker.worker_loop, args=(None, queue, "/tmp", stop), daemon=True)
        thread.start()
        time.sleep(0.8)
        stop.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
        return ran

    def test_single_instance_runs_gpu_jobs(self, monkeypatch):
        assert set(self._run(monkeypatch, "1")) == {JobType.VIDEO_EXTRACT, JobType.INFERENCE}
        assert worker.get_local_gpu_enabled()

    def test_replicas_leave_gpu_jobs_queued(self, monkeypatch, caplog):
        with caplog.at_level(logging.WARNING, logger="web.api.worker"):
            assert self._run(monkeypatch, "2") == [JobType.VIDEO_EXTRACT]
        assert "Local GPU worker not started: CK_API_REPLICAS=2" in caplog.text
        assert not worker.get_local_gpu_enabled()

    def test_nothing_is_claimed_while_draining(self, monkeypatch):
        shutdown.start_draining()
        assert self._run(monkeypatch, "1") == []


class TestDrainMiddleware:
    @pytest.fixture
    def client(self):
        app = FastAPI()
        app.add_middleware(shutdown.DrainMiddleware)

        @app.post("/api/upload/video")
        @app.post("/api/other")
        def ok():
            return {}

        return TestClient(app)

    def test_uploads_refused_only_while_draining(self, client):
        assert client.post("/api/upload/video").status_code == 200
        shutdown.start_draining()
        refused = client.post("/api/upload/video")
        assert refused.status_code == 503
        assert refused.headers["retry-after"] == "5"
        assert client.post("/api/other", files={"file": ("a", b"x")}).status_code == 503
        assert client.post("/api/other", json={}).status_code == 200

    @pytest.mark.parametrize(("raw", "expected"), [("", 25), ("7", 7), ("0", 25), ("x", 25)])
    def test_drain_seconds(self, monkeypatch, raw, expected):
        monkeypatch.setenv("CK_SHUTDOWN_DRAIN_SECONDS", raw)
        assert shutdown.drain_seconds() == expected


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TestSigterm:
    def test_closes_sockets_with_1012_and_drains_requests(self, monkeypatch):
        monkeypatch.setattr(auth, "AUTH_ENABLED", False)
        app = FastAPI()
        app.websocket("/ws")(websocket_endpoint)
        lifespan_done = []

        @app.get("/slow")
        async def slow():
            await asyncio.sleep(1.0)
            return {"ok": True}

        app.router.on_shutdown.append(lambda: lifespan_done.append(True))

        tls_port, internal_port = _free_port(), _free_port()
        settings = serve.ServerSettings(
            mtls_enabled=False,
            tls_bind="127.0.0.1",
            tls_port=tls_port,
            internal_bind="127.0.0.1",
            internal_port=internal_port,
            cert_file="",
            key_file="",
            ca_file="",
            allowed_client_cns=frozenset(),
            timeout_keep_alive=5,
        )

        async def scenario():
            manager.set_loop(asyncio.get_running_loop())
            server = asyncio.create_task(serve.run_dual_servers(app, settings, None))
            base = f"127.0.0.1:{tls_port}"
            async with httpx.AsyncClient() as http:
                for _ in range(100):
                    try:
                        await http.get(f"http://127.0.0.1:{internal_port}/nope")
                        await http.get(f"http://{base}/nope")
                        break
                    except httpx.TransportError:
                        await asyncio.sleep(0.05)
                async with connect(f"ws://{base}/ws") as ws:
                    await asyncio.wait_for(ws.recv(), 5)  # "ready"
                    in_flight = asyncio.create_task(http.get(f"http://{base}/slow", timeout=10))
                    await asyncio.sleep(0.3)
                    os.kill(os.getpid(), signal.SIGTERM)
                    with pytest.raises(ConnectionClosed) as closed:
                        await asyncio.wait_for(ws.recv(), 5)
                    response = await in_flight
            await asyncio.wait_for(server, 10)
            return closed.value.rcvd, response

        close, response = asyncio.run(scenario())
        assert (close.code, close.reason) == (1012, "Service restart")
        assert response.status_code == 200
        assert lifespan_done == [True]
        assert manager.connection_count == 0


class _FakeSettingsStorage:
    def __init__(self, values: dict[str, object] | None = None):
        self.values: dict[str, object] = dict(values or {})
        self.get_calls: list[str] = []
        self.set_calls: list[tuple[str, object]] = []
        self.get_hook = None
        self.set_hook = None

    def get_setting(self, key: str, default=None, *, strict=False):
        self.get_calls.append(key)
        if self.get_hook is not None:
            return self.get_hook(key, default)
        return self.values.get(key, default)

    def set_setting(self, key: str, value) -> None:
        self.set_calls.append((key, value))
        if self.set_hook is not None:
            self.set_hook(key, value)
        self.values[key] = value


class TestLiveWorkerSettings:
    @pytest.fixture(autouse=True)
    def _reset(self, monkeypatch):
        monkeypatch.setenv("CK_API_REPLICAS", "1")
        monkeypatch.setattr(worker, "_local_gpu_enabled", True)
        monkeypatch.setattr(worker, "_vram_limit_gb", 0.0)
        monkeypatch.setattr(worker, "_local_claim_delay", 0.0)
        monkeypatch.setattr(worker, "_settings_loaded_at", None)
        monkeypatch.setattr(worker, "_settings_refreshing", False)
        monkeypatch.setattr(worker, "_capability_cache", None)
        monkeypatch.setattr(worker, "_logged_gpu_unavailable_reason", None)
        monkeypatch.setattr(
            worker,
            "_setting_versions",
            {"local_gpu_enabled": 0, "vram_limit_gb": 0, "local_claim_delay": 0},
        )
        monkeypatch.setattr(
            worker,
            "_setting_writes_in_flight",
            {"local_gpu_enabled": 0, "vram_limit_gb": 0, "local_claim_delay": 0},
        )

    def _clock(self, monkeypatch, start: float = 100.0) -> list[float]:
        clock = [start]
        monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
        return clock

    def test_before_restore_settings_direct_values_stay(self, monkeypatch):
        storage = _FakeSettingsStorage({"local_gpu_enabled": True, "vram_limit_gb": 1.0, "local_claim_delay": 9.0})

        def _fail(key, default):
            raise AssertionError("storage must not be read before restore_settings()")

        storage.get_hook = _fail
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
        monkeypatch.setattr(worker, "_local_gpu_enabled", False)
        monkeypatch.setattr(worker, "_vram_limit_gb", 7.5)
        monkeypatch.setattr(worker, "_local_claim_delay", 2.5)

        assert worker.get_local_gpu_enabled() is False
        assert worker.get_vram_limit() == 7.5
        assert worker.get_local_claim_delay() == 2.5
        assert storage.get_calls == []

    def test_restore_settings_forces_load_and_logs(self, monkeypatch, caplog):
        clock = self._clock(monkeypatch)
        storage = _FakeSettingsStorage({"local_gpu_enabled": False, "vram_limit_gb": 6.0, "local_claim_delay": 2.5})
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)

        with caplog.at_level(logging.INFO, logger="web.api.worker"):
            worker.restore_settings()

        assert "Restored setting: local GPU processing disabled (remote-only)" in caplog.text
        assert "Restored setting: VRAM limit 6.0 GB" in caplog.text
        assert "Restored setting: local claim delay 2.5s" in caplog.text
        assert worker.get_local_gpu_enabled() is False
        assert worker.get_vram_limit() == 6.0
        assert worker.get_local_claim_delay() == 2.5

        storage.values.update({"local_gpu_enabled": True, "vram_limit_gb": 3.0, "local_claim_delay": 0.5})
        clock[0] += 0.1
        worker.restore_settings()
        assert worker.get_local_gpu_enabled() is True
        assert worker.get_vram_limit() == 3.0
        assert worker.get_local_claim_delay() == 0.5

    def test_changes_visible_after_ttl(self, monkeypatch):
        clock = self._clock(monkeypatch)
        storage = _FakeSettingsStorage({"local_gpu_enabled": True, "vram_limit_gb": 4.0, "local_claim_delay": 1.0})
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)

        worker.restore_settings()
        assert len(storage.get_calls) == 3

        storage.values.update({"local_gpu_enabled": False, "vram_limit_gb": 10.0, "local_claim_delay": 3.5})

        clock[0] += worker._SETTINGS_CACHE_TTL - 0.1
        assert worker.get_local_gpu_enabled() is True
        assert worker.get_vram_limit() == 4.0
        assert worker.get_local_claim_delay() == 1.0
        assert len(storage.get_calls) == 3

        clock[0] += 0.2
        assert worker.get_local_gpu_enabled() is False
        assert worker.get_vram_limit() == 10.0
        assert worker.get_local_claim_delay() == 3.5
        assert len(storage.get_calls) == 6

    def test_worker_loop_and_vram_check_use_refreshed_values(self, monkeypatch):
        clock = self._clock(monkeypatch)
        storage = _FakeSettingsStorage({"local_gpu_enabled": True, "vram_limit_gb": 0.0, "local_claim_delay": 0.0})
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
        monkeypatch.setattr(worker, "local_gpu_capable", lambda force=False: (True, None))
        monkeypatch.setattr(worker, "_detect_local_gpu_count", lambda: 1)
        monkeypatch.setattr(worker, "_get_free_vram_gb", lambda: 8.0)

        worker.restore_settings()
        assert worker._can_start_gpu_job() is True

        storage.values["vram_limit_gb"] = 10.0
        clock[0] += worker._SETTINGS_CACHE_TTL
        assert worker._can_start_gpu_job() is False

        waits: list[float | None] = []

        class _WaitRecorder:
            def __init__(self, limit: int):
                self.left = limit

            def is_set(self) -> bool:
                return self.left <= 0

            def wait(self, timeout=None) -> bool:
                waits.append(timeout)
                self.left -= 1
                return self.left <= 0

        storage.values["local_claim_delay"] = 2.25
        storage.values["local_gpu_enabled"] = True
        clock[0] += worker._SETTINGS_CACHE_TTL
        queue = InMemoryJobState()
        queue.submit(GPUJob(job_type=JobType.INFERENCE, clip_name="a"))
        worker.worker_loop(None, queue, "/tmp", _WaitRecorder(1), max_gpu_workers=1, max_cpu_workers=1)
        assert 2.25 in waits

        storage.values["local_gpu_enabled"] = False
        clock[0] += worker._SETTINGS_CACHE_TTL
        ran: list[JobType] = []
        monkeypatch.setattr(worker, "_run_job", lambda service, job, q, clips: ran.append(job.job_type))
        worker.worker_loop(None, queue, "/tmp", _Ticks(1), max_gpu_workers=1, max_cpu_workers=1)
        assert ran == []

    def test_setters_update_local_cache_immediately(self, monkeypatch):
        self._clock(monkeypatch)
        storage = _FakeSettingsStorage({"local_gpu_enabled": True, "vram_limit_gb": 4.0, "local_claim_delay": 1.0})
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
        worker.restore_settings()

        worker.set_local_gpu_enabled(False)
        worker.set_vram_limit(9.0)
        worker.set_local_claim_delay(4.5)

        assert worker.get_local_gpu_enabled() is False
        assert worker.get_vram_limit() == 9.0
        assert worker.get_local_claim_delay() == 4.5
        assert storage.set_calls == [
            ("local_gpu_enabled", False),
            ("vram_limit_gb", 9.0),
            ("local_claim_delay", 4.5),
        ]

    def test_setters_save_clamped_values(self, monkeypatch):
        storage = _FakeSettingsStorage()
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)

        worker.set_vram_limit(-3.5)
        worker.set_local_claim_delay(-2.0)

        assert worker.get_vram_limit() == 0.0
        assert worker.get_local_claim_delay() == 0.0
        assert storage.set_calls == [("vram_limit_gb", 0.0), ("local_claim_delay", 0.0)]

    def test_storage_error_keeps_last_value_logs_once_and_waits_for_ttl(self, monkeypatch, caplog):
        clock = self._clock(monkeypatch)
        storage = _FakeSettingsStorage({"local_gpu_enabled": True, "vram_limit_gb": 6.0, "local_claim_delay": 2.0})
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
        worker.restore_settings()

        calls_before = len(storage.get_calls)

        def _boom(key, default):
            raise RuntimeError("db offline")

        storage.get_hook = _boom
        clock[0] += worker._SETTINGS_CACHE_TTL

        with caplog.at_level(logging.WARNING, logger="web.api.worker"):
            for _ in range(3):
                assert worker.get_vram_limit() == 6.0
                assert worker.get_local_claim_delay() == 2.0
                assert worker.get_local_gpu_enabled() is True

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert len(storage.get_calls) == calls_before + 1

        storage.get_hook = None
        storage.values.update({"local_gpu_enabled": False, "vram_limit_gb": 11.0, "local_claim_delay": 4.0})
        clock[0] += worker._SETTINGS_CACHE_TTL
        assert worker.get_vram_limit() == 11.0
        assert worker.get_local_claim_delay() == 4.0
        assert worker.get_local_gpu_enabled() is False

    def test_refresh_invalidates_capability_only_when_gpu_settings_change(self, monkeypatch):
        clock = self._clock(monkeypatch)
        probe_calls = 0

        def _fake_probe():
            nonlocal probe_calls
            probe_calls += 1
            return True, None

        storage = _FakeSettingsStorage({"local_gpu_enabled": True, "vram_limit_gb": 4.0, "local_claim_delay": 0.0})
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
        monkeypatch.setattr(worker, "_probe_local_gpu_capability", _fake_probe)

        worker.restore_settings()
        assert worker.local_gpu_capable() == (True, None)
        assert probe_calls == 1

        clock[0] += worker._SETTINGS_CACHE_TTL
        assert worker.get_vram_limit() == 4.0
        assert worker.local_gpu_capable() == (True, None)
        assert probe_calls == 1

        storage.values["local_claim_delay"] = 2.0
        clock[0] += worker._SETTINGS_CACHE_TTL
        assert worker.get_local_claim_delay() == 2.0
        assert worker.local_gpu_capable() == (True, None)
        assert probe_calls == 1

        storage.values["vram_limit_gb"] = 8.0
        clock[0] += worker._SETTINGS_CACHE_TTL
        assert worker.get_vram_limit() == 8.0
        assert worker.local_gpu_capable() == (True, None)
        assert probe_calls == 2

        storage.values["local_gpu_enabled"] = False
        clock[0] += worker._SETTINGS_CACHE_TTL
        assert worker.get_local_gpu_enabled() is False
        assert worker.local_gpu_capable() == (True, None)
        assert probe_calls == 3

    def test_setter_during_refresh_is_not_overwritten(self, monkeypatch):
        clock = self._clock(monkeypatch)
        storage = _FakeSettingsStorage({"local_gpu_enabled": True, "vram_limit_gb": 4.0, "local_claim_delay": 1.0})
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
        worker.restore_settings()

        entered = threading.Event()
        release = threading.Event()

        def _slow_get(key, default):
            value = storage.values.get(key, default)
            if key == "local_claim_delay":
                entered.set()
                assert release.wait(5)
            return value

        storage.get_hook = _slow_get
        clock[0] += worker._SETTINGS_CACHE_TTL
        result: list[float] = []
        refresher = threading.Thread(target=lambda: result.append(worker.get_vram_limit()))
        refresher.start()
        assert entered.wait(5)

        worker.set_vram_limit(12.0)
        worker.set_local_gpu_enabled(False)
        worker.set_local_claim_delay(5.0)
        assert worker.get_vram_limit() == 12.0

        release.set()
        refresher.join(timeout=5)
        assert not refresher.is_alive()

        assert result == [12.0]
        assert worker.get_vram_limit() == 12.0
        assert worker.get_local_gpu_enabled() is False
        assert worker.get_local_claim_delay() == 5.0

    def test_refresh_during_slow_setter_write_does_not_overwrite(self, monkeypatch):
        clock = self._clock(monkeypatch)
        storage = _FakeSettingsStorage({"local_gpu_enabled": True, "vram_limit_gb": 4.0, "local_claim_delay": 0.0})
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
        worker.restore_settings()

        entered_write = threading.Event()
        release_write = threading.Event()

        def _slow_set(key, value):
            if key == "vram_limit_gb":
                entered_write.set()
                assert release_write.wait(5)

        storage.set_hook = _slow_set
        writer = threading.Thread(target=worker.set_vram_limit, args=(12.0,))
        writer.start()
        assert entered_write.wait(5)

        clock[0] += worker._SETTINGS_CACHE_TTL
        assert worker.get_vram_limit() == 12.0

        release_write.set()
        writer.join(timeout=5)
        assert not writer.is_alive()
        assert worker.get_vram_limit() == 12.0

    def test_a_database_outage_keeps_the_settings(self, monkeypatch):
        from web.api.database import PostgresBackend

        clock = self._clock(monkeypatch)
        storage = PostgresBackend.__new__(PostgresBackend)
        values = {"local_gpu_enabled": False, "vram_limit_gb": 6.0, "local_claim_delay": 2.0}

        class _Cursor:
            def execute(self, _sql, params):
                self.key = params[0]

            def fetchone(self):
                return (values[self.key],)

            def close(self):
                pass

        @contextmanager
        def _up():
            yield SimpleNamespace(cursor=_Cursor)

        def _down():
            raise RuntimeError("db offline")

        storage._conn = _up
        monkeypatch.setattr("web.api.database.get_storage", lambda: storage)
        worker.restore_settings()
        storage._conn = _down
        clock[0] += worker._SETTINGS_CACHE_TTL

        assert worker.get_local_gpu_enabled() is False
        assert worker.get_vram_limit() == 6.0
        assert worker.get_local_claim_delay() == 2.0
        assert storage.get_setting("vram_limit_gb", 0.0) == 0.0  # other callers still get the default

    def test_routes_answer_with_the_value_in_use(self, monkeypatch):
        from web.api.routes import system

        monkeypatch.setattr("web.api.database.get_storage", lambda: _FakeSettingsStorage())
        assert system.set_vram_limit_setting(-2.0)["vram_limit_gb"] == 0.0
        assert system.set_claim_delay_setting(-2.0)["seconds"] == 0.0
