"""Tests for downloading phase reporting and node list phase exposure."""

from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.job_queue import GPUJob, JobStatus, JobType
from web.api.auth import UserContext
from web.api.nodes import GPUSlot, NodeInfo
from web.api.routes import nodes as nodes_routes
from web.api.routes import nodes_mgmt as mgmt_routes
from web.node.agent import NodeAgent
from web.node.file_transfer import TransferStats


class _CopyingQueue:
    def __init__(self, jobs: list[GPUJob]):
        self._store: dict[str, str] = {j.id: json.dumps(j.to_dict()) for j in jobs}
        self.running_accesses = 0

    def is_cancel_requested(self, job):
        return job.is_cancelled

    def find_job_by_id(self, job_id: str) -> GPUJob | None:
        raw = self._store.get(job_id)
        return GPUJob.from_dict(json.loads(raw)) if raw else None

    def update_job(self, job: GPUJob) -> None:
        if job.id in self._store:
            self._store[job.id] = json.dumps(job.to_dict())

    @property
    def running_jobs(self) -> list[GPUJob]:
        self.running_accesses += 1
        return [
            GPUJob.from_dict(json.loads(raw))
            for raw in self._store.values()
            if json.loads(raw)["status"] == JobStatus.RUNNING.value
        ]


def test_report_job_progress_accepts_downloading_and_indeterminate_bytes(monkeypatch):
    job = GPUJob(JobType.INFERENCE, "shot01", claimed_by="node-a", org_id="org-1")
    job.status = JobStatus.RUNNING
    queue = _CopyingQueue([job])
    ws_calls: list[dict] = []

    app = FastAPI()
    app.include_router(nodes_routes.router)
    app.dependency_overrides[nodes_routes._check_node_auth] = lambda: None
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda request, node_id: None)
    monkeypatch.setattr(
        nodes_routes.manager,
        "send_job_progress",
        lambda job_id, clip_name, current, total, org_id=None, phase=None, phase_current=None, phase_total=None: (
            ws_calls.append(
                {
                    "job_id": job_id,
                    "phase": phase,
                    "phase_current": phase_current,
                    "phase_total": phase_total,
                    "org_id": org_id,
                }
            )
        ),
    )
    client = TestClient(app)

    r_start = client.post(
        "/api/nodes/node-a/job-progress",
        params={
            "job_id": job.id,
            "current": 0,
            "total": 0,
            "phase": "downloading",
            "phase_current": 0,
            "phase_total": 0,
        },
    )
    assert r_start.status_code == 200

    r_bytes = client.post(
        "/api/nodes/node-a/job-progress",
        params={
            "job_id": job.id,
            "current": 0,
            "total": 0,
            "phase": "downloading",
            "phase_current": 4096,
            "phase_total": 0,
        },
    )
    assert r_bytes.status_code == 200

    saved = queue.find_job_by_id(job.id)
    assert saved is not None
    assert saved.phase == "downloading"
    assert saved.phase_current == 4096
    assert saved.phase_total == 0
    assert ws_calls[-1] == {
        "job_id": job.id,
        "phase": "downloading",
        "phase_current": 4096,
        "phase_total": 0,
        "org_id": "org-1",
    }

    # Bounded total still enforces phase_current <= phase_total
    r_bad = client.post(
        "/api/nodes/node-a/job-progress",
        params={
            "job_id": job.id,
            "current": 0,
            "total": 0,
            "phase": "downloading",
            "phase_current": 200,
            "phase_total": 100,
        },
    )
    assert r_bad.status_code == 422


