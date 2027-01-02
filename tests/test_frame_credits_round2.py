"""Tests for the ten round-2 review fixes on branch ck/frame-credits."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import logging
import os
import tarfile
import threading
import time
from types import SimpleNamespace

import fakeredis
import pytest
from fastapi import BackgroundTasks
from starlette.requests import Request

from backend.job_queue import GPUJob, JobStatus, JobType
from backend.service import CorridorKeyService
from tests.test_legacy_state_import_postgres import backend  # noqa: F401
from tests.test_user_bans_postgres import postgres_dsn  # noqa: F401
from web.api import credit_guard as cg
from web.api import database, distributed, redis_state, worker
from web.api import gpu_credits as gc
from web.api import legacy_state_import as li
from web.api import orgs as orgs_mod
from web.api.nodes import NodeInfo
from web.api.routes import nodes as N
from web.api.state import InMemoryJobState
from web.node.agent import NodeAgent
from web.node.file_transfer import TransferStats


def _mk_clip(root, count: int, name: str = "shot", fmt: str = "png", names: list[str] | None = None):
    d = root / "p" / "clips" / name / "Frames"
    d.mkdir(parents=True, exist_ok=True)
    (root / "p" / "project.json").write_text(json.dumps({"version": 2, "clips": [name]}))
    if names is not None:
        for fn in names:
            (d / fn).write_bytes(b"frame")
    else:
        for i in range(count):
            (d / f"{i:05d}.{fmt}").write_bytes(b"frame")
    return d.parent


def _mk_outputs(clip_dir, passes: list[str], indices: list[int]):
    dirs = {"fg": ("FG", "exr"), "matte": ("Matte", "exr"), "comp": ("Comp", "png"), "processed": ("Processed", "exr")}
    for p in passes:
        sub, ext = dirs[p]
        out = clip_dir / "Output" / sub
        out.mkdir(parents=True, exist_ok=True)
        for i in indices:
            (out / f"{i:05d}.{ext}").write_bytes(b"data")


@pytest.fixture(params=["mem", "redis"])
def env(request, monkeypatch, tmp_path):
    # One org on both sides keeps the setup small; test_own_gpu.py covers that own jobs are free.
    monkeypatch.setattr("web.api.credit_guard.is_own_gpu", lambda *_: False)
    con, ctr = [], []
    monkeypatch.setattr("web.api.gpu_credits.add_consumed", lambda o, s: con.append((o, s)))
    monkeypatch.setattr("web.api.gpu_credits.add_contributed", lambda o, s, **k: ctr.append((o, s)))
    node = NodeInfo(
        node_id="n1",
        name="n1",
        host="127.0.0.1",
        org_id="org",
        visibility="private",
        status="online",
        last_heartbeat=time.time(),
    )
    if request.param == "redis":
        fakeredis = pytest.importorskip("fakeredis")
        r = fakeredis.FakeRedis(decode_responses=True)
        monkeypatch.setattr(redis_state, "get_redis", lambda: r)
        monkeypatch.setattr(redis_state, "run_script", lambda n, s, keys, args: r.eval(s, len(keys), *keys, *args))
        monkeypatch.setattr(distributed, "shared_client", lambda: r)
        q = redis_state.RedisJobState()
    else:
        monkeypatch.setattr(distributed, "shared_client", lambda: None)
        q = InMemoryJobState()
    monkeypatch.setattr(N, "_check_node_identity", lambda *_: None)
    monkeypatch.setattr(N, "get_queue", lambda: q)
    monkeypatch.setattr(N, "get_service", lambda: CorridorKeyService())
    monkeypatch.setattr(N, "resolve_node_clips_dir", lambda o: str(tmp_path))
    monkeypatch.setattr(
        N,
        "get_node_state",
        lambda: SimpleNamespace(get_node=lambda i: node, set_idle=lambda i: None, set_busy=lambda i, j: None),
    )
    monkeypatch.setattr(N, "_is_user_banned", lambda *_: False)
    monkeypatch.setattr(N, "_get_node_owner_id", lambda *_: None)
    monkeypatch.setattr("web.api.routes.admin.is_maintenance_active", lambda: False)
    monkeypatch.setattr(
        "web.api.node_reputation.get_reputation", lambda *_: SimpleNamespace(completed_jobs=0, failed_jobs=0, score=100)
    )
    for name in ("send_job_status", "send_job_progress", "send_upload_progress", "send_job_warning"):
        monkeypatch.setattr(N.manager, name, lambda *a, **k: None, raising=False)
    monkeypatch.setattr("web.api.node_reputation.record_job_completed", lambda *a, **k: None)
    monkeypatch.setattr("web.api.node_reputation.record_job_failed", lambda *a, **k: None)
    monkeypatch.setattr("web.api.usage_log.record_failed_job", lambda *a, **k: None)
    monkeypatch.setattr("web.api.worker._chain_next_pipeline_step", lambda *a, **k: None)
    return SimpleNamespace(con=con, ctr=ctr, q=q, node=node, kind=request.param, root=tmp_path)


def _drive_agent_upload(job: GPUJob, node_clips_dir: str) -> None:
    """Invoke the real NodeAgent._upload_results and forward accepted files to the server recorder."""
    agent = NodeAgent.__new__(NodeAgent)
    agent._report_progress = lambda *a, **k: (N.report_job_progress("n1", a[0], a[1], a[2], None, **k), True)[1]
    agent._is_cancelled = lambda _i: False

    def _upload_dir(clip_name, pass_name, dir_path, is_cancelled=None, on_progress=None):
        files = sorted(os.listdir(dir_path))
        srv_job, _ = N._job_keyed_clip("n1", job.id)
        non_empty = [fn for fn in files if os.path.getsize(os.path.join(dir_path, fn)) > 0]
        N._record_uploaded_frames(srv_job, pass_name, non_empty)
        return len(files), TransferStats()

    agent.file_transfer = SimpleNamespace(upload_directory=_upload_dir)
    oc = (job.params or {}).get("output_config", {})
    enabled = [
        k
        for k, v in (
            ("fg", oc.get("fg_enabled", False)),
            ("matte", oc.get("matte_enabled", False)),
            ("comp", oc.get("comp_enabled", True)),
            ("processed", oc.get("processed_enabled", True)),
        )
        if v
    ] or None
    agent._upload_results("x", node_clips_dir, job_type=job.job_type.value, job_id=job.id, enabled_outputs=enabled)


# --- 1. Honest Inference jobs via real agent upload path ---


@pytest.mark.parametrize("jt", [JobType.INFERENCE])
@pytest.mark.parametrize(
    "output_config",
    [
        None,
        {"fg_enabled": True, "matte_enabled": True, "comp_enabled": True, "processed_enabled": True},
        {"fg_enabled": False, "matte_enabled": False, "comp_enabled": False, "processed_enabled": True},
    ],
)
@pytest.mark.parametrize("use_shared", [False, True])
def test_fix1_honest_agent_all_gpu_types_charged_and_paid_in_full(env, tmp_path_factory, jt, output_config, use_shared):
    clip_dir = _mk_clip(env.root, 10)
    params = {"_clip_frame_count": 10}
    if output_config is not None:
        params["output_config"] = output_config
    if use_shared:
        env.node.shared_storage = "/shared"
    job = GPUJob(jt, "shot", org_id="org", billable_frames=10, params=params)
    env.q.submit(job)

    payload = asyncio.run(N.get_next_job("n1", SimpleNamespace(state=SimpleNamespace())))["job"]
    assert payload is not None
    assert payload["use_shared_storage"] is use_shared

    oc = output_config or {}
    passes = [
        k
        for k, v in (
            ("fg", oc.get("fg_enabled", False)),
            ("matte", oc.get("matte_enabled", False)),
            ("comp", oc.get("comp_enabled", True)),
            ("processed", oc.get("processed_enabled", True)),
        )
        if v
    ]
    if use_shared:
        _mk_outputs(clip_dir, passes, list(range(10)))
    else:
        node_dir = tmp_path_factory.mktemp("node")
        _mk_outputs(node_dir / "x", passes, list(range(10)))
        _drive_agent_upload(env.q.find_job_by_id(job.id), str(node_dir))

    res = N.report_job_result("n1", N.JobResultRequest(job_id=job.id, status="completed"), None, BackgroundTasks())
    assert res == {"status": "ok"}
    final = env.q.find_job_by_id(job.id)
    assert final.status == JobStatus.COMPLETED, final.error_message
    expected = cg.job_price(jt.value, 10)
    assert env.con == [("org", expected)]
    assert env.ctr == [("org", expected)]


# --- 2a. Shared storage snapshot and fallback ---


def test_fix2a_shared_storage_ignores_stale_counts_overwrites_and_fallback(env):
    clip_dir = _mk_clip(env.root, 5)
    env.node.shared_storage = "/shared"
    _mk_outputs(clip_dir, ["comp", "processed"], list(range(5)))
    # Backdate stale outputs.
    old_ts = time.time() - 3600
    for p in ("Comp", "Processed"):
        for f in (clip_dir / "Output" / p).iterdir():
            os.utime(f, (old_ts, old_ts))

    # Claim with stale outputs present; snapshot captures them.
    j1 = GPUJob(JobType.INFERENCE, "shot", org_id="org", billable_frames=5, params={"_clip_frame_count": 5})
    env.q.submit(j1)
    assert asyncio.run(N.get_next_job("n1", SimpleNamespace(state=SimpleNamespace())))["job"] is not None
    N.report_job_result("n1", N.JobResultRequest(job_id=j1.id, status="completed"), None, BackgroundTasks())
    assert env.q.find_job_by_id(j1.id).status == JobStatus.FAILED
    assert env.con == [] and env.ctr == []

    # Rewriting the exact same filenames with a new mtime counts as fresh work.
    j2 = GPUJob(JobType.INFERENCE, "shot", org_id="org", billable_frames=5, params={"_clip_frame_count": 5})
    env.q.submit(j2)
    assert asyncio.run(N.get_next_job("n1", SimpleNamespace(state=SimpleNamespace())))["job"] is not None
    new_ts = time.time() + 10
    for p in ("Comp", "Processed"):
        for f in (clip_dir / "Output" / p).iterdir():
            f.write_bytes(b"new-content")
            os.utime(f, (new_ts, new_ts))
    N.report_job_result("n1", N.JobResultRequest(job_id=j2.id, status="completed"), None, BackgroundTasks())
    assert env.q.find_job_by_id(j2.id).status == JobStatus.COMPLETED
    assert env.con == [("org", 7.5)] and env.ctr == [("org", 7.5)]

    # Without snapshot (pre-upgrade claim), fallback uses mtime > started_at - 300.
    j3 = GPUJob(JobType.INFERENCE, "shot", org_id="org", billable_frames=5, params={"_clip_frame_count": 5})
    env.q.submit(j3)
    c3 = env.q.claim_job("n1")
    for p in ("Comp", "Processed"):
        for f in (clip_dir / "Output" / p).iterdir():
            os.utime(f, (c3.started_at - 600, c3.started_at - 600))
    N.report_job_result("n1", N.JobResultRequest(job_id=j3.id, status="completed"), None, BackgroundTasks())
    assert env.q.find_job_by_id(j3.id).status == JobStatus.FAILED


# --- 2b. HTTP uploads ignore empty files and validate names ---


def test_fix2b_http_rejects_junk_names_empty_files_and_keeps_odd_sequences(env):
    clip_dir = _mk_clip(env.root, 5)
    j1 = GPUJob(JobType.INFERENCE, "shot", org_id="org", billable_frames=5, params={"_clip_frame_count": 5})
    env.q.submit(j1)
    claimed = env.q.claim_job("n1")
    for p in ("comp", "processed"):
        N._record_uploaded_frames(claimed, p, [f"junk{i}.png" for i in range(5)])
    N.report_job_result("n1", N.JobResultRequest(job_id=j1.id, status="completed"), None, BackgroundTasks())
    assert env.q.find_job_by_id(j1.id).status == JobStatus.FAILED
    assert env.con == [] and env.ctr == []

    # Empty bundle members are not recorded.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("00000.exr")
        info.size = 0
        tar.addfile(info, io.BytesIO(b""))
    raw = buf.getvalue()

    async def _receive():
        yield raw

    req = Request({"type": "http", "headers": [], "method": "POST", "path": "/"})
    req._receive = _receive
    req.stream = _receive
    count, _bytes, saved = asyncio.run(N._receive_bundle("n1", str(clip_dir), "Output/Processed", req))
    assert count == 0 and saved == []

    # Odd-named image sequence (no trailing digits) falls back to 0-based positions.
    odd_dir = _mk_clip(env.root / "odd", 0, names=["alpha.png", "beta.png", "gamma.png"])
    odd_clip = SimpleNamespace(
        input_asset=SimpleNamespace(
            asset_type="sequence", frame_count=3, get_frame_files=lambda: ["alpha.png", "beta.png", "gamma.png"]
        ),
        root_path=str(odd_dir),
    )
    assert N._expected_frame_indices(GPUJob(JobType.INFERENCE, "shot"), odd_clip) == {0, 1, 2}

    # Video & 1001-based sequence & frame range matching.
    vid_clip = SimpleNamespace(input_asset=SimpleNamespace(asset_type="video", frame_count=100))
    j_range = GPUJob(JobType.INFERENCE, "v", params={"frame_range": [10, 19]})
    assert N._expected_frame_indices(j_range, vid_clip) == set(range(10, 20))
    assert N._matches_expected_frame("00010.exr", set(range(10, 20))) is True
    assert N._matches_expected_frame("00099.exr", set(range(10, 20))) is False
    seq_clip = SimpleNamespace(
        input_asset=SimpleNamespace(
            asset_type="sequence",
            frame_count=3,
            get_frame_files=lambda: ["shot_1001.exr", "shot_1002.exr", "shot_1003.exr"],
        )
    )
    assert N._expected_frame_indices(GPUJob(JobType.INFERENCE, "s"), seq_clip) == {1001, 1002, 1003}


# --- 3. Transfer mode stored at claim and consistent owner lookup fallback ---


def test_fix3_transfer_mode_stored_at_claim_for_ownerless_admin_node(env, monkeypatch):
    clip_dir = _mk_clip(env.root, 5)
    env.node.shared_storage = "/mnt"
    env.node.org_id = "adminorg"
    env.node.visibility = "shared"
    env.node.owner_user_id = ""
    monkeypatch.setattr(N, "_get_node_owner_id", lambda *_: "admin")
    monkeypatch.setattr(
        "web.api.users.get_user_store",
        lambda: SimpleNamespace(get_user=lambda u: SimpleNamespace(tier="platform_admin")),
    )

    j = GPUJob(JobType.INFERENCE, "shot", org_id="org", billable_frames=5, params={"_clip_frame_count": 5})
    env.q.submit(j)
    payload = asyncio.run(N.get_next_job("n1", SimpleNamespace(state=SimpleNamespace())))["job"]
    assert payload["use_shared_storage"] is True
    _mk_outputs(clip_dir, ["comp", "processed"], list(range(5)))

    # Even with request=None and owner_user_id="", result honors the stored "shared" mode.
    res = N.report_job_result("n1", N.JobResultRequest(job_id=j.id, status="completed"), None, BackgroundTasks())
    assert res == {"status": "ok"}
    assert env.q.find_job_by_id(j.id).status == JobStatus.COMPLETED
    assert env.con == [("org", 7.5)]


def test_expected_frames_are_fixed_at_claim(env, monkeypatch):
    """An extraction that starts after the claim must not shrink what the node is paid for."""
    clip_dir = _mk_clip(env.root, 12)
    env.node.shared_storage = "/shared"
    j = GPUJob(JobType.INFERENCE, "shot", org_id="org", billable_frames=12, params={"_clip_frame_count": 12})
    env.q.submit(j)
    assert asyncio.run(N.get_next_job("n1", SimpleNamespace(state=SimpleNamespace())))["job"] is not None
    _mk_outputs(clip_dir, ["comp", "processed"], list(range(12)))
    monkeypatch.setattr(N, "_expected_frame_indices", lambda *_: {0, 1})
    N.report_job_result("n1", N.JobResultRequest(job_id=j.id, status="completed"), None, BackgroundTasks())
    assert env.con == [("org", 18.0)] and env.ctr == [("org", 18.0)]


def test_claim_info_round_trip_in_redis(monkeypatch):
    client = fakeredis.FakeStrictRedis(decode_responses=True)
    monkeypatch.setattr(distributed, "shared_client", lambda: client)
    j = GPUJob(JobType.INFERENCE, "shot", org_id="org")
    assert N._get_claim_info(j) is None
    for frames in (None, {1001, 1002, 1003, 1010}):
        N._record_claim_info(j, True, frames, SimpleNamespace(org_id="org"))
        assert N._get_claim_info(j) == ("shared", frames, "org", True)


# --- 4. Legacy JSON import scales old format once and skips new format ---


def test_fix4_legacy_import_scales_once_and_skips_new_format(backend, postgres_dsn):  # noqa: F811
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM ck.gpu_credits; DELETE FROM ck.credit_grants;")

    li._copy_into_table("gpu_credits", {"o1": {"contributed_seconds": 3600, "consumed_seconds": 5000}})
    li._copy_into_table(
        "credit_grants",
        {"o1:monthly:2026-12": {"org_id": "o1", "grant_type": "monthly", "period": "2026-12", "seconds": 3600}},
    )
    c = gc.get_org_credits("o1")
    assert c.free_seconds == 7200 and c.contributed_seconds == 7200
    assert cg.Budget(org=c, others=[]).available() == 2200.0

    # Re-import does not multiply again.
    li._copy_into_table(
        "credit_grants",
        {"o1:monthly:2026-12": {"org_id": "o1", "grant_type": "monthly", "period": "2026-12", "seconds": 3600}},
    )
    assert gc.get_org_credits("o1").free_seconds == 7200

    # New-format file (has granted_seconds/free_seconds) is NOT scaled.
    li._copy_into_table(
        "gpu_credits",
        {"o2": {"contributed_seconds": 7200, "consumed_seconds": 0, "granted_seconds": 0}},
    )
    li._copy_into_table(
        "credit_grants",
        {"o2:monthly:2026-12": {"org_id": "o2", "grant_type": "monthly", "period": "2026-12", "seconds": 3600}},
    )
    c2 = gc.get_org_credits("o2")
    assert c2.free_seconds == 3600 and c2.contributed_seconds == 7200


# --- 5. Chaining retries credit lock and warns instead of raising 503 ---


def test_fix5_chain_lock_failure_warns_without_failing_completed_job(monkeypatch, tmp_path):
    _mk_clip(tmp_path, 5)
    q = InMemoryJobState()
    warned = []
    attempts = {"n": 0}
    timeouts = []

    monkeypatch.setattr(
        orgs_mod, "get_org_store", lambda: SimpleNamespace(get_org=lambda o, **k: SimpleNamespace(owner_id="u"))
    )
    monkeypatch.setattr(worker.manager, "send_job_warning", lambda *a, **k: warned.append(a))
    monkeypatch.setattr(worker.manager, "send_job_status", lambda *a, **k: None)
    monkeypatch.setattr("web.api.credit_guard.charge_job", lambda *a, **k: 0)
    monkeypatch.setattr("web.api.org_isolation.resolve_node_clips_dir", lambda o: str(tmp_path))
    monkeypatch.setattr(worker, "_execute_extraction", lambda *a: None)

    class BusyLock:
        def __enter__(self):
            attempts["n"] += 1
            raise distributed.LockTimeout("busy")

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(
        "web.api.credit_guard.owner_credit_lock", lambda o, **k: timeouts.append(k["timeout"]) or BusyLock()
    )
    monkeypatch.setattr(worker.time, "sleep", lambda *_: None)

    j = GPUJob(JobType.VIDEO_EXTRACT, "shot", org_id="o", params={"pipeline": True})
    q.submit(j)
    claimed = q.claim_job("local:a")
    worker._run_job_inner(CorridorKeyService(), claimed, q, str(tmp_path))
    assert claimed.status == JobStatus.COMPLETED
    assert attempts["n"] == 3
    assert sum(timeouts) < 30  # the node agent gives up on its request after 30 s
    assert any("Pipeline stopped" in str(w) for w in warned)


# --- 6. Missing clip fails at claim and multi-GPU pool path checks clip ---


@pytest.mark.parametrize("cancelled", [False, True])
def test_job_the_gpu_pool_cannot_take_is_not_left_running(monkeypatch, tmp_path, cancelled):
    import web.api.gpu_pool as gp

    q = InMemoryJobState()
    q.submit(GPUJob(JobType.INFERENCE, "shot"))
    stop = threading.Event()

    class BusyPool:
        gpu_count = 2

        def set_callbacks(self, **_k):
            pass

        def start(self):
            pass

        def stop(self):
            pass

        def has_idle_gpu(self):
            return True

        def submit(self, job, _clips_dir):
            if cancelled:
                q.cancel_job(job)
            stop.set()
            return False

    monkeypatch.setattr(gp, "GPUWorkerPool", BusyPool)
    monkeypatch.setattr(worker, "local_gpu_capable", lambda force=False: (True, None))
    monkeypatch.setattr(worker, "local_gpu_allowed", lambda: True)
    monkeypatch.setattr(worker, "_local_gpu_enabled", True)
    monkeypatch.setattr(worker.gpu_sandbox, "enabled", lambda: False)
    monkeypatch.setattr(worker, "is_draining", lambda: False)
    monkeypatch.setattr(worker, "verify_clip_frame_count", lambda *_a: None)
    monkeypatch.setattr(worker, "_find_clip", lambda *_a: None)

    worker.worker_loop(SimpleNamespace(), q, str(tmp_path), stop, 2, 1)
    assert q.running_jobs == []
    jobs = q.history_snapshot if cancelled else q.queue_snapshot
    assert [j.status for j in jobs] == [JobStatus.CANCELLED if cancelled else JobStatus.QUEUED]


@pytest.mark.parametrize("read_error", [False, True])
def test_fix6_missing_clip_fails_at_claim_and_pool_checks_clip(monkeypatch, tmp_path, read_error):
    j = GPUJob(JobType.INFERENCE, "shot", billable_frames=1, params={"_clip_frame_count": 1})
    msg = worker.verify_clip_frame_count(j, None)
    assert msg is not None and "missing" in msg.lower()

    # Multi-GPU pool path fails swapped clip instead of calling gpu_subprocess_pool.submit.
    _mk_clip(tmp_path, 10)
    q = InMemoryJobState()
    q.submit(GPUJob(JobType.INFERENCE, "shot", billable_frames=1, params={"_clip_frame_count": 1}))
    submitted_to_pool = []
    stop = threading.Event()

    class FakePool:
        gpu_count = 2

        def set_callbacks(self, **k):
            pass

        def start(self):
            pass

        def stop(self):
            pass

        def has_idle_gpu(self):
            return True

        def submit(self, job, cdir):
            submitted_to_pool.append(job.id)
            return True

    import web.api.gpu_pool as gp

    monkeypatch.setattr(gp, "GPUWorkerPool", FakePool)
    monkeypatch.setattr(worker, "local_gpu_capable", lambda force=False: (True, None))
    monkeypatch.setattr(worker, "local_gpu_allowed", lambda: True)
    monkeypatch.setattr(worker, "_local_gpu_enabled", True)
    monkeypatch.setattr(worker.gpu_sandbox, "enabled", lambda: False)
    monkeypatch.setattr(worker, "is_draining", lambda: False)
    monkeypatch.setattr(worker.manager, "send_job_status", lambda *a, **k: stop.set())

    if read_error:
        # An unexpected error must fail the job, not end the dispatcher thread.
        def _broken(*_a):
            raise OSError("disk")

        monkeypatch.setattr(worker, "_find_clip", _broken)

    t = threading.Thread(
        target=worker.worker_loop,
        args=(CorridorKeyService(), q, str(tmp_path), stop, 2, 1),
    )
    t.start()
    t.join(timeout=5)
    assert submitted_to_pool == []
    assert q.history_snapshot[0].status == JobStatus.FAILED


# --- 7. Monthly grant writes ledger and balance in one transaction ---


def test_fix7_monthly_grant_rolls_back_ledger_on_balance_error(backend):  # noqa: F811
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM ck.credit_grants; DELETE FROM ck.gpu_credits;")
        cur.execute("ALTER TABLE ck.gpu_credits DROP COLUMN granted_seconds")

    import psycopg2

    with pytest.raises(psycopg2.Error):
        gc.grant_monthly_credits("z", "2027-01", 7200)

    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM ck.credit_grants WHERE org_id = 'z'")
        assert cur.fetchone()[0] == 0
        cur.execute("ALTER TABLE ck.gpu_credits ADD COLUMN granted_seconds DOUBLE PRECISION NOT NULL DEFAULT 0")

    assert gc.grant_monthly_credits("z", "2027-01", 7200) is True
    assert gc.get_org_credits("z").free_seconds == 7200


# --- 8. Migration 019 downgrade + re-upgrade keeps available hours equal ---


def test_fix8_migration_019_downgrade_preserves_available_hours(backend, postgres_dsn):  # noqa: F811
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM ck.gpu_credits")
    gc.add_contributed("a", 3600, kind="monthly")
    gc.add_contributed("a", 7200, kind="admin")
    gc.add_consumed("a", 5000)
    before = cg.Budget(org=gc.get_org_credits("a"), others=[]).available()
    assert before == 5800.0

    spec = importlib.util.spec_from_file_location("m019", "web/api/migrations/versions/019_granted_credits_no_bonus.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _Op:
        @staticmethod
        def execute(q):
            with database.get_pg_conn() as conn, conn.cursor() as cur:
                cur.execute(q)

    mod.op = _Op
    mod.downgrade()
    # Pre-019 formula: (contributed - free)*2 + free*2 - consumed.
    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT contributed_seconds, free_seconds, consumed_seconds FROM ck.gpu_credits WHERE org_id = 'a'")
        contrib, free, consumed = cur.fetchone()
    assert (contrib - free) * 2 + free * 2 - consumed == before

    mod.upgrade()
    after = cg.Budget(org=gc.get_org_credits("a"), others=[]).available()
    assert after == before


# --- 9. JSON settle keeps owner's granted_seconds ---


def test_fix9_json_settle_keeps_granted_seconds():
    blob = {
        "gpu_credits": {
            "home": {"contributed_seconds": 7200, "consumed_seconds": 0, "free_seconds": 0, "granted_seconds": 7200},
            "team": {"contributed_seconds": 0, "consumed_seconds": 0, "free_seconds": 0, "granted_seconds": 0},
        }
    }
    st = SimpleNamespace(
        get_setting=lambda k, d: json.loads(json.dumps(blob.get(k, d))),
        set_setting=lambda k, v: blob.__setitem__(k, v),
    )
    assert gc._from_blob("home", blob["gpu_credits"]["home"]).own_allowance(2.0) == 7200.0
    gc._settle_in_storage(st, "team", "home", 2.0)
    assert blob["gpu_credits"]["home"]["granted_seconds"] == 7200
    assert gc._from_blob("home", blob["gpu_credits"]["home"]).own_allowance(2.0) == 7200.0


# --- 10. Failed charge is logged with job id and amount and does not abort ---


def test_fix10_failed_charge_logs_and_continues(monkeypatch, caplog):
    monkeypatch.setattr("web.api.gpu_credits.add_consumed", lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
    monkeypatch.setattr(
        "web.api.gpu_credits.add_contributed", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down"))
    )
    job = GPUJob(JobType.INFERENCE, "shot", id="job123", org_id="org", billable_frames=10, status=JobStatus.COMPLETED)
    node = NodeInfo(node_id="n1", name="n1", host="x", org_id="node-org", visibility="shared")
    with caplog.at_level(logging.ERROR, logger="web.api.credit_guard"):
        amount = cg.charge_job(job, status="completed", node=node, node_id="n1")
    assert amount == 15.0
    text = "\n".join(r.message for r in caplog.records)
    assert "job123" in text and "15.0" in text
