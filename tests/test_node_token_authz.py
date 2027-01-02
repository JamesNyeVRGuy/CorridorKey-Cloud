"""Node-token authorization: file access, unbound tokens, node takeover, and host redaction."""

from __future__ import annotations

import io
import tarfile
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.job_queue import GPUJob, JobStatus, JobType
from web.api.auth import UserContext
from web.api.nodes import GPUSlot, NodeInfo
from web.api.routes import nodes as nodes_routes
from web.api.routes import nodes_mgmt as mgmt_routes

TOKEN_A = "tok-a-0123456789"
TOKEN_B = "tok-b-0123456789"


class _Queue:
    def __init__(self, jobs):
        self.jobs = {j.id: j for j in jobs}

    def is_cancel_requested(self, job):
        return job.is_cancelled

    def find_job_by_id(self, job_id):
        return self.jobs.get(job_id)


class _NodeState:
    def __init__(self, nodes=()):
        self.nodes = {n.node_id: n for n in nodes}
        self.registered = []

    def get_node(self, node_id):
        return self.nodes.get(node_id)

    def list_nodes(self):
        return list(self.nodes.values())

    def register(self, info):
        self.registered.append(info)
        self.nodes[info.node_id] = info

    def update_node(self, node_id, node):
        self.nodes[node_id] = node


def _clip(root, name):
    return SimpleNamespace(name=name, root_path=str(root / name))


def _seed_token(raw_token, org_id, *, created_by, node_id=None, label="", revoked=False):
    from web.api import database
    from web.api.node_tokens import PREVIEW_LENGTH, hash_token

    with database.get_pg_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ck.orgs (org_id, name, owner_id) VALUES (%s, %s, %s) ON CONFLICT (org_id) DO NOTHING",
            (org_id, org_id, created_by),
        )
        cur.execute(
            """INSERT INTO ck.node_tokens
               (token_hash, token_preview, org_id, label, created_by, created_at, last_used_at, node_id, revoked)
               VALUES (%s, %s, %s, %s, %s, 0, 0, %s, %s)""",
            (hash_token(raw_token), raw_token[:PREVIEW_LENGTH], org_id, label, created_by, node_id, revoked),
        )


@pytest.fixture
def env(tmp_path, migrated_postgres, monkeypatch):
    """Two orgs with one clip each; token A belongs to org-a, token B to org-b."""
    from web.api import database, node_tokens
    from web.api import orgs as orgs_mod
    from web.api.node_tokens import hash_token

    for org, clip in (("org-a", "shotA"), ("org-b", "shotB")):
        frames = tmp_path / org / clip / "Frames"
        frames.mkdir(parents=True)
        for i in range(3):
            (frames / f"{i:05d}.png").write_bytes(b"x")

    monkeypatch.setattr(orgs_mod, "_org_store", None)
    monkeypatch.setattr(node_tokens, "_store", None)
    _seed_token(TOKEN_A, "org-a", created_by="user-a", node_id="node-a", label="a")
    _seed_token(TOKEN_B, "org-b", created_by="user-b", node_id="node-b", label="b")
    store = node_tokens.get_node_token_store()

    def unbind(raw_token):
        with database.get_pg_conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE ck.node_tokens SET node_id = NULL WHERE token_hash = %s", (hash_token(raw_token),))

    def revoke(raw_token):
        assert store.revoke(hash_token(raw_token))

    def node_id_of(raw_token):
        with database.get_pg_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT node_id FROM ck.node_tokens WHERE token_hash = %s", (hash_token(raw_token),))
            row = cur.fetchone()
            return row[0] if row else None

    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "")
    monkeypatch.setattr(nodes_routes, "_is_user_banned", lambda _owner: False)
    monkeypatch.setattr("web.api.auth.is_banned", lambda _owner: False)

    job_a = GPUJob(JobType.INFERENCE, "shotA", claimed_by="node-a", org_id="org-a")
    job_a.status = JobStatus.RUNNING
    job_b = GPUJob(JobType.INFERENCE, "shotB", claimed_by="node-b", org_id="org-b")
    job_b.status = JobStatus.RUNNING
    queue = _Queue([job_a, job_b])
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)

    def scan(clips_dir):
        from pathlib import Path

        base = Path(clips_dir)
        return [_clip(base, p.name) for p in base.iterdir()] if base.is_dir() else []

    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=scan))
    monkeypatch.setattr(nodes_routes, "resolve_node_clips_dir", lambda org_id: str(tmp_path / (org_id or "none")))

    state = _NodeState(
        [
            NodeInfo(node_id="node-a", name="a", host="10.0.0.1", org_id="org-a", owner_user_id="user-a"),
            NodeInfo(
                node_id="node-b",
                name="b",
                host="10.0.0.2",
                org_id="org-b",
                owner_user_id="user-b",
                visibility="shared",
            ),
        ]
    )
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: state)

    app = FastAPI()
    app.include_router(nodes_routes.router)
    return SimpleNamespace(
        client=TestClient(app),
        tokens=store,
        add_token=_seed_token,
        unbind=unbind,
        revoke=revoke,
        node_id=node_id_of,
        job_a=job_a,
        job_b=job_b,
        state=state,
        root=tmp_path,
        queue=queue,
    )