def test_agent_reports_downloading_processing_then_uploading(tmp_path):
    sent: list[dict] = []
    pass_sizes = {"input": 1024, "alpha": 512}

    class FakeTransfer:
        def set_job_id(self, _job_id):
            pass

        def download_pass(
            self, clip_name, pass_name, clip_dir, frame_range=None, is_cancelled=None, max_bytes=None, on_progress=None
        ):
            return 1, TransferStats(bytes_transferred=pass_sizes[pass_name], elapsed_seconds=0.1)

        def upload_directory(self, clip_name, pass_name, dir_path, is_cancelled=None, on_progress=None):
            if on_progress:
                on_progress(256)
            return 1, TransferStats(bytes_transferred=256, elapsed_seconds=0.1)

    node = NodeAgent.__new__(NodeAgent)
    node.node_id = "node-a"
    node.tray = None
    node._gpu_indices = [0]
    node.file_transfer = FakeTransfer()
    node._report_progress = lambda job_id, cur, tot, phase=None, phase_current=None, phase_total=None: (
        sent.append(
            {
                "job_id": job_id,
                "phase": phase,
                "phase_current": phase_current,
                "phase_total": phase_total,
            }
        )
        or True
    )
    node._is_cancelled = lambda _job_id: False
    node._report_result = lambda *_args, **_kwargs: None
    node._cleanup_temp = lambda _path: None

    def fake_run_single_gpu(job_data, clips_dir):
        out_dir = tmp_path / "shot01" / "Output" / "Processed"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "00001.exr").write_bytes(b"x" * 256)
        # Note: _process_job uses clips_dir from _download_job_files
        real_out = f"{clips_dir}/shot01/Output/Processed"
        import os

        os.makedirs(real_out, exist_ok=True)
        with open(f"{real_out}/00001.exr", "wb") as f:
            f.write(b"x" * 256)
        node._report_progress(job_data["id"], 1, 10, phase="first_pass", phase_current=1, phase_total=2)
        node._report_progress(job_data["id"], 5, 10, phase="keying", phase_current=5, phase_total=10)

    node._run_single_gpu = fake_run_single_gpu

    node._process_job(
        {
            "id": "job-phase-1",
            "job_type": "inference",
            "clip_name": "shot01",
            "params": {"output_config": {"processed_enabled": True}},
        }
    )

    phases = [s["phase"] for s in sent]
    assert phases[0] == "downloading"
    assert sent[0]["phase_current"] == 0
    assert sent[0]["phase_total"] == 0
    assert "downloading" in phases[1:2]
    assert sent[1]["phase_current"] == 1536
    assert sent[1]["phase_total"] == 0
    assert phases == ["downloading", "downloading", "first_pass", "keying", "uploading", "uploading"]


def test_list_managed_nodes_exposes_phase_without_leaking_other_org_jobs(monkeypatch):
    j_dl = GPUJob(JobType.INFERENCE, "secret-clip-a", claimed_by="n-dl", org_id="org-other")
    j_dl.status = JobStatus.RUNNING
    j_dl.phase = "downloading"

    j_fp = GPUJob(JobType.INFERENCE, "own-clip-b", claimed_by="n-proc", org_id="org-viewer")
    j_fp.status = JobStatus.RUNNING
    j_fp.phase = "first_pass"

    j_ul = GPUJob(JobType.INFERENCE, "secret-clip-c", claimed_by="n-ul", org_id="org-other")
    j_ul.status = JobStatus.RUNNING
    j_ul.phase = "uploading"

    j_empty = GPUJob(JobType.INFERENCE, "secret-clip-d", claimed_by="n-empty", org_id="org-other")
    j_empty.status = JobStatus.RUNNING
    j_empty.phase = ""

    nodes = [
        NodeInfo(
            node_id="n-dl",
            name="dl-node",
            host="10.0.0.1",
            gpus=[GPUSlot(index=0, name="RTX 4090", status="busy", current_job_id=j_dl.id)],
            status="busy",
            current_job_id=j_dl.id,
            org_id="org-other",
            visibility="shared",
        ),
        NodeInfo(
            node_id="n-proc",
            name="proc-node",
            host="10.0.0.2",
            gpus=[
                GPUSlot(index=0, name="RTX 4090", status="busy", current_job_id=j_fp.id),
                GPUSlot(index=1, name="RTX 4090", status="idle", current_job_id=None),
            ],
            status="busy",
            current_job_id=j_fp.id,
            org_id="org-viewer",
            visibility="private",
        ),
        NodeInfo(
            node_id="n-ul",
            name="ul-node",
            host="10.0.0.3",
            gpus=[GPUSlot(index=0, name="A6000", status="busy", current_job_id=j_ul.id)],
            status="busy",
            current_job_id=j_ul.id,
            org_id="org-other",
            visibility="shared",
        ),
        NodeInfo(
            node_id="n-empty",
            name="empty-phase-node",
            host="10.0.0.4",
            gpus=[GPUSlot(index=0, name="A6000", status="busy", current_job_id=j_empty.id)],
            status="busy",
            current_job_id=j_empty.id,
            org_id="org-other",
            visibility="shared",
        ),
        NodeInfo(
            node_id="n-idle",
            name="idle-node",
            host="10.0.0.5",
            gpus=[GPUSlot(index=0, name="L40", status="idle", current_job_id=None)],
            status="online",
            current_job_id=None,
            org_id="org-viewer",
            visibility="private",
        ),
    ]

    queue = _CopyingQueue([j_dl, j_fp, j_ul, j_empty])

    class FakeNodeState:
        def list_nodes(self):
            return nodes

    class FakeOrgStore:
        def get_org(self, org_id):
            return SimpleNamespace(name=f"Org {org_id}")

        def is_member(self, org_id, _user_id):
            return org_id == "org-viewer"

        def is_org_admin(self, _org_id, _user_id):
            return False

        def list_user_orgs(self, _user_id):
            return [SimpleNamespace(org_id="org-viewer")]

    viewer = UserContext(user_id="u-1", email="v@example.com", tier="member")
    app = FastAPI()
    app.include_router(mgmt_routes.router)
    app.dependency_overrides[mgmt_routes.require_member] = lambda: viewer

    monkeypatch.setattr(mgmt_routes, "AUTH_ENABLED", True)
    monkeypatch.setattr(mgmt_routes, "get_current_user", lambda _req: viewer)
    monkeypatch.setattr(mgmt_routes, "get_node_state", lambda: FakeNodeState())
    monkeypatch.setattr(mgmt_routes, "get_org_store", lambda: FakeOrgStore())
    monkeypatch.setattr("web.api.deps.get_queue", lambda: queue)
    monkeypatch.setattr("web.api.node_reputation.get_all_reputations", lambda: [])

    client = TestClient(app)
    resp = client.get("/api/farm")
    assert resp.status_code == 200
    payload = {item["node_id"]: item for item in resp.json()}

    # Single queue snapshot regardless of node count
    assert queue.running_accesses == 1

    # Phases mapped correctly
    assert payload["n-dl"]["phase"] == "downloading"
    assert payload["n-dl"]["gpus"][0]["phase"] == "downloading"
    assert payload["n-proc"]["phase"] == "processing"
    assert payload["n-proc"]["gpus"][0]["phase"] == "processing"
    assert payload["n-proc"]["gpus"][1]["phase"] is None
    assert payload["n-ul"]["phase"] == "uploading"
    assert payload["n-ul"]["gpus"][0]["phase"] == "uploading"
    assert payload["n-empty"]["phase"] == "processing"
    assert payload["n-empty"]["gpus"][0]["phase"] == "processing"
    assert payload["n-idle"]["phase"] is None
    assert payload["n-idle"]["gpus"][0]["phase"] is None

    # No clip names, job ids, or job org ids leak for jobs from another org
    for foreign_id in ("n-dl", "n-ul", "n-empty"):
        entry = payload[foreign_id]
        assert entry["current_job_id"] is None
        assert entry["gpus"][0]["current_job_id"] is None
        serialized = json.dumps(entry)
        assert "secret-clip" not in serialized
        assert "job_org_id" not in entry

    # Viewer's own org job id remains visible
    assert payload["n-proc"]["current_job_id"] == j_fp.id
    assert payload["n-proc"]["gpus"][0]["current_job_id"] == j_fp.id


