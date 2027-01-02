"""Run history, admin endpoints and metrics for the preview cache (CKC-62)."""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from web.api import cache_runs, clip_retention, metrics, preview_cache
from web.api.auth import UserContext
from web.api.cache_runs import JOB_RETENTION, JOB_SWEEP
from web.api.org_isolation import set_base_clips_dir
from web.api.routes import admin as admin_routes

API = "/api/admin/preview-cache"


class _FakePostgres:
    """In-memory ck.cache_runs answering the three statements cache_runs issues."""

    def __init__(self):
        self.rows: list[tuple[str, str, float, str]] = []

    @contextmanager
    def conn(self):
        yield self

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql: str, params: tuple) -> None:
        if sql.startswith("INSERT INTO ck.cache_runs"):
            self.rows.append(params)
        elif sql.startswith("DELETE FROM ck.cache_runs"):
            job, _, limit = params
            keep = {r[0] for r in sorted((r for r in self.rows if r[1] == job), key=lambda r: -r[2])[:limit]}
            self.rows = [r for r in self.rows if r[1] != job or r[0] in keep]
        elif sql.startswith("SELECT record FROM ck.cache_runs"):
            jobs, limit = params
            self._result = [(r[3],) for r in sorted((r for r in self.rows if r[1] in jobs), key=lambda r: -r[2])]
            self._result = self._result[:limit]
        else:
            raise AssertionError(sql)

    def fetchall(self):
        return self._result


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import web.api.tier_guard as tg_mod

    base = tmp_path / "base"
    base.mkdir()
    monkeypatch.setattr(cache_runs, "is_redis_configured", lambda: False)
    monkeypatch.setattr(cache_runs, "_cooldown_until", 0.0)
    monkeypatch.setattr(cache_runs, "_history_down", False)
    monkeypatch.setattr(cache_runs, "get_pg_conn", _FakePostgres().conn)
    monkeypatch.setattr(tg_mod, "AUTH_ENABLED", True)
    monkeypatch.delenv("CK_PREVIEW_CACHE_TTL_DAYS", raising=False)
    monkeypatch.delenv("CK_PREVIEW_CACHE_MAX_GB", raising=False)
    set_base_clips_dir(str(base))

    audits: list[tuple[str, dict]] = []
    monkeypatch.setattr(admin_routes, "audit_from_request", lambda action, request, **kw: audits.append((action, kw)))

    app = FastAPI()

    @app.middleware("http")
    async def _user(request: Request, call_next):
        request.state.user = UserContext(user_id="u", email="u@x", tier=request.headers.get("x-tier", "platform_admin"))
        return await call_next(request)

    app.include_router(admin_routes.router)
    yield base, TestClient(app), audits
    _wait_for_lock()
    set_base_clips_dir("")


def _wait_for_lock() -> None:
    deadline = time.time() + 5
    while clip_retention.is_cleanup_running() and time.time() < deadline:
        time.sleep(0.01)
    assert not clip_retention.is_cleanup_running()