def _h(token):
    return {"Authorization": f"Bearer {token}"}


# --- File access ---------------------------------------------------------------------------


def test_own_claimed_job_can_list_download_and_upload(env):
    c, job = env.client, env.job_a
    r = c.get(f"/api/nodes/node-a/files/shotA/input?job_id={job.id}", headers=_h(TOKEN_A))
    assert r.status_code == 200
    assert r.json()["files"] == ["00000.png", "00001.png", "00002.png"]

    r = c.get(f"/api/nodes/node-a/files/shotA/input/00001.png?job_id={job.id}", headers=_h(TOKEN_A))
    assert r.status_code == 200

    r = c.get(f"/api/nodes/node-a/files/shotA/input/bundle?job_id={job.id}", headers=_h(TOKEN_A))
    assert r.status_code == 200

    r = c.post(
        f"/api/nodes/node-a/files/shotA/fg/00000.exr?job_id={job.id}",
        headers=_h(TOKEN_A),
        files={"file": ("00000.exr", b"data")},
    )
    assert r.status_code == 200
    assert (env.root / "org-a" / "shotA" / "Output" / "FG" / "00000.exr").read_bytes() == b"data"


def _tar_bytes():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("00000.exr")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"evil"))
    return buf.getvalue()


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("get", "/files/shotB/input", {}),
        ("get", "/files/shotB/input/00000.png", {}),
        ("get", "/files/shotB/input/bundle", {}),
        ("post", "/files/shotB/fg/00000.exr", {"files": {"file": ("00000.exr", b"evil")}}),
        ("post", "/files/shotB/fg/bundle", {"content": _tar_bytes()}),
    ],
)
def test_other_orgs_job_id_is_rejected(env, method, path, kwargs):
    """The reported bug: a node passing another org's job_id reached that org's clip."""
    r = getattr(env.client, method)(f"/api/nodes/node-a{path}?job_id={env.job_b.id}", headers=_h(TOKEN_A), **kwargs)
    assert r.status_code == 404
    assert not (env.root / "org-b" / "shotB" / "Output").exists()


def test_file_access_needs_a_job_id(env):
    r = env.client.get("/api/nodes/node-a/files/shotA/input", headers=_h(TOKEN_A))
    assert r.status_code == 404


def test_file_access_rejects_a_different_clip_than_the_job(env):
    (env.root / "org-a" / "other" / "Frames").mkdir(parents=True)
    r = env.client.get(f"/api/nodes/node-a/files/other/input?job_id={env.job_a.id}", headers=_h(TOKEN_A))
    assert r.status_code == 404


def test_file_access_rejects_jobs_that_are_not_running(env):
    env.job_a.status = JobStatus.COMPLETED
    r = env.client.get(f"/api/nodes/node-a/files/shotA/input?job_id={env.job_a.id}", headers=_h(TOKEN_A))
    assert r.status_code == 404


def test_file_access_rejects_jobs_claimed_by_another_node(env):
    env.job_a.claimed_by = "node-z"
    r = env.client.get(f"/api/nodes/node-a/files/shotA/input?job_id={env.job_a.id}", headers=_h(TOKEN_A))
    assert r.status_code == 404


