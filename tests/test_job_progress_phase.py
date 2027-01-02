"""Tests for v2 first-pass/keying phase progress plumbing and frame count accuracy."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.job_queue import GPUJob, JobStatus, JobType
from backend.v2_engine import V2InferenceEngine
from web.api.routes import nodes as nodes_routes
from web.node.agent import NodeAgent


class _CopyingQueue:
    """Mimics Redis-backed queue: find_job_by_id returns a deserialized copy."""

    def __init__(self, job: GPUJob | None = None):
        self._store: dict[str, str] = {}
        self.updates = 0
        if job is not None:
            self._store[job.id] = json.dumps(job.to_dict())

    def is_cancel_requested(self, job):
        return job.is_cancelled

    def find_job_by_id(self, job_id: str) -> GPUJob | None:
        raw = self._store.get(job_id)
        return GPUJob.from_dict(json.loads(raw)) if raw else None

    def update_job(self, job: GPUJob) -> None:
        if job.id in self._store:
            self._store[job.id] = json.dumps(job.to_dict())
            self.updates += 1


def _make_nodes_client(monkeypatch, queue: _CopyingQueue, ws_calls: list[dict]):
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
                    "clip_name": clip_name,
                    "current": current,
                    "total": total,
                    "org_id": org_id,
                    "phase": phase,
                    "phase_current": phase_current,
                    "phase_total": phase_total,
                }
            )
        ),
    )
    return TestClient(app)


def test_gpu_job_phase_round_trip_and_legacy_defaults():
    job = GPUJob(JobType.INFERENCE, "shot01")
    job.phase = "first_pass"
    job.phase_current = 19
    job.phase_total = 34
    job.current_frame = 0
    job.total_frames = 140

    restored = GPUJob.from_dict(json.loads(json.dumps(job.to_dict())))
    assert restored.phase == "first_pass"
    assert restored.phase_current == 19
    assert restored.phase_total == 34
    assert restored.total_frames == 140

    legacy = job.to_dict()
    legacy.pop("phase")
    legacy.pop("phase_current")
    legacy.pop("phase_total")
    restored_legacy = GPUJob.from_dict(legacy)
    assert restored_legacy.phase == ""
    assert restored_legacy.phase_current == 0
    assert restored_legacy.phase_total == 0


def test_report_job_progress_accepts_persists_and_broadcasts_phase(monkeypatch):
    job = GPUJob(JobType.INFERENCE, "shot01", claimed_by="node-a", org_id="org-1")
    job.status = JobStatus.RUNNING
    queue = _CopyingQueue(job)
    ws_calls: list[dict] = []
    client = _make_nodes_client(monkeypatch, queue, ws_calls)

    # First pass with total_frames known
    r = client.post(
        "/api/nodes/node-a/job-progress",
        params={
            "job_id": job.id,
            "current": 0,
            "total": 140,
            "phase": "first_pass",
            "phase_current": 19,
            "phase_total": 34,
        },
    )
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}

    saved = queue.find_job_by_id(job.id)
    assert saved is not None
    assert saved.current_frame == 0
    assert saved.total_frames == 140
    assert saved.phase == "first_pass"
    assert saved.phase_current == 19
    assert saved.phase_total == 34
    assert ws_calls[-1]["phase"] == "first_pass"
    assert ws_calls[-1]["phase_current"] == 19
    assert ws_calls[-1]["phase_total"] == 34
    assert ws_calls[-1]["total"] == 140

    # Phase-only update sending 0/0 must not clobber total_frames
    r2 = client.post(
        "/api/nodes/node-a/job-progress",
        params={
            "job_id": job.id,
            "current": 0,
            "total": 0,
            "phase": "first_pass",
            "phase_current": 20,
            "phase_total": 34,
        },
    )
    assert r2.status_code == 200
    saved2 = queue.find_job_by_id(job.id)
    assert saved2 is not None
    assert saved2.total_frames == 140
    assert saved2.phase_current == 20
    assert ws_calls[-1]["total"] == 140

    # Keying update
    r3 = client.post(
        "/api/nodes/node-a/job-progress",
        params={
            "job_id": job.id,
            "current": 140,
            "total": 140,
            "phase": "keying",
            "phase_current": 140,
            "phase_total": 140,
        },
    )
    assert r3.status_code == 200
    saved3 = queue.find_job_by_id(job.id)
    assert saved3 is not None
    assert saved3.current_frame == 140
    assert saved3.total_frames == 140
    assert saved3.phase == "keying"
    assert saved3.phase_current == 140
    assert saved3.phase_total == 140


def test_report_job_progress_legacy_and_cancel_check(monkeypatch):
    job = GPUJob(JobType.INFERENCE, "shot01", claimed_by="node-a")
    job.status = JobStatus.RUNNING
    queue = _CopyingQueue(job)
    ws_calls: list[dict] = []
    client = _make_nodes_client(monkeypatch, queue, ws_calls)

    # Legacy caller omits phase params
    r = client.post("/api/nodes/node-a/job-progress", params={"job_id": job.id, "current": 42, "total": 100})
    assert r.status_code == 200
    saved = queue.find_job_by_id(job.id)
    assert saved is not None
    assert saved.current_frame == 42
    assert saved.total_frames == 100
    assert saved.phase == "keying"
    assert saved.phase_current == 0
    assert saved.phase_total == 0
    assert ws_calls[-1]["phase"] is None
    assert ws_calls[-1]["phase_current"] is None
    assert ws_calls[-1]["phase_total"] is None

    # Cancel check sends 0/0 without phase params and does not overwrite or broadcast
    prev_updates = queue.updates
    prev_ws = len(ws_calls)
    r_cancel = client.post("/api/nodes/node-a/job-progress", params={"job_id": job.id, "current": 0, "total": 0})
    assert r_cancel.status_code == 200
    assert r_cancel.json() == {"status": "ok"}
    assert queue.updates == prev_updates
    assert len(ws_calls) == prev_ws
    saved_after = queue.find_job_by_id(job.id)
    assert saved_after is not None
    assert saved_after.current_frame == 42
    assert saved_after.total_frames == 100

    # When job is cancelled, 0/0 returns status=cancelled
    saved_after.status = JobStatus.CANCELLED
    queue.update_job(saved_after)
    r_cancelled = client.post("/api/nodes/node-a/job-progress", params={"job_id": job.id, "current": 0, "total": 0})
    assert r_cancelled.status_code == 200
    assert r_cancelled.json() == {"status": "cancelled"}


@pytest.mark.parametrize(
    "params",
    [
        {"phase": "bogus", "phase_current": 1, "phase_total": 2},
        {"phase": "first_pass", "phase_current": -1, "phase_total": 10},
        {"phase": "first_pass", "phase_current": 1, "phase_total": -5},
        {"phase": "first_pass", "phase_current": 5, "phase_total": 4},
        {"phase": "uploading", "phase_current": -1, "phase_total": 100},
        {"phase": "uploading", "phase_current": 1, "phase_total": -5},
        {"phase": "uploading", "phase_current": 101, "phase_total": 100},
    ],
)
def test_report_job_progress_rejects_invalid_phase_params(monkeypatch, params):
    job = GPUJob(JobType.INFERENCE, "shot01", claimed_by="node-a")
    queue = _CopyingQueue(job)
    client = _make_nodes_client(monkeypatch, queue, [])

    query = {"job_id": job.id, "current": 0, "total": 10, **params}
    r = client.post("/api/nodes/node-a/job-progress", params=query)
    assert r.status_code == 422


def test_report_job_progress_rejects_other_node(monkeypatch):
    job = GPUJob(JobType.INFERENCE, "shot01", claimed_by="node-a")
    queue = _CopyingQueue(job)
    client = _make_nodes_client(monkeypatch, queue, [])

    r = client.post(
        "/api/nodes/node-b/job-progress",
        params={"job_id": job.id, "current": 1, "total": 10, "phase": "keying", "phase_current": 1, "phase_total": 10},
    )
    assert r.status_code == 403


def test_v2_engine_plumbs_on_window_and_fixes_keying_off_by_one(monkeypatch, tmp_path):
    from backend import v2_engine

    monkeypatch.setattr(v2_engine, "make_scratch_dir", lambda *_args, **_kwargs: tmp_path / "scratch")

    def fake_run_clip_inference(
        model,
        input_path,
        scratch_dir,
        *,
        on_progress=None,
        on_window=None,
        **_kwargs,
    ):
        assert on_window is not None
        assert on_progress is not None
        on_window(1, 3)
        on_window(2, 3)
        on_progress(0)  # 0-based first frame written -> 1 done
        # Late window callback after keying started must not regress phase
        on_window(3, 3)
        on_progress(139)  # 0-based last frame of 140-frame clip -> 140 done
        return list(range(140))

    monkeypatch.setattr(v2_engine, "run_clip_inference", fake_run_clip_inference)

    engine = V2InferenceEngine()
    clip = SimpleNamespace(
        name="shot01",
        root_path=str(tmp_path),
        input_asset=SimpleNamespace(path=str(tmp_path), frame_count=140),
    )
    params = SimpleNamespace(frame_start=None, frame_end=None, alpha_hint=None)
    phases: list[tuple[str, str, int, int]] = []
    frames: list[tuple[str, int, int]] = []

    engine.run_clip(
        object(),
        clip,
        params,
        object(),
        gpu_lock=threading.Lock(),
        on_progress=lambda name, cur, tot: frames.append((name, cur, tot)),
        on_phase_progress=lambda name, phase, cur, tot: phases.append((name, phase, cur, tot)),
    )

    assert frames == [
        ("shot01", 0, 140),
        ("shot01", 1, 140),
        ("shot01", 140, 140),
    ]
    assert phases == [
        ("shot01", "first_pass", 0, 0),
        ("shot01", "first_pass", 1, 3),
        ("shot01", "first_pass", 2, 3),
        ("shot01", "keying", 1, 140),
        ("shot01", "keying", 140, 140),
    ]


def test_node_agent_report_progress_optional_phase_params():
    sent: list[dict] = []

    class Resp:
        status_code = 200

        def json(self):
            return {"status": "ok"}

    node = NodeAgent.__new__(NodeAgent)
    node.node_id = "node-a"
    node.tray = None
    node._api = lambda _method, path, params=None: (sent.append({"path": path, "params": params}), Resp())[1]

    assert node._report_progress("job-1", 5, 10) is True
    assert sent[-1]["params"] == {"job_id": "job-1", "current": 5, "total": 10}

    assert node._report_progress("job-1", 0, 140, phase="first_pass", phase_current=3, phase_total=12) is True
    assert sent[-1]["params"] == {
        "job_id": "job-1",
        "current": 0,
        "total": 140,
        "phase": "first_pass",
        "phase_current": 3,
        "phase_total": 12,
    }


def test_v2_engine_run_clip_inference_passes_on_window(monkeypatch, tmp_path):
    from backend import v2_engine

    input_dir = tmp_path / "frames"
    input_dir.mkdir()
    (input_dir / "00000.png").write_bytes(b"")
    (input_dir / "00001.png").write_bytes(b"")

    captured = {}

    def fake_v2_run_inference(*_args, on_progress=None, on_window=None, **_kwargs):
        captured["on_progress"] = on_progress
        captured["on_window"] = on_window
        on_window(1, 2)
        on_progress(1)

    monkeypatch.setattr(v2_engine, "build_inference_config", lambda *_a: SimpleNamespace())
    monkeypatch.setattr(v2_engine, "_configure_vram", lambda *_a: None)
    monkeypatch.setattr(v2_engine, "_alpha_hint_runtime", lambda *_a: (None, None, 0.95, 0.95, True))
    monkeypatch.setattr(v2_engine, "_v2_run_inference", fake_v2_run_inference)

    windows = []
    progress = []
    params = SimpleNamespace(
        input_is_linear=False,
        linear_brightness=1.0,
        linear_contrast=1.0,
        time_awareness="auto",
        alpha_hint_path=None,
    )
    v2_engine.run_clip_inference(
        object(),
        input_dir,
        tmp_path / "out",
        params=params,
        output_config=object(),
        clip_name="shot01",
        on_progress=progress.append,
        on_window=lambda d, t: windows.append((d, t)),
    )

    assert windows == [(1, 2)]
    assert progress == [1]


def test_report_job_progress_uploading_persists_and_preserves_frames(monkeypatch):
    job = GPUJob(JobType.INFERENCE, "shot01", claimed_by="node-a", org_id="org-1")
    job.status = JobStatus.RUNNING
    job.current_frame = 140
    job.total_frames = 140
    job.phase = "keying"
    job.phase_current = 140
    job.phase_total = 140
    queue = _CopyingQueue(job)
    ws_calls: list[dict] = []
    client = _make_nodes_client(monkeypatch, queue, ws_calls)

    r = client.post(
        "/api/nodes/node-a/job-progress",
        params={
            "job_id": job.id,
            "current": 0,
            "total": 0,
            "phase": "uploading",
            "phase_current": 500,
            "phase_total": 1000,
        },
    )
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}

    saved = queue.find_job_by_id(job.id)
    assert saved is not None
    assert saved.current_frame == 140
    assert saved.total_frames == 140
    assert saved.phase == "uploading"
    assert saved.phase_current == 500
    assert saved.phase_total == 1000
    assert ws_calls[-1]["current"] == 140
    assert ws_calls[-1]["total"] == 140
    assert ws_calls[-1]["phase"] == "uploading"
    assert ws_calls[-1]["phase_current"] == 500
    assert ws_calls[-1]["phase_total"] == 1000


def test_file_transfer_upload_bundle_reports_raw_bytes_and_stops_on_cancel(monkeypatch, tmp_path):
    from web.node import file_transfer as ft_mod

    src = tmp_path / "out"
    src.mkdir()
    (src / "00001.exr").write_bytes(b"a" * 100)
    (src / "00002.exr").write_bytes(b"b" * 250)

    ft = ft_mod.FileTransfer("http://localhost:8000", "node-a", auth_token="t")
    monkeypatch.setattr(
        ft,
        "_build_tar_chunks_with_files",
        lambda _dir, _files: [(b"gz1", [("00001.exr", 100)]), (b"gz2", [("00002.exr", 250)])],
    )

    posts: list[bytes] = []

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"count": 1}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, _url, content=b"", headers=None):
            posts.append(content)
            return FakeResp()

    monkeypatch.setattr(ft_mod.httpx, "Client", FakeClient)

    deltas: list[int] = []
    count, _stats = ft._upload_bundle(
        "shot01",
        "processed",
        str(src),
        ["00001.exr", "00002.exr"],
        on_progress=deltas.append,
    )
    assert count == 2
    assert len(posts) == 2
    assert deltas == [100, 250]

    # Cancel after first chunk stops before second POST and second callback
    posts.clear()
    deltas.clear()
    checks = iter([False, True])
    with pytest.raises(ft_mod.TransferCancelled):
        ft._upload_bundle(
            "shot01",
            "processed",
            str(src),
            ["00001.exr", "00002.exr"],
            is_cancelled=lambda: next(checks),
            on_progress=deltas.append,
        )
    assert len(posts) == 1
    assert deltas == [100]


def test_file_transfer_upload_directory_fallback_reports_raw_bytes(monkeypatch, tmp_path):
    from web.node import file_transfer as ft_mod

    src = tmp_path / "out"
    src.mkdir()
    (src / "00001.png").write_bytes(b"x" * 120)
    (src / "00002.png").write_bytes(b"y" * 180)

    ft = ft_mod.FileTransfer("http://localhost:8000", "node-a", auth_token="t")
    monkeypatch.setattr(ft, "_upload_bundle", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("no bundle")))
    monkeypatch.setattr(ft, "upload_file", lambda *_a, **_kw: None)

    deltas: list[int] = []
    count, stats = ft.upload_directory("shot01", "matte", str(src), on_progress=deltas.append)
    assert count == 2
    assert stats.bytes_transferred == 300
    assert sum(deltas) == 300


def test_node_agent_upload_results_reports_cross_pass_raw_bytes(tmp_path):
    from web.node.file_transfer import TransferStats

    clip_dir = tmp_path / "shot01"
    fg_dir = clip_dir / "Output" / "FG"
    proc_dir = clip_dir / "Output" / "Processed"
    comp_dir = clip_dir / "Output" / "Comp"
    fg_dir.mkdir(parents=True)
    proc_dir.mkdir(parents=True)
    comp_dir.mkdir(parents=True)
    (fg_dir / "00001.exr").write_bytes(b"f" * 100)
    (fg_dir / "00002.exr").write_bytes(b"f" * 200)
    (proc_dir / "00001.exr").write_bytes(b"p" * 400)
    # Comp is disabled and must be excluded from total_raw_bytes and uploads
    (comp_dir / "00001.exr").write_bytes(b"c" * 999)

    uploaded_passes: list[str] = []

    class FakeTransfer:
        def upload_directory(self, _clip, pass_name, dir_path, is_cancelled=None, on_progress=None):
            uploaded_passes.append(pass_name)
            import os

            raw_sum = 0
            for fname in sorted(os.listdir(dir_path)):
                fsize = os.path.getsize(os.path.join(dir_path, fname))
                raw_sum += fsize
                if on_progress:
                    on_progress(fsize)
            return 1, TransferStats(bytes_transferred=raw_sum, elapsed_seconds=0.1)

    sent: list[dict] = []
    node = NodeAgent.__new__(NodeAgent)
    node.node_id = "node-a"
    node.tray = None
    node.file_transfer = FakeTransfer()
    node._report_progress = lambda job_id, cur, tot, phase=None, phase_current=None, phase_total=None: (
        sent.append(
            {
                "job_id": job_id,
                "current": cur,
                "total": tot,
                "phase": phase,
                "phase_current": phase_current,
                "phase_total": phase_total,
            }
        )
        or True
    )
    node._is_cancelled = lambda _job_id: False

    node._upload_results("shot01", str(tmp_path), job_id="job-1", enabled_outputs=["fg", "processed"])

    assert uploaded_passes == ["fg", "processed"]
    assert sent[0] == {
        "job_id": "job-1",
        "current": 0,
        "total": 0,
        "phase": "uploading",
        "phase_current": 0,
        "phase_total": 700,
    }
    assert [(s["current"], s["total"], s["phase"], s["phase_current"], s["phase_total"]) for s in sent] == [
        (0, 0, "uploading", 0, 700),
        (0, 0, "uploading", 100, 700),
        (0, 0, "uploading", 300, 700),
        (0, 0, "uploading", 700, 700),
    ]


def test_file_transfer_fallback_after_failed_later_chunk_does_not_double_count(monkeypatch, tmp_path):
    from web.node import file_transfer as ft_mod

    src = tmp_path / "out"
    src.mkdir()
    (src / "00001.exr").write_bytes(b"a" * 100)
    (src / "00002.exr").write_bytes(b"b" * 250)
    (src / "00003.exr").write_bytes(b"c" * 150)

    ft = ft_mod.FileTransfer("http://localhost:8000", "node-a", auth_token="t")
    monkeypatch.setattr(
        ft,
        "_build_tar_chunks_with_files",
        lambda _dir, _files: [
            (b"gz1", [("00001.exr", 100)]),
            (b"gz2", [("00002.exr", 250), ("00003.exr", 150)]),
        ],
    )

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"count": 1}

    calls = 0

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, _url, content=b"", headers=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                return FakeResp()
            raise RuntimeError("chunk 2 network failure")

    monkeypatch.setattr(ft_mod.httpx, "Client", FakeClient)
    uploaded_files: list[str] = []
    monkeypatch.setattr(ft, "upload_file", lambda _clip, _pass, fpath: uploaded_files.append(fpath))

    deltas: list[int] = []
    count, stats = ft.upload_directory("shot01", "processed", str(src), on_progress=deltas.append)

    assert count == 3
    assert stats.bytes_transferred == 500
    assert len(uploaded_files) == 3
    # Chunk 1 reported 100; fallback must only report the remaining 400 (250 + 150).
    assert deltas == [100, 400]
    assert sum(deltas) == 500


def test_file_transfer_retried_chunk_counts_bytes_once(monkeypatch, tmp_path):
    import httpx

    from web.node import file_transfer as ft_mod

    src = tmp_path / "out"
    src.mkdir()
    (src / "00001.exr").write_bytes(b"a" * 100)
    (src / "00002.exr").write_bytes(b"b" * 250)

    ft = ft_mod.FileTransfer("http://localhost:8000", "node-a", auth_token="t")
    monkeypatch.setattr(
        ft,
        "_build_tar_chunks_with_files",
        lambda _dir, _files: [
            (b"gz1", [("00001.exr", 100)]),
            (b"gz2", [("00002.exr", 250)]),
        ],
    )
    monkeypatch.setattr(ft_mod._time, "sleep", lambda _s: None)

    attempts = 0

    class FakeResp:
        def __init__(self, status_code=200):
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                req = httpx.Request("POST", "http://localhost:8000/bundle")
                resp = httpx.Response(self.status_code, request=req)
                raise httpx.HTTPStatusError("transient error", request=req, response=resp)

        def json(self):
            return {"count": 1}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, _url, content=b"", headers=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return FakeResp(status_code=503)
            return FakeResp(status_code=200)

    monkeypatch.setattr(ft_mod.httpx, "Client", FakeClient)

    deltas: list[int] = []
    acked: set[str] = set()
    count, _stats = ft._upload_bundle(
        "shot01",
        "processed",
        str(src),
        ["00001.exr", "00002.exr"],
        on_progress=deltas.append,
        acked_files=acked,
    )
    assert attempts == 3  # chunk 1 retried once + chunk 2
    assert count == 2
    assert deltas == [100, 250]

    # Re-running the same bundle with shared acked_files reports nothing again.
    ft._upload_bundle(
        "shot01",
        "processed",
        str(src),
        ["00001.exr", "00002.exr"],
        on_progress=deltas.append,
        acked_files=acked,
    )
    assert deltas == [100, 250]


def test_upload_skips_nested_directories_consistently(tmp_path):
    import gzip
    import io
    import tarfile

    from web.node import file_transfer as ft_mod
    from web.node.file_transfer import TransferStats

    clip_dir = tmp_path / "shot01"
    proc_dir = clip_dir / "Output" / "Processed"
    nested_dir = proc_dir / "nested"
    nested_dir.mkdir(parents=True)
    (proc_dir / "00001.exr").write_bytes(b"p" * 120)
    (nested_dir / "ignored.exr").write_bytes(b"z" * 999)

    assert ft_mod.list_upload_files(str(proc_dir)) == ["00001.exr"]

    ft = ft_mod.FileTransfer("http://localhost:8000", "node-a", auth_token="t")
    # Even if a directory name is passed directly, _build_tar_chunks_with_files skips it.
    chunks = ft._build_tar_chunks_with_files(str(proc_dir), ["00001.exr", "nested"])
    assert len(chunks) == 1
    compressed, file_entries = chunks[0]
    assert file_entries == [("00001.exr", 120)]
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(compressed)), mode="r:") as tar:
        assert tar.getnames() == ["00001.exr"]

    sent: list[dict] = []

    class FakeTransfer:
        def upload_directory(self, _clip, _pass_name, dir_path, is_cancelled=None, on_progress=None):
            files = ft_mod.list_upload_files(dir_path)
            raw_sum = 0
            for fname in files:
                fsize = (proc_dir / fname).stat().st_size
                raw_sum += fsize
                if on_progress:
                    on_progress(fsize)
            return len(files), TransferStats(bytes_transferred=raw_sum, elapsed_seconds=0.1)

    node = NodeAgent.__new__(NodeAgent)
    node.node_id = "node-a"
    node.tray = None
    node.file_transfer = FakeTransfer()
    node._report_progress = lambda job_id, cur, tot, phase=None, phase_current=None, phase_total=None: (
        sent.append({"phase": phase, "phase_current": phase_current, "phase_total": phase_total}) or True
    )
    node._is_cancelled = lambda _job_id: False

    node._upload_results("shot01", str(tmp_path), job_id="job-nested", enabled_outputs=["processed"])

    assert sent == [
        {"phase": "uploading", "phase_current": 0, "phase_total": 120},
        {"phase": "uploading", "phase_current": 120, "phase_total": 120},
    ]