def _file(path: Path, size: int = 100, age: float = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def _clip_files(base: Path) -> dict[str, Path]:
    clip = base / "org" / "proj" / "clips" / "shot"
    (clip / "Frames").mkdir(parents=True)
    cache = clip / ".preview_cache"
    return {
        "preview": _file(cache / "input" / "rev" / "512" / "000001.webp", 100),
        "thumb": _file(cache / "_thumbs" / "input" / "rev.webp", 10),
        "video": _file(base / ".cache" / "preview_videos" / "shot_input_0123456789ab.mp4", 1000),
        "zip": _file(base / ".cache" / "preview_videos" / "downloads" / "a.zip"),
        "source": _file(clip / "Frames" / "frame_000000.png"),
    }


def _sweep_record(**kw) -> dict:
    run = cache_runs._new_run(JOB_SWEEP, "scheduled", mode="sweep_now")
    run.update(finished_at=run["started_at"], **kw)
    return run


def test_sweep_run_recorded(env):
    base, _, _ = env
    files = _clip_files(base)
    old = _file(files["preview"].with_name("000002.webp"), 50, age=30 * 86400)

    run = cache_runs.run_sweep(str(base))

    assert not old.exists()
    assert cache_runs.list_runs() == [run]
    assert run["job"] == JOB_SWEEP and run["trigger"] == "scheduled" and run["error"] is None
    assert (run["expired"], run["bytes_freed"]) == (1, 50)
    assert (run["size_before"], run["size_after"]) == (1160, 1110)
    assert run["instance_id"] and run["finished_at"] >= run["started_at"] and run["duration_seconds"] >= 0
    assert run["sizes"] == {
        "previews_bytes": 100,
        "preview_files": 1,
        "thumbnails_bytes": 10,
        "thumbnail_files": 1,
        "videos_bytes": 1000,
        "video_files": 1,
    }
    assert run["eviction_totals"] == {"ttl": 1, "cap": 0, "orphan": 0}


def test_retention_run_recorded(env, monkeypatch):
    base, _, _ = env

    def _cleanup(_base, *, stats, should_stop):
        stats.update(deleted=2, bytes_freed=500, errors=["delete failed for 'x'"])

    monkeypatch.setattr(clip_retention, "cleanup_once", _cleanup)
    run = cache_runs.run_retention(str(base))

    assert cache_runs.list_runs(JOB_RETENTION) == [run]
    assert (run["retention_deleted"], run["bytes_freed"], run["size_before"], run["size_after"]) == (2, 500, 0, 0)
    assert "delete failed" in run["error"]


@pytest.mark.parametrize("job", [JOB_SWEEP, JOB_RETENTION])
def test_failed_run_records_error(env, monkeypatch, job):
    base, _, _ = env

    def _boom(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(clip_retention, "cleanup_once", _boom)
    monkeypatch.setattr(preview_cache, "sweep_preview_cache_configured", _boom)
    (cache_runs.run_sweep if job == JOB_SWEEP else cache_runs.run_retention)(str(base))

    assert cache_runs.list_runs(job)[0]["error"] == "OSError: disk gone"


def test_cleanup_loop_records_both_jobs(env, monkeypatch):
    base, _, _ = env
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _timeout: None)
    real = cache_runs.run_sweep

    def _sweep_then_stop(path, **kwargs):
        run = real(path, **kwargs)
        stop.set()
        return run

    monkeypatch.setattr(cache_runs, "run_sweep", _sweep_then_stop)
    clip_retention.cleanup_loop(str(base), stop)

    assert {run["job"] for run in cache_runs.list_runs()} == {JOB_SWEEP, JOB_RETENTION}
    assert not clip_retention.is_cleanup_running()


def test_history_capped_per_job(env, monkeypatch):
    monkeypatch.setattr(cache_runs, "MAX_RUNS", 3)
    for i in range(5):
        cache_runs.record_run(_sweep_record(id=str(i), started_at=float(i)))
    assert [r["id"] for r in cache_runs.list_runs(JOB_SWEEP)] == ["4", "3", "2"]


def test_stats_and_runs_endpoints(env):
    base, client, _ = env
    empty = client.get(API).json()
    assert empty["sizes"] is None and empty["next_run_at"] is None and empty["percent_used"] is None

    _clip_files(base)
    cache_runs.run_retention(str(base))
    cache_runs.run_sweep(str(base))
    body = client.get(API).json()

    assert (body["cap_gb"], body["ttl_days"]) == (20, 7)
    assert (body["total_bytes"], body["capped_bytes"]) == (1110, 1100)
    assert body["percent_used"] == 0.0 and body["in_progress"] is False
    assert body["last_runs"][JOB_SWEEP]["job"] == JOB_SWEEP
    assert body["last_runs"][JOB_RETENTION]["job"] == JOB_RETENTION
    assert body["next_run_at"] == body["last_runs"][JOB_SWEEP]["finished_at"] + 3600
    assert body["totals"]["24h"]["runs"] == body["totals"]["7d"]["runs"] == 2
    assert body["warning"]["active"] is False

    runs = client.get(f"{API}/runs").json()["runs"]
    assert [r["job"] for r in runs] == [JOB_SWEEP, JOB_RETENTION]
    assert len(client.get(f"{API}/runs", params={"limit": 1}).json()["runs"]) == 1
    only = client.get(f"{API}/runs", params={"job": JOB_RETENTION}).json()["runs"]
    assert [r["job"] for r in only] == [JOB_RETENTION]
    assert client.get(f"{API}/runs", params={"job": "nope"}).status_code == 422


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "", None),
        ("GET", "/runs", None),
        ("PUT", "/settings", {"cap_gb": 5, "ttl_days": 1}),
        ("POST", "/clear", {"mode": "clear_all"}),
    ],
)
def test_non_admin_forbidden(env, method, path, body):
    base, client, audits = env
    files = _clip_files(base)
    r = client.request(method, API + path, json=body, headers={"x-tier": "org_admin"})
    assert r.status_code == 403
    assert not audits and files["thumb"].exists()