# --- Unbound tokens ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/nodes/node-b/logs"),
        ("get", "/api/nodes/node-b/health"),
        ("get", "/api/nodes/probe/files/shotB/input"),
        ("post", "/api/nodes/node-b/heartbeat"),
    ],
)
def test_unbound_token_can_only_register(env, method, path):
    env.unbind(TOKEN_A)
    kwargs = {"json": {"vram_free_gb": 1, "status": "idle"}} if method == "post" else {}
    r = getattr(env.client, method)(path, headers=_h(TOKEN_A), **kwargs)
    assert r.status_code == 403
    assert r.json()["detail"] == "Register this node before using its token"


# --- Registration takeover -----------------------------------------------------------------

REGISTER = {"name": "n", "host": "h", "gpu_name": "g", "vram_total_gb": 24, "vram_free_gb": 24}


def test_cannot_register_as_a_node_bound_to_another_token(env):
    env.unbind(TOKEN_A)
    r = env.client.post("/api/nodes/register", headers=_h(TOKEN_A), json={**REGISTER, "node_id": "node-b"})
    assert r.status_code == 403
    assert env.state.nodes["node-b"].org_id == "org-b"
    assert env.state.registered == []


def test_cannot_register_as_another_orgs_node_after_its_token_is_revoked(env):
    env.revoke(TOKEN_B)
    env.unbind(TOKEN_A)
    r = env.client.post("/api/nodes/register", headers=_h(TOKEN_A), json={**REGISTER, "node_id": "node-b"})
    assert r.status_code == 403
    assert r.json()["detail"] == "This node id belongs to another owner"


def test_cannot_take_over_an_online_legacy_node(env):
    legacy = NodeInfo(node_id="legacy-1", name="l", host="10.0.0.9")
    env.state.nodes["legacy-1"] = legacy
    env.unbind(TOKEN_A)
    r = env.client.post("/api/nodes/register", headers=_h(TOKEN_A), json={**REGISTER, "node_id": "legacy-1"})
    assert r.status_code == 403
    assert r.json()["detail"] == "This node id is in use by another node"


def test_offline_legacy_node_can_move_to_a_token(env):
    legacy = NodeInfo(node_id="legacy-1", name="l", host="10.0.0.9", last_heartbeat=0)
    env.state.nodes["legacy-1"] = legacy
    env.unbind(TOKEN_A)
    r = env.client.post("/api/nodes/register", headers=_h(TOKEN_A), json={**REGISTER, "node_id": "legacy-1"})
    assert r.status_code == 200


def test_owner_can_re_register_its_own_node(env):
    r = env.client.post("/api/nodes/register", headers=_h(TOKEN_A), json={**REGISTER, "node_id": "node-a"})
    assert r.status_code == 200


def test_fresh_token_registers_a_new_node_id(env):
    env.unbind(TOKEN_A)
    r = env.client.post("/api/nodes/register", headers=_h(TOKEN_A), json={**REGISTER, "node_id": "brand-new"})
    assert r.status_code == 200
    assert env.node_id(TOKEN_A) == "brand-new"


# --- Redaction -----------------------------------------------------------------------------


def test_safe_dict_hides_host_and_job_ids():
    node = NodeInfo(
        node_id="n",
        name="n",
        host="203.0.113.7",
        current_job_id="job-1",
        gpus=[GPUSlot(index=0, name="g", status="busy", current_job_id="job-1")],
    )
    data = node.to_safe_dict()
    assert data["host"] == "***"
    assert data["current_job_id"] is None
    assert data["gpus"][0]["current_job_id"] is None
    assert data["gpus"][0]["status"] == "busy"


def test_node_token_listing_is_redacted(env):
    env.state.nodes["node-b"].current_job_id = env.job_b.id
    r = env.client.get("/api/nodes", headers=_h(TOKEN_A))
    assert r.status_code == 200
    rows = {n["node_id"]: n for n in r.json()}
    assert set(rows) == {"node-a", "node-b"}  # own node + shared node
    assert all(n["host"] == "***" for n in rows.values())
    assert rows["node-b"]["current_job_id"] is None


def test_node_broadcasts_are_redacted(env, monkeypatch):
    sent = []
    monkeypatch.setattr(nodes_routes.manager, "send_node_update", lambda data, org_id=None: sent.append(data))
    env.client.post("/api/nodes/node-a/pause", headers=_h(TOKEN_A))
    env.client.post("/api/nodes/register", headers=_h(TOKEN_A), json={**REGISTER, "node_id": "node-a"})
    assert sent, "expected node:update broadcasts"
    assert all(d["host"] == "***" and d["current_job_id"] is None for d in sent)