def test_agent_download_job_files_streams_progress_and_clamps(monkeypatch, tmp_path):
    sent: list[dict] = []

    class FakeTransfer:
        def download_pass(
            self, clip_name, pass_name, clip_dir, frame_range=None, is_cancelled=None, max_bytes=None, on_progress=None
        ):
            assert on_progress is not None
            if pass_name == "input":
                on_progress(400, 1000)
                # Exceeding the header total must clamp so the server never returns 422
                on_progress(1200, 1000)
                return 1, TransferStats(bytes_transferred=1200, elapsed_seconds=0.1)
            on_progress(250, 500)
            on_progress(500, 500)
            return 1, TransferStats(bytes_transferred=500, elapsed_seconds=0.1)

    node = NodeAgent.__new__(NodeAgent)
    node.node_id = "node-a"
    node.tray = None
    node.file_transfer = FakeTransfer()
    node._is_cancelled = lambda _job_id: False
    node._report_progress = lambda job_id, cur, tot, phase=None, phase_current=None, phase_total=None: (
        sent.append((phase, phase_current, phase_total)) or True
    )
    monkeypatch.setattr("web.node.config.TEMP_DIR", str(tmp_path))

    base, stats = node._download_job_files(
        {"id": "job-clamp", "job_type": "inference", "clip_name": "shot", "params": {}}
    )
    import shutil

    shutil.rmtree(base, ignore_errors=True)

    assert stats.bytes_transferred == 1700
    assert sent == [
        ("downloading", 0, 0),
        ("downloading", 400, 1000),
        ("downloading", 1000, 1000),
        ("downloading", 1450, 1700),
        ("downloading", 1700, 1700),
    ]