def test_settings_validated_audited_and_applied(env):
    base, client, audits = env
    for cap, ttl in ((0, 7), (10001, 7), (20, -1), (20, 366)):
        assert client.put(f"{API}/settings", json={"cap_gb": cap, "ttl_days": ttl}).status_code == 400
    assert not audits

    r = client.put(f"{API}/settings", json={"cap_gb": 5, "ttl_days": 0})
    assert r.status_code == 200 and r.json() == {"cap_gb": 5, "ttl_days": 0}
    action, kw = audits[0]
    assert action == "preview_cache.settings"
    assert kw["details"] == {"old": {"cap_gb": 20, "ttl_days": 7}, "new": {"cap_gb": 5, "ttl_days": 0}}

    # TTL 0 disables expiry on the next sweep.
    old = _file(_clip_files(base)["preview"].with_name("000002.webp"), age=300 * 86400)
    assert cache_runs.run_sweep(str(base))["expired"] == 0 and old.exists()


@pytest.mark.parametrize(
    ("mode", "kept"),
    [
        ("sweep_now", {"preview", "thumb", "video", "zip", "source"}),
        ("clear_previews", {"thumb", "zip", "source"}),
        ("clear_all", {"zip", "source"}),
    ],
)
def test_clear_modes(env, mode, kept):
    base, client, audits = env
    files = _clip_files(base)

    r = client.post(f"{API}/clear", json={"mode": mode})
    _wait_for_lock()

    assert r.status_code == 202
    assert {name for name, path in files.items() if path.exists()} == kept
    run = cache_runs.list_runs()[0]
    assert (run["id"], run["trigger"], run["mode"], run["error"]) == (r.json()["run_id"], "manual", mode, None)
    assert run["cleared"] == {"sweep_now": 0, "clear_previews": 2, "clear_all": 3}[mode]
    assert audits[0][0] == "preview_cache.clear" and audits[0][1]["details"]["mode"] == mode


def test_clear_does_not_follow_symlinks(env, tmp_path):
    base, client, _ = env
    outside = tmp_path / "outside"
    victims = [
        _file(outside / "videos" / "preview_videos" / "v.mp4"),
        _file(outside / "cache" / "input" / "000001.webp"),
        _file(outside / "thumbs" / "rev.webp"),
        _file(outside / "file.webp"),
    ]
    clip = base / "org" / "proj" / "clips" / "shot"
    (clip / "Frames").mkdir(parents=True)
    (clip / ".preview_cache" / "input").mkdir(parents=True)
    (clip / ".preview_cache" / "input" / "link.webp").symlink_to(outside / "file.webp")
    (clip / ".preview_cache" / "_thumbs").symlink_to(outside / "thumbs")
    other = base / "org" / "proj" / "clips" / "other"
    (other / "Frames").mkdir(parents=True)
    (other / ".preview_cache").symlink_to(outside / "cache")
    (base / ".cache").symlink_to(outside / "videos")

    assert client.post(f"{API}/clear", json={"mode": "clear_all"}).status_code == 202
    _wait_for_lock()

    assert all(victim.exists() for victim in victims)
    assert cache_runs.list_runs()[0]["cleared"] == 0