def _farm(monkeypatch, viewer, *, org_admin):
    node = NodeInfo(node_id="n1", name="n1", host="198.51.100.4", org_id="org-1", visibility="private")

    class FakeOrgStore:
        def get_org(self, org_id):
            return SimpleNamespace(name="Org")

        def is_member(self, _org_id, _user_id):
            return True

        def is_org_admin(self, _org_id, _user_id):
            return org_admin

        def list_user_orgs(self, _user_id):
            return [SimpleNamespace(org_id="org-1")]

    app = FastAPI()
    app.include_router(mgmt_routes.router)
    app.dependency_overrides[mgmt_routes.require_member] = lambda: viewer
    monkeypatch.setattr(mgmt_routes, "AUTH_ENABLED", True)
    monkeypatch.setattr(mgmt_routes, "get_current_user", lambda _req: viewer)
    monkeypatch.setattr(mgmt_routes, "get_node_state", lambda: SimpleNamespace(list_nodes=lambda: [node]))
    monkeypatch.setattr(mgmt_routes, "get_org_store", lambda: FakeOrgStore())
    monkeypatch.setattr("web.api.deps.get_queue", lambda: SimpleNamespace(running_jobs=[]))
    monkeypatch.setattr("web.api.node_reputation.get_all_reputations", lambda: [])
    return TestClient(app).get("/api/farm").json()[0]


def test_org_admin_does_not_see_node_host(monkeypatch):
    viewer = UserContext(user_id="u-1", email="a@example.com", tier="member")
    entry = _farm(monkeypatch, viewer, org_admin=True)
    assert entry["can_manage"] is True
    assert entry["host"] == "***"


def test_member_does_not_see_node_host(monkeypatch):
    viewer = UserContext(user_id="u-1", email="m@example.com", tier="member")
    entry = _farm(monkeypatch, viewer, org_admin=False)
    assert entry["host"] == "***"


def test_platform_admin_sees_node_host(monkeypatch):
    viewer = UserContext(user_id="u-0", email="p@example.com", tier="platform_admin")
    entry = _farm(monkeypatch, viewer, org_admin=False)
    assert entry["host"] == "198.51.100.4"


# --- Node agent ----------------------------------------------------------------------------