def test_agent_download_failed_progress_report_is_not_a_cancel(monkeypatch, tmp_path):
    cancel_checks = 0

    class FakeTransfer:
        def download_pass(
            self, clip_name, pass_name, clip_dir, frame_range=None, is_cancelled=None, max_bytes=None, on_progress=None
        ):
            assert is_cancelled is not None
            assert on_progress is not None
            on_progress(500, 1000)
            assert is_cancelled() is False
            return 1, TransferStats(bytes_transferred=1000, elapsed_seconds=0.1)

    def failing_api(*_args, **_kwargs):
        raise RuntimeError("transient network error")

    node = NodeAgent.__new__(NodeAgent)
    node.node_id = "node-a"
    node.tray = None
    node.file_transfer = FakeTransfer()
    node._api = failing_api

    def count_cancel(_job_id):
        nonlocal cancel_checks
        cancel_checks += 1
        return False

    node._is_cancelled = count_cancel
    monkeypatch.setattr("web.node.config.TEMP_DIR", str(tmp_path))

    base, stats = node._download_job_files(
        {"id": "job-err", "job_type": "inference", "clip_name": "shot", "params": {}}
    )
    import shutil

    shutil.rmtree(base, ignore_errors=True)

    assert stats.bytes_transferred == 2000
    assert cancel_checks == 0


def test_current_job_id_masking_uses_the_exact_job_it_names(monkeypatch):
    """Two jobs on one shared node: the top-level id is masked only by its own job's org."""
    own = GPUJob(JobType.INFERENCE, "own-clip", claimed_by="n-mixed", org_id="org-viewer")
    own.status = JobStatus.RUNNING
    own.phase = "uploading"
    foreign = GPUJob(JobType.INFERENCE, "secret-clip", claimed_by="n-mixed", org_id="org-other")
    foreign.status = JobStatus.RUNNING
    foreign.phase = "downloading"

    def node(node_id, top_job):
        return NodeInfo(
            node_id=node_id,
            name=node_id,
            host="10.0.0.9",
            gpus=[
                GPUSlot(index=0, name="RTX 4090", status="busy", current_job_id=foreign.id),
                GPUSlot(index=1, name="RTX 4090", status="busy", current_job_id=own.id),
            ],
            status="busy",
            current_job_id=top_job.id,
            org_id="org-other",
            visibility="shared",
        )

    # Queue order puts the foreign job first, so a by-node fallback would pick it.
    queue = _CopyingQueue([foreign, own])
    nodes = [node("n-mixed", own)]

    class FakeNodeState:
        def list_nodes(self):
            return nodes

    class FakeOrgStore:
        def get_org(self, org_id):
            return SimpleNamespace(name=f"Org {org_id}")

        def is_member(self, org_id, _user_id):
            return org_id == "org-viewer"

        def is_org_admin(self, _org_id, _user_id):
            return False

        def list_user_orgs(self, _user_id):
            return [SimpleNamespace(org_id="org-viewer")]

    viewer = UserContext(user_id="u-1", email="v@example.com", tier="member")
    app = FastAPI()
    app.include_router(mgmt_routes.router)
    app.dependency_overrides[mgmt_routes.require_member] = lambda: viewer
    monkeypatch.setattr(mgmt_routes, "AUTH_ENABLED", True)
    monkeypatch.setattr(mgmt_routes, "get_current_user", lambda _req: viewer)
    monkeypatch.setattr(mgmt_routes, "get_node_state", lambda: FakeNodeState())
    monkeypatch.setattr(mgmt_routes, "get_org_store", lambda: FakeOrgStore())
    monkeypatch.setattr("web.api.deps.get_queue", lambda: queue)
    monkeypatch.setattr("web.api.node_reputation.get_all_reputations", lambda: [])
    client = TestClient(app)

    entry = client.get("/api/farm").json()[0]
    assert entry["current_job_id"] == own.id  # visible job stays visible
    assert entry["phase"] == "uploading"  # phase follows the node's own current job
    assert entry["gpus"][0]["current_job_id"] is None
    assert entry["gpus"][1]["current_job_id"] == own.id

    nodes[:] = [node("n-mixed", foreign)]
    entry = client.get("/api/farm").json()[0]
    assert entry["current_job_id"] is None  # foreign top-level id is masked
    assert entry["phase"] == "downloading"
    assert "secret-clip" not in json.dumps(entry)

    # A stale id that names no running job must not inherit visibility from
    # another job the node happens to be running.
    stale = node("n-mixed", own)
    stale.current_job_id = "job-from-another-org-not-running"
    queue2 = _CopyingQueue([own])
    monkeypatch.setattr("web.api.deps.get_queue", lambda: queue2)
    nodes[:] = [stale]
    entry = client.get("/api/farm").json()[0]
    assert entry["current_job_id"] is None