def test_clear_conflict_and_cooldown(env):
    _, client, _ = env
    token = clip_retention._acquire_lock()
    assert client.post(f"{API}/clear", json={"mode": "sweep_now"}).status_code == 409
    assert client.get(API).json()["in_progress"] is True
    clip_retention._release_lock(token)

    assert client.post(f"{API}/clear", json={"mode": "sweep_now"}).status_code == 202
    _wait_for_lock()
    r = client.post(f"{API}/clear", json={"mode": "sweep_now"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    assert not clip_retention.is_cleanup_running()
    assert client.post(f"{API}/clear", json={"mode": "everything"}).status_code == 422


def test_forced_overflow_warns(env):
    base, client, _ = env
    client.put(f"{API}/settings", json={"cap_gb": 1, "ttl_days": 7})
    clip = base / "org" / "proj" / "clips" / "shot"
    (clip / "Frames").mkdir(parents=True)
    for i in range(cache_runs.OVERFLOW_MIN_EVICTION_RUNS):
        # Sparse files: over the 1 GiB cap without using the disk.
        for name in ("a", "b"):
            path = _file(clip / ".preview_cache" / "input" / f"{i}{name}.webp", 0, age=60)
            os.truncate(path, 600 * 1024 * 1024)
            os.utime(path, (time.time() - 60, time.time() - 60))
        assert cache_runs.run_sweep(str(base))["cap_evicted"] >= 1

    warning = client.get(API).json()["warning"]
    assert warning["active"] is True
    assert "frequent_cap_evictions" in warning["reasons"]


def test_warning_window_ignores_manual_runs():
    manual = [_sweep_record(trigger="manual", cap_evicted=1) for _ in range(10)]
    scheduled = [_sweep_record(cap_evicted=0)]
    warning = cache_runs.overflow_warning(manual + scheduled, None)
    assert warning == {"active": False, "reasons": [], "cap_eviction_runs": 0, "window_runs": 1}


def test_near_cap_warning():
    sizes = {"previews_bytes": 95, "videos_bytes": 0, "thumbnails_bytes": 500}
    sweeps = [_sweep_record(sizes=sizes)]
    assert cache_runs.overflow_warning(sweeps, 100)["reasons"] == ["near_cap_after_sweep"]
    assert cache_runs.overflow_warning(sweeps, 200)["active"] is False
    assert cache_runs.overflow_warning(sweeps, None)["active"] is False


def test_metrics_exposed(env, monkeypatch):
    base, _, _ = env
    monkeypatch.setattr(metrics, "METRICS_ENABLED", True)
    monkeypatch.setattr(metrics, "_METRICS_TOKEN", "")
    monkeypatch.setattr(cache_runs, "_eviction_counts", dict.fromkeys(("ttl", "cap", "orphan"), 0))
    files = _clip_files(base)
    app = FastAPI()
    app.include_router(metrics.router)
    client = TestClient(app)

    _file(files["preview"].with_name("000002.webp"), 50, age=30 * 86400)
    cache_runs.run_sweep(str(base))
    assert 'ck_preview_cache_evictions_total{reason="ttl"} 1' in client.get("/metrics").text
    for name in ("000003.webp", "000004.webp"):
        _file(files["preview"].with_name(name), 50, age=30 * 86400)
    cache_runs.run_sweep(str(base))
    # Losing the stored history must not lower the counter.
    cache_runs.get_pg_conn.__self__.rows.clear()
    last = cache_runs.run_sweep(str(base))
    text = client.get("/metrics").text

    assert 'ck_preview_cache_bytes{kind="videos"} 1000' in text
    assert 'ck_preview_cache_evictions_total{reason="ttl"} 3' in text
    assert 'ck_preview_cache_evictions_total{reason="cap"} 0' in text
    assert f"ck_preview_cache_last_sweep_timestamp {last['finished_at']}" in text


def test_next_run_per_job(env):
    base, client, _ = env
    retention = cache_runs.run_retention(str(base))
    sweep = cache_runs.run_sweep(str(base))
    cache_runs.run_sweep(str(base), trigger="manual")
    body = client.get(API).json()

    assert body["next_run_at"] == sweep["finished_at"] + 3600
    assert body["next_run_at_by_job"] == {
        JOB_SWEEP: sweep["finished_at"] + 3600,
        JOB_RETENTION: retention["finished_at"] + 3600,
    }


class _DownConn:
    def cursor(self):
        raise RuntimeError("database down")


@contextmanager
def _pg_down():
    yield _DownConn()


@contextmanager
def _pg_not_configured():
    yield None


@pytest.mark.parametrize("conn", [_pg_down, _pg_not_configured])
def test_runs_continue_unrecorded_without_postgres(env, monkeypatch, caplog, conn):
    base, client, _ = env
    monkeypatch.setattr(cache_runs, "get_pg_conn", conn)
    files = _clip_files(base)
    old = _file(files["preview"].with_name("000002.webp"), age=30 * 86400)

    first = cache_runs.run_sweep(str(base))
    cache_runs.run_sweep(str(base))

    assert not old.exists() and first["error"] is None
    with pytest.raises(cache_runs.RunHistoryUnavailable):
        cache_runs.list_runs()
    assert sum("Run history unavailable" in r.message for r in caplog.records) == 1
    assert client.get(f"{API}/runs").status_code == 503
    body = client.get(API).json()
    assert body["history_available"] is False and body["last_runs"] == {JOB_SWEEP: None, JOB_RETENTION: None}
    assert body["cap_gb"] is not None
    monkeypatch.setattr(metrics, "METRICS_ENABLED", True)
    monkeypatch.setattr(metrics, "_METRICS_TOKEN", "")
    metrics_app = FastAPI()
    metrics_app.include_router(metrics.router)
    text = TestClient(metrics_app).get("/metrics").text
    assert 'ck_preview_cache_evictions_total{reason="ttl"}' in text
    assert "ck_preview_cache_last_sweep_timestamp" not in text


def test_history_recovers_after_outage(env, monkeypatch, caplog):
    caplog.set_level("INFO", logger=cache_runs.__name__)
    fake = _FakePostgres()
    monkeypatch.setattr(cache_runs, "get_pg_conn", _pg_down)
    cache_runs.record_run(_sweep_record())
    monkeypatch.setattr(cache_runs, "get_pg_conn", fake.conn)
    run = _sweep_record()
    cache_runs.record_run(run)
    assert cache_runs.list_runs() == [run]
    assert any("Run history available again" in r.message for r in caplog.records)


@pytest.mark.parametrize("reply", [0, ConnectionError("redis down")])
def test_failed_renewal_marks_lease_lost(monkeypatch, reply):
    from web.api import redis_client

    class _Redis:
        def eval(self, *args):
            if isinstance(reply, Exception):
                raise reply
            return reply

    monkeypatch.setattr(redis_client, "get_redis", _Redis)
    lease = clip_retention._keep_lock_alive("token", ttl_ms=300)
    deadline = time.time() + 5
    while not lease.lost() and time.time() < deadline:
        time.sleep(0.01)
    assert lease.lost()
    lease.stop()


def test_lease_expires_without_renewal():
    lease = clip_retention._LockLease(10)
    assert not lease.lost()
    lease.renewed_at -= 11
    assert lease.lost()


@pytest.mark.parametrize("mode", ["sweep_now", "clear_all"])
def test_lost_lock_stops_deletion(env, mode):
    base, _, _ = env
    files = _clip_files(base)
    old = [_file(files["preview"].with_name(f"{i:06d}.webp"), age=30 * 86400) for i in range(2, 6)]

    def _lost_after_first_delete() -> bool:
        return not all(path.exists() for path in old + [files["preview"], files["video"]])

    run = cache_runs.run_sweep(str(base), mode=mode, should_stop=_lost_after_first_delete)

    assert run["error"] == "cleanup lock lost"
    assert sum(path.exists() for path in old) == 3
    assert run["expired"] + run["cleared"] == 1
    assert cache_runs.list_runs()[0] == run


def test_lost_lock_stops_retention(env, monkeypatch):
    base, _, _ = env
    clips = [base / "org" / "proj" / "clips" / name for name in ("a", "b", "c")]
    for clip in clips:
        _file(clip / "Output" / "Comp" / "frame.png")

    class _Clip:
        def __init__(self, path):
            self.name, self.root_path = path.name, str(path)

    monkeypatch.setattr("backend.clip_state.scan_clips_dir", lambda *a, **k: [_Clip(p) for p in clips])
    monkeypatch.setattr(clip_retention, "_get_org_tier", lambda _org: "member")
    monkeypatch.setattr(clip_retention, "_get_clip_created_at", lambda *a, **k: 0.0)

    run = cache_runs.run_retention(str(base), should_stop=lambda: not (clips[0] / "Output").exists())

    assert run["error"] == "cleanup lock lost" and run["retention_deleted"] == 1
    assert [(clip / "Output").exists() for clip in clips] == [False, True, True]


def test_standalone_retention_walks_once(env, monkeypatch):
    base, _, _ = env
    calls = []
    monkeypatch.setattr(
        preview_cache,
        "measure_preview_cache",
        lambda _base: calls.append(1) or preview_cache.SweepResult(preview_bytes=1000),
    )
    monkeypatch.setattr(
        clip_retention,
        "cleanup_once",
        lambda _base, *, stats, should_stop: stats.update(attempted=1, deleted=1, cache_bytes_freed=300),
    )

    run = cache_runs.run_retention(str(base))

    assert len(calls) == 1
    assert (run["size_before"], run["size_after"]) == (1000, 700)


@pytest.mark.parametrize("delete_mode", ["outputs", "full"])
def test_cleanup_loop_takes_retention_sizes_from_sweep(env, monkeypatch, delete_mode):
    base, _, _ = env
    clip = base / "org" / "proj" / "clips" / "done"
    _file(clip / "Output" / "Comp" / "frame.png", 7)
    _file(clip / ".preview_cache" / "comp" / "r1" / "512" / "000001.webp", 40)
    _file(clip / ".preview_cache" / "input" / "r1" / "512" / "000001.webp", 5)
    (base / "org" / "proj" / "project.json").write_text('{"created": "2020-01-01T00:00:00"}')
    cache_freed = 40 if delete_mode == "outputs" else 45

    class _Clip:
        name, root_path = "done", str(clip)

    policy = clip_retention.RetentionPolicy(enabled=True, delete_mode=delete_mode, check_interval=0)
    monkeypatch.setattr(clip_retention, "get_retention_policy", lambda: policy)
    monkeypatch.setattr("backend.clip_state.scan_clips_dir", lambda *a, **k: [_Clip()])
    monkeypatch.setattr(clip_retention, "_get_org_tier", lambda _org: "member")
    measured, scans = [], []
    monkeypatch.setattr(preview_cache, "measure_preview_cache", lambda _base: measured.append(1))
    real_scan = preview_cache._scan_cache
    monkeypatch.setattr(preview_cache, "_scan_cache", lambda *a: scans.append(1) or real_scan(*a))
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _timeout: None)
    monkeypatch.setattr(clip_retention, "enforce_deleted_org_stops", lambda *a, **k: None)
    monkeypatch.setattr(clip_retention, "purge_deleted_orgs", lambda *a, **k: stop.set())

    clip_retention.cleanup_loop(str(base), stop)

    assert (measured, len(scans)) == ([], 1)
    retention, sweep = cache_runs.list_runs(JOB_RETENTION)[0], cache_runs.list_runs(JOB_SWEEP)[0]
    assert (retention["size_before"], retention["size_after"]) == (45, 45 - cache_freed)
    assert (sweep["size_before"], sweep["size_after"], sweep["bytes_freed"]) == (45 - cache_freed,) * 2 + (0,)
    assert retention["bytes_freed"] == 7 + cache_freed
    assert "cache_bytes_freed" not in retention


def test_manual_run_releases_lock_when_worker_raises(env, monkeypatch):
    base, _, _ = env

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cache_runs, "run_sweep", _boom)
    cache_runs.start_manual_run(str(base), "sweep_now")
    _wait_for_lock()
