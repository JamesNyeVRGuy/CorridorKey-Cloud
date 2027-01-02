"""Tests for frame output numbering when source names collide or lack digits (CKC-108)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import cv2
import httpx
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import v2_engine
from backend.clip_state import scan_clips_dir
from backend.job_queue import GPUJob, GPUJobQueue, JobStatus, JobType
from web.api.node_file_names import node_file_aliases
from web.api.nodes import NodeInfo
from web.api.routes import nodes as nodes_routes
from web.node import agent as agent_module
from web.node import file_transfer as transfer_module


def _outputs():
    return SimpleNamespace(
        enabled_outputs=["fg"],
        fg_format="exr",
        matte_format="exr",
        comp_format="exr",
        processed_format="exr",
    )


def _params():
    return SimpleNamespace(
        despill_strength=1.0,
        input_is_linear=False,
        time_awareness="auto",
        exr_depth="half",
    )


def _seq_clip(names: list[str], root_path: str = "/tmp/clip"):
    return SimpleNamespace(
        name="shot",
        root_path=root_path,
        input_asset=SimpleNamespace(
            asset_type="sequence",
            path=os.path.join(root_path, "Frames"),
            frame_count=len(names),
            get_frame_files=lambda: list(names),
        ),
    )


def _make_frames(directory: Path, names: list[str], *, valid_images: bool = False) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        path = directory / name
        if valid_images:
            data = np.zeros((4, 4, 3), np.float32 if path.suffix.lower() == ".exr" else np.uint8)
            assert cv2.imwrite(str(path), data)
        else:
            path.write_bytes(name.encode())
    return directory


def _fake_v2_runtime(count: int):
    def _run(_model, _input, output_dir, *_args, **_kwargs):
        out = Path(output_dir) / "shot_fg_exr"
        out.mkdir(parents=True, exist_ok=True)
        for index in range(count):
            (out / f"fg_{index:06d}.exr").write_bytes(f"frame-{index}".encode())

    return _run


# --- Full folder & range/shard numbering ------------------------------------------------------


def test_suffix_names_full_folder_and_publish_produce_all_outputs(tmp_path: Path, monkeypatch):
    names = [f"shot_{i:04d}_v2.png" for i in range(12)]
    source = _make_frames(tmp_path / "frames", names)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    clip_root = tmp_path / "clip"
    clip_root.mkdir()

    assert v2_engine._source_frames(source, None, tmp_path / "staged") == list(range(12))

    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(12))
    frame_numbers = v2_engine.run_clip_inference(
        object(),
        source,
        scratch,
        params=_params(),
        output_config=_outputs(),
        clip_name="shot",
    )
    assert frame_numbers == list(range(12))

    published = v2_engine.publish_outputs(scratch, str(clip_root), _outputs(), "shot", frame_numbers=frame_numbers)
    assert published == {"fg": 12}
    assert sorted(p.name for p in (clip_root / "Output" / "FG").iterdir()) == [f"{i:05d}.exr" for i in range(12)]

    expected = nodes_routes._expected_frame_indices(GPUJob(JobType.INFERENCE, "shot"), _seq_clip(names))
    assert expected == set(range(12))


def test_leading_zero_duplicate_numbers_fall_back_to_positions(tmp_path: Path):
    names = ["shot_01.png", "shot_001.png", "shot_02.png"]
    source = _make_frames(tmp_path / "frames", names)
    assert v2_engine._source_frames(source, None, tmp_path / "staged") == [0, 1, 2]
    assert nodes_routes._expected_frame_indices(GPUJob(JobType.INFERENCE, "shot"), _seq_clip(names)) == {0, 1, 2}
    assert node_file_aliases(["01.png", "001.png"]) == {"000000_0.png": "01.png", "000001_1.png": "001.png"}


def test_mixed_names_decide_from_whole_folder_for_range(tmp_path: Path, monkeypatch):
    names = ["shot_0001.png", "shot_0002.png", "shot_final.png"]
    source = _make_frames(tmp_path / "frames", names)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    # Selected slice alone has unique trailing numbers (1, 2), but the full folder is mixed.
    assert v2_engine._source_frames(source, None, tmp_path / "staged_full") == [0, 1, 2]
    assert v2_engine._source_frames(source, (0, 1), tmp_path / "staged_range") == [0, 1]

    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(3))
    assert v2_engine.run_clip_inference(
        object(), source, scratch, params=_params(), output_config=_outputs(), clip_name="shot"
    ) == [0, 1, 2]

    clip = _seq_clip(names)
    assert nodes_routes._expected_frame_indices(GPUJob(JobType.INFERENCE, "shot"), clip) == {0, 1, 2}
    assert nodes_routes._expected_frame_indices(
        GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [0, 1]}), clip
    ) == {0, 1}


def test_no_digits_names_return_exact_positions(tmp_path: Path, monkeypatch):
    names = ["alpha.png", "beta.png", "gamma.png"]
    source = _make_frames(tmp_path / "frames", names)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    assert v2_engine._source_frames(source, None, tmp_path / "staged") == [0, 1, 2]
    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(3))
    assert v2_engine.run_clip_inference(
        object(), source, scratch, params=_params(), output_config=_outputs(), clip_name="shot"
    ) == [0, 1, 2]
    assert nodes_routes._expected_frame_indices(GPUJob(JobType.INFERENCE, "shot"), _seq_clip(names)) == {0, 1, 2}


def test_range_and_shards_match_full_run_when_collisions_are_outside_slice(tmp_path: Path, monkeypatch):
    names = ["shot_0000_v2.png", "shot_0001_v2.png", "shot_0002_v3.png", "shot_0003_v3.png"]
    source = _make_frames(tmp_path / "frames", names)

    # Slice (1, 2) alone has distinct trailing numbers (2, 3), but the full folder collides.
    assert v2_engine._source_frames(source, (1, 2), tmp_path / "range_1_2") == [1, 2]

    shard_numbers: list[int] = []
    for idx, fr in enumerate(((0, 1), (2, 3))):
        scratch = tmp_path / f"shard_{idx}"
        scratch.mkdir()
        monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(2))
        nums = v2_engine.run_clip_inference(
            object(), source, scratch, params=_params(), output_config=_outputs(), clip_name="shot", frame_range=fr
        )
        shard_numbers.extend(nums)
    assert shard_numbers == [0, 1, 2, 3]

    clip = _seq_clip(names)
    assert nodes_routes._expected_frame_indices(
        GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [1, 2]}), clip
    ) == {1, 2}


def test_normal_names_keep_existing_trailing_numbers(tmp_path: Path, monkeypatch):
    names = ["frame_0001.exr", "frame_0002.exr", "frame_0003.exr", "frame_0004.exr", "frame_0005.exr"]
    source = _make_frames(tmp_path / "frames", names)
    scratch_full = tmp_path / "scratch_full"
    scratch_full.mkdir()
    scratch_range = tmp_path / "scratch_range"
    scratch_range.mkdir()

    assert v2_engine._source_frames(source, None, tmp_path / "staged_full") == [1, 2, 3, 4, 5]
    assert v2_engine._source_frames(source, (1, 3), tmp_path / "staged_range") == [2, 3, 4]

    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(5))
    assert v2_engine.run_clip_inference(
        object(), source, scratch_full, params=_params(), output_config=_outputs(), clip_name="shot"
    ) == [1, 2, 3, 4, 5]
    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(3))
    assert v2_engine.run_clip_inference(
        object(),
        source,
        scratch_range,
        params=_params(),
        output_config=_outputs(),
        clip_name="shot",
        frame_range=(1, 3),
    ) == [2, 3, 4]

    clip = _seq_clip(names)
    assert nodes_routes._expected_frame_indices(GPUJob(JobType.INFERENCE, "shot"), clip) == {1, 2, 3, 4, 5}
    assert nodes_routes._expected_frame_indices(
        GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [1, 3]}), clip
    ) == {2, 3, 4}


# --- Aliases & downloaded subsets -------------------------------------------------------------


def test_aliases_use_positions_when_folder_has_duplicate_or_missing_trailing_digits():
    suffix_names = [f"shot_{i:04d}_v2.png" for i in range(4)]
    assert node_file_aliases(suffix_names) == {f"{i:06d}_{i}.png": name for i, name in enumerate(suffix_names)}

    mixed_names = ["Acme_1001.PNG", "Acme_1002.PNG", "Acme_final.png", "notes.AcmeCo"]
    assert node_file_aliases(mixed_names) == {
        "000000_0.PNG": "Acme_1001.PNG",
        "000001_1.PNG": "Acme_1002.PNG",
        "000002_2.png": "Acme_final.png",
        "000003x.bin": "notes.AcmeCo",
    }

    # Normal names with trailing numbers are unchanged, even with a non-image sidecar file.
    normal_names = ["Acme_1001.PNG", "Acme_1002.PNG", "notes.AcmeCo"]
    assert node_file_aliases(normal_names) == {
        "000000_1001.PNG": "Acme_1001.PNG",
        "000001_1002.PNG": "Acme_1002.PNG",
        "000002x.bin": "notes.AcmeCo",
    }


def test_downloaded_subset_respects_position_numbering_from_job(tmp_path: Path, monkeypatch):
    # Subset alone looks like unique trailing numbers (2, 3), simulating a non-opaque download.
    subset_names = ["shot_0001_v2.png", "shot_0002_v3.png"]
    clip_root = tmp_path / "clip"
    frames_dir = _make_frames(clip_root / "Frames", subset_names)
    clip = SimpleNamespace(
        name="shot",
        root_path=str(clip_root),
        input_asset=SimpleNamespace(asset_type="sequence", path=str(frames_dir), frame_count=2),
    )
    job = GPUJob(
        JobType.INFERENCE,
        "shot",
        params={"frame_range": [1, 2], "_frame_range_subset": True, "_frame_numbering": "position"},
    )
    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(2))
    engine = v2_engine.V2InferenceEngine()
    run = engine.run_clip(object(), clip, _params(), _outputs(), gpu_lock=threading.Lock(), job=job, frame_range=(1, 2))
    assert [r.frame_index for r in run.results] == [1, 2]
    published = engine.publish_outputs(run, clip, _outputs())
    assert published == {"fg": 2}
    assert sorted(p.name for p in (clip_root / "Output" / "FG").iterdir()) == ["00001.exr", "00002.exr"]


def test_downloaded_subset_mixed_extensions_respects_position_and_offset(tmp_path: Path, monkeypatch):
    subset_names = ["shot_0001_v2.png", "shot_0002_v3.exr"]
    clip_root = tmp_path / "clip"
    frames_dir = _make_frames(clip_root / "Frames", subset_names, valid_images=True)
    clip = SimpleNamespace(
        name="shot",
        root_path=str(clip_root),
        input_asset=SimpleNamespace(asset_type="sequence", path=str(frames_dir), frame_count=2),
    )
    job = GPUJob(
        JobType.INFERENCE,
        "shot",
        params={"frame_range": [1, 2], "_frame_range_subset": True, "_frame_numbering": "position"},
    )
    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(2))
    engine = v2_engine.V2InferenceEngine()
    run = engine.run_clip(object(), clip, _params(), _outputs(), gpu_lock=threading.Lock(), job=job, frame_range=(1, 2))
    assert [r.frame_index for r in run.results] == [1, 2]


def test_agent_forwards_frame_numbering_for_downloaded_subset(monkeypatch):
    from web.node.file_transfer import TransferStats

    agent = agent_module.NodeAgent.__new__(agent_module.NodeAgent)
    agent.file_transfer = SimpleNamespace(set_job_id=lambda *_args, **_kwargs: None)
    agent._gpu_indices = [0]
    agent._job_runs = {}
    captured: dict = {}
    monkeypatch.setattr(agent, "_download_job_files", lambda _job: ("/tmp/clip", TransferStats()))
    monkeypatch.setattr(agent, "_run_single_gpu", lambda job, _root: captured.update(job))
    monkeypatch.setattr(agent, "_verify_output_produced", lambda *_args: None)
    monkeypatch.setattr(agent, "_is_cancelled", lambda _job_id: False)
    monkeypatch.setattr(agent, "_upload_results", lambda *_args, **_kwargs: TransferStats())
    monkeypatch.setattr(agent, "_cleanup_temp", lambda *_args: None)
    monkeypatch.setattr(agent, "_report_result", lambda *_args, **_kwargs: None)

    agent._process_job(
        {
            "id": "job",
            "clip_name": "clip",
            "job_type": "inference",
            "use_shared_storage": False,
            "frame_numbering": "position",
            "params": {"frame_range": [1, 2]},
        }
    )

    assert captured["params"]["_frame_range_subset"] is True
    assert captured["params"]["_frame_numbering"] == "position"


@pytest.mark.parametrize("capabilities", [["cuda", "opaque_job_files_v1"], ["cuda"]], ids=["opaque", "non-opaque"])
def test_end_to_end_node_range_with_outside_collision(tmp_path: Path, monkeypatch, capabilities: list[str]):
    clips_dir = tmp_path / "clips"
    clip_root = clips_dir / "shot"
    names = ["shot_0000_v2.png", "shot_0001_v2.png", "shot_0002_v3.png", "shot_0003_v3.png"]
    _make_frames(clip_root / "Frames", names, valid_images=True)

    queue = GPUJobQueue()
    job = GPUJob(
        JobType.INFERENCE,
        "shot",
        params={
            "frame_range": [1, 2],
            "output_config": {"comp_enabled": False, "processed_enabled": False, "fg_enabled": True},
        },
    )
    assert queue.submit(job)
    node = NodeInfo(node_id="node-1", name="n", host="h", visibility="shared", capabilities=capabilities)
    state = SimpleNamespace(get_node=lambda _id: node, set_busy=lambda *_a: None, set_idle=lambda *_a: None)

    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: state)
    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=scan_clips_dir))
    monkeypatch.setattr(nodes_routes, "resolve_node_clips_dir", lambda _org: str(clips_dir))
    monkeypatch.setattr("web.api.worker._chain_next_pipeline_step", lambda *_a: None)
    monkeypatch.setattr("web.api.auth.AUTH_ENABLED", False)

    app = FastAPI()
    app.include_router(nodes_routes.router)
    app.dependency_overrides[nodes_routes._check_node_auth] = lambda: None
    monkeypatch.setattr(nodes_routes, "_get_node_owner_id", lambda *_: None)
    client = TestClient(app)

    class Proxy:
        def __init__(self, headers=None, **_kwargs):
            self.headers = headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, url, **kwargs):
            return client.get(url, **kwargs)

        def post(self, url, **kwargs):
            return client.post(url, **kwargs)

        def stream(self, method, url, **kwargs):
            return client.stream(method, url, **kwargs)

    fake_httpx = SimpleNamespace(Client=Proxy, URL=httpx.URL, HTTPStatusError=httpx.HTTPStatusError)
    monkeypatch.setattr(agent_module, "httpx", fake_httpx)
    monkeypatch.setattr(transfer_module, "httpx", fake_httpx)
    node_tmp = tmp_path / "node-tmp"
    node_tmp.mkdir()
    monkeypatch.setattr(agent_module.config, "TEMP_DIR", str(node_tmp))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")

    from backend.service import CorridorKeyService

    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(2))
    monkeypatch.setattr(v2_engine.V2InferenceEngine, "load_model", lambda self, _device: object())
    monkeypatch.setattr(CorridorKeyService, "detect_device", lambda self: "cpu")
    monkeypatch.setattr(CorridorKeyService, "unload_engines", lambda self: None)

    agent = agent_module.NodeAgent.__new__(agent_module.NodeAgent)
    agent.node_id = "node-1"
    agent.main_url = "http://testserver"
    agent.tray = None
    agent._gpu_indices = [0]
    agent._job_runs = {}

    job_data = client.get("/api/nodes/node-1/next-job").json()["job"]
    assert job_data["frame_numbering"] == "position"
    agent._process_job(job_data)

    assert job.status == JobStatus.COMPLETED, job.error_message
    assert sorted(os.listdir(clip_root / "Output" / "FG")) == ["00001.exr", "00002.exr"]
    assert json.loads(json.dumps(job_data))["frame_numbering"] == "position"


def test_downloaded_subset_without_frame_numbering_uses_offset_on_collision(tmp_path: Path, monkeypatch):
    subset_names = [f"shot_{i:04d}_v2.png" for i in range(5, 9)]
    clip_root = tmp_path / "clip"
    frames_dir = _make_frames(clip_root / "Frames", subset_names)
    clip = SimpleNamespace(
        name="shot",
        root_path=str(clip_root),
        input_asset=SimpleNamespace(asset_type="sequence", path=str(frames_dir), frame_count=4),
    )
    job = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [5, 8], "_frame_range_subset": True})
    monkeypatch.setattr(v2_engine, "_v2_run_inference", _fake_v2_runtime(4))
    engine = v2_engine.V2InferenceEngine()
    run = engine.run_clip(object(), clip, _params(), _outputs(), gpu_lock=threading.Lock(), job=job, frame_range=(5, 8))
    assert [r.frame_index for r in run.results] == [5, 6, 7, 8]


def test_old_opaque_node_gets_positional_aliases_for_range():
    names = [f"shot_{i:04d}_v2.png" for i in range(12)]
    aliases = node_file_aliases(names)
    sliced = list(aliases)[5:9]
    assert sliced == ["000005_5.png", "000006_6.png", "000007_7.png", "000008_8.png"]


def test_server_counts_only_matching_positions_for_suffix_names(monkeypatch):
    names = [f"shot_{i:04d}_v2.png" for i in range(12)]
    job = GPUJob(JobType.INFERENCE, "shot")
    job.claimed_by = "node-1"
    job.started_at = 1.0
    expected = nodes_routes._expected_frame_indices(job, _seq_clip(names))
    assert expected == set(range(12))
    assert nodes_routes._matches_expected_frame("00002.exr", expected) is True
    assert nodes_routes._matches_expected_frame("00012.exr", expected) is False
    nodes_routes._record_uploaded_frames(job, "fg", ["00002.exr"])
    try:
        assert nodes_routes._count_uploaded_frames(job, ["fg"], expected) == 1
    finally:
        nodes_routes.clear_uploaded_frames(job)


def test_claim_payload_reports_trailing_for_normal_and_omits_for_shared(tmp_path: Path, monkeypatch):
    clips_dir = tmp_path / "clips"
    _make_frames(clips_dir / "shot" / "Frames", ["frame_0001.png", "frame_0002.png"], valid_images=True)

    queue = GPUJobQueue()
    node = NodeInfo(node_id="node-1", name="n", host="h", visibility="shared", capabilities=["cuda"])
    state = SimpleNamespace(get_node=lambda _id: node, set_busy=lambda *_a: None, set_idle=lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: state)
    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=scan_clips_dir))
    monkeypatch.setattr(nodes_routes, "resolve_node_clips_dir", lambda _org: str(clips_dir))
    monkeypatch.setattr("web.api.auth.AUTH_ENABLED", False)

    app = FastAPI()
    app.include_router(nodes_routes.router)
    app.dependency_overrides[nodes_routes._check_node_auth] = lambda: None
    monkeypatch.setattr(nodes_routes, "_get_node_owner_id", lambda *_: None)
    client = TestClient(app)

    http_job = GPUJob(JobType.INFERENCE, "shot")
    assert queue.submit(http_job)
    claimed_http = client.get("/api/nodes/node-1/next-job").json()["job"]
    assert claimed_http["frame_numbering"] == "trailing"
    queue.complete_job(http_job)

    node.shared_storage = str(clips_dir)
    shared_job = GPUJob(JobType.INFERENCE, "shot")
    assert queue.submit(shared_job)
    claimed_shared = client.get("/api/nodes/node-1/next-job").json()["job"]
    assert "frame_numbering" not in claimed_shared