def test_agent_uses_one_file_transfer_per_job_thread():
    from web.node.agent import NodeAgent

    agent = NodeAgent.__new__(NodeAgent)
    agent.main_url = "http://server"
    agent.node_id = "n1"
    seen = {}

    def grab(name):
        t = agent.file_transfer
        t.set_job_id(f"job-{name}")
        seen[name] = t

    threads = [threading.Thread(target=grab, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen["a"] is not seen["b"]
    assert seen["a"]._job_id == "job-a" and seen["b"]._job_id == "job-b"
    assert agent.file_transfer is agent.file_transfer  # stable within one thread


# --- Job reports: only the claiming node may complete, fail, or update a job ---


@pytest.fixture
def report_env(env, monkeypatch):
    """Adds queue mutators and records credit movements."""
    credits = []
    calls = []

    def _set(job, status):
        calls.append((job.id, status))
        job.status = status

    env.queue.complete_job = lambda job, settlement=None: _set(job, JobStatus.COMPLETED)
    env.queue.mark_cancelled = lambda job, settlement=None: _set(job, JobStatus.CANCELLED)
    env.queue.fail_job = lambda job, err: _set(job, JobStatus.FAILED)
    env.queue.update_job = lambda job: calls.append((job.id, "update"))
    env.queue.remove_settlement = lambda sid: None
    env.state.set_idle = lambda node_id: None

    def _fake_settle(charge):
        if charge["debit_org"] and charge["debit_seconds"] > 0:
            credits.append(("consumed", charge["debit_org"], charge["debit_seconds"]))
        if charge["credit_org"] and charge["credit_seconds"] > 0:
            credits.append(("contributed", charge["credit_org"], charge["credit_seconds"]))
        return True

    monkeypatch.setattr("web.api.gpu_credits.settle", _fake_settle)
    monkeypatch.setattr("web.api.node_reputation.record_job_completed", lambda *a, **k: None)
    monkeypatch.setattr("web.api.node_reputation.record_job_failed", lambda *a, **k: None)
    monkeypatch.setattr("web.api.worker._chain_next_pipeline_step", lambda *a, **k: None)
    sent = []
    monkeypatch.setattr(nodes_routes.manager, "send_job_status", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(nodes_routes.manager, "send_job_progress", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(nodes_routes.manager, "send_job_warning", lambda *a, **k: sent.append(a))
    env.credits, env.calls, env.sent = credits, calls, sent
    for job in (env.job_a, env.job_b):
        job.started_at = 1.0
        job.billable_frames = 10
    return env


def _queued_job(env, org="org-b", claimed_by=None, status=JobStatus.QUEUED):
    job = GPUJob(JobType.INFERENCE, "shotB", claimed_by=claimed_by, org_id=org)
    job.status = status
    job.started_at = 1.0
    env.queue.jobs[job.id] = job
    return job


@pytest.mark.parametrize("status", ["completed", "cancelled", "failed"])
@pytest.mark.parametrize("claimed_by", [None, "local", "node-b"])
def test_job_result_from_non_claiming_node_changes_nothing(report_env, status, claimed_by):
    env = report_env
    job_status = JobStatus.QUEUED if claimed_by is None else JobStatus.RUNNING
    victim = _queued_job(env, claimed_by=claimed_by, status=job_status)
    r = env.client.post(
        "/api/nodes/node-a/job-result",
        json={"job_id": victim.id, "status": status},
        headers={"Authorization": f"Bearer {TOKEN_A}"},
    )
    assert r.status_code in (200, 403)
    if r.status_code == 200:
        assert r.json()["status"] == "ignored"
    assert victim.status == job_status
    assert env.credits == [] and env.calls == [] and env.sent == []


def test_job_result_replay_does_not_double_charge(report_env, monkeypatch):
    # One org on both sides keeps the setup small; test_own_gpu.py covers that own jobs are free.
    monkeypatch.setattr("web.api.credit_guard.is_own_gpu", lambda *_: False)
    env = report_env
    # Record uploaded frames for the enabled output passes so completion is paid.
    names = [f"frame_{i:04d}.png" for i in range(env.job_a.billable_frames)]
    for pass_name in nodes_routes._enabled_output_passes(env.job_a):
        nodes_routes._record_uploaded_frames(env.job_a, pass_name, names)
    body = {"job_id": env.job_a.id, "status": "completed"}
    hdr = {"Authorization": f"Bearer {TOKEN_A}"}
    assert env.client.post("/api/nodes/node-a/job-result", json=body, headers=hdr).json()["status"] == "ok"
    charged = list(env.credits)
    assert [c[0] for c in charged] == ["consumed", "contributed"]
    r = env.client.post("/api/nodes/node-a/job-result", json=body, headers=hdr)
    assert r.json()["status"] == "ignored"
    assert env.credits == charged


def test_job_result_from_claiming_node_still_works(report_env):
    env = report_env
    r = env.client.post(
        "/api/nodes/node-a/job-result",
        json={"job_id": env.job_a.id, "status": "failed", "error_message": "x"},
        headers={"Authorization": f"Bearer {TOKEN_A}"},
    )
    assert r.status_code == 200 and env.job_a.status == JobStatus.FAILED


@pytest.mark.parametrize("claimed_by", [None, "local", "node-b"])
def test_job_progress_and_warning_need_the_claim(report_env, claimed_by):
    env = report_env
    victim = _queued_job(env, claimed_by=claimed_by, status=JobStatus.RUNNING)
    hdr = {"Authorization": f"Bearer {TOKEN_A}"}
    r = env.client.post(f"/api/nodes/node-a/job-progress?job_id={victim.id}&current=5&total=10", headers=hdr)
    assert r.status_code in (200, 403)
    r = env.client.post("/api/nodes/node-a/job-warning", json={"job_id": victim.id, "message": "hi"}, headers=hdr)
    assert r.status_code in (200, 403)
    assert victim.current_frame == 0 and env.calls == [] and env.sent == []


def test_job_progress_unknown_job_is_not_broadcast(report_env):
    env = report_env
    r = env.client.post(
        "/api/nodes/node-a/job-progress?job_id=deadbeef&current=5&total=10",
        headers={"Authorization": f"Bearer {TOKEN_A}"},
    )
    assert r.status_code == 200 and env.sent == []
