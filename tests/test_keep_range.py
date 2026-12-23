"""Shard jobs: render a range with run-in/tail, publish only ``keep_range``.

The model is faked; staging, publication, the service and the node code are real.
"""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.service as service_module
from backend import v2_engine
from backend.errors import CorridorKeyError
from backend.service import CorridorKeyService, InferenceParams, OutputConfig
from web.node.agent import NodeAgent

OUTPUTS = OutputConfig(
    fg_enabled=False, matte_enabled=True, matte_format="exr", comp_enabled=False, processed_enabled=False
)
PROFILE = {"chunk": 8, "stride": 4}


def _make_clip(root: Path, frames=None) -> Path:
    frame_dir = root / "plate" / "Frames"
    frame_dir.mkdir(parents=True)
    for number in range(20) if frames is None else frames:
        cv2.imwrite(str(frame_dir / f"frame_{number:06d}.png"), np.full((8, 8, 3), number % 255, np.uint8))
    return root / "plate"


@pytest.fixture
def fake_model(monkeypatch):
    """Writes one alpha EXR per staged input frame, valued like its source."""
    seen: list[dict] = []

    def run(_model, input_path, output_dir, cfg, _writer, *, on_progress=None, **kwargs):
        files = sorted(p for p in Path(input_path).iterdir() if p.suffix == ".png")
        seen.append({"chunk": cfg.hann_chunk, "stride": cfg.hann_stride, "auto": cfg.auto_vram, **kwargs})
        alpha_dir = Path(output_dir) / "plate_alpha_exr"
        alpha_dir.mkdir(parents=True)
        for index, path in enumerate(files):
            value = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)[0, 0] / 255.0
            cv2.imwrite(str(alpha_dir / f"alpha_{index:06d}.exr"), np.full((8, 8), value, np.float32))
            on_progress(index)

    monkeypatch.setattr(v2_engine, "_v2_run_inference", run)
    monkeypatch.setattr(v2_engine, "load_runtime_model", lambda device: object())
    return seen


def _service() -> CorridorKeyService:
    service = CorridorKeyService()
    service._device = "cpu"
    return service


def _clip(service: CorridorKeyService, clip_dir: Path):
    return next(c for c in service.scan_clips(str(clip_dir.parent)) if c.name == "plate")


def _matte(clip_dir: Path) -> dict[int, float]:
    out = clip_dir / "Output" / "Matte"
    return {
        int(p.stem): round(float(cv2.imread(str(p), cv2.IMREAD_UNCHANGED)[0, 0]) * 255) for p in sorted(out.iterdir())
    }


def _run(service, clip_dir, *, params=None, job=None, progress=None, **kwargs):
    return service.run_inference(
        _clip(service, clip_dir),
        params or InferenceParams(),
        job=job,
        on_progress=(lambda _name, done, total: progress.append((done, total))) if progress is not None else None,
        output_config=OUTPUTS,
        **kwargs,
    )


def test_only_kept_frames_are_published_and_shards_add_up(tmp_path, fake_model):
    clip_dir = _make_clip(tmp_path)
    service = _service()
    progress = []

    results = _run(service, clip_dir, frame_range=(4, 15), keep_range=(8, 11), progress=progress)

    assert [r.frame_index for r in results] == [8, 9, 10, 11]
    assert _matte(clip_dir) == {n: n for n in range(8, 12)}
    # Progress counts the rendered frames and never passes the total.
    assert progress[-1] == (12, 12)
    assert all(done <= total for done, total in progress)

    _run(service, clip_dir, frame_range=(8, 19), keep_range=(12, 19))
    assert _matte(clip_dir) == {n: n for n in range(8, 20)}
    assert not list((clip_dir / "Output").glob("*.tmp"))
    assert (clip_dir / "Output" / ".corridorkey_manifest.json").is_file()


def test_shard_does_not_mark_the_clip_complete(tmp_path, fake_model):
    clip_dir = _make_clip(tmp_path)
    service = _service()
    clip = _clip(service, clip_dir)
    before = clip.state

    service.run_inference(clip, InferenceParams(), output_config=OUTPUTS, frame_range=(0, 19), keep_range=(0, 9))

    assert clip.state == before


def test_without_new_params_the_whole_range_is_published(tmp_path, fake_model):
    clip_dir = _make_clip(tmp_path)

    _run(_service(), clip_dir, frame_range=(4, 7))

    assert sorted(_matte(clip_dir)) == [4, 5, 6, 7]


@pytest.mark.parametrize("subset_download", [False, True])
def test_names_follow_source_numbers_like_a_full_render(tmp_path, fake_model, subset_download):
    """keep_range is positional (like frame_range); names keep the source numbering."""
    # A node download holds only positions 4..15 of a sequence starting at 1001.
    numbers = range(1005, 1017) if subset_download else range(1001, 1021)
    clip_dir = _make_clip(tmp_path, numbers)
    job = SimpleNamespace(id="j", params={"_frame_range_subset": subset_download}, is_cancelled=False)

    _run(_service(), clip_dir, job=job, frame_range=(4, 15), keep_range=(8, 11))

    assert sorted(_matte(clip_dir)) == [1009, 1010, 1011, 1012]


def test_digitless_names_keep_the_offset_when_frames_are_restaged(tmp_path, fake_model):
    source = tmp_path / "in"
    source.mkdir()
    for name in ("a.png", "b.png"):
        cv2.imwrite(str(source / name), np.zeros((4, 4, 3), np.uint8))

    assert v2_engine._source_frames(source, None, tmp_path / "staged", 40) == [40, 41]


@pytest.mark.parametrize(
    ("frame_range", "keep_range"),
    [((4, 15), (3, 10)), ((4, 15), (10, 16)), ((4, 15), (11, 10)), ((4, 15), [5]), ((10, 30), (18, 25))],
)
def test_bad_keep_range_fails_without_publishing(tmp_path, fake_model, frame_range, keep_range):
    clip_dir = _make_clip(tmp_path)

    with pytest.raises(CorridorKeyError, match="keep_range"):
        _run(_service(), clip_dir, frame_range=frame_range, keep_range=keep_range)

    assert not list((clip_dir / "Output").glob("Matte/*"))


# --- temporal profile ---


def test_pinned_profile_reaches_the_runtime(tmp_path, fake_model):
    clip_dir = _make_clip(tmp_path)

    _run(_service(), clip_dir, temporal_profile={"chunk": 24, "stride": 12})

    assert (fake_model[0]["chunk"], fake_model[0]["stride"], fake_model[0]["auto"]) == (24, 12, False)


@pytest.mark.parametrize(
    "value",
    [{"chunk": 8}, {"chunk": 8, "stride": 9}, {"chunk": 8, "stride": 0}, {"chunk": "8", "stride": 4}, [8, 4]],
)
def test_bad_temporal_profile_is_rejected(value):
    with pytest.raises(CorridorKeyError, match="temporal_profile"):
        v2_engine.parse_temporal_profile(value)


def _configure_pinned(tmp_path, monkeypatch, budget_gb):
    import torch

    frames = tmp_path / "frames"
    frames.mkdir()
    cv2.imwrite(str(frames / "0.png"), np.zeros((1080, 1920, 3), np.uint8))
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(v2_engine, "_vram_budget_gb", lambda: budget_gb)
    cfg = SimpleNamespace(shape_quantum=128, hann_chunk=80, hann_stride=40, low_vram=False, auto_vram=True)
    warnings = []
    v2_engine._configure_vram(cfg, frames, 100, "auto", warnings.append, "cuda", (24, 12))
    assert warnings == []
    return cfg


@pytest.mark.parametrize(("budget_gb", "low_vram"), [(24.0, False), (10.0, True)])
def test_pinned_profile_only_toggles_low_vram(tmp_path, monkeypatch, budget_gb, low_vram):
    cfg = _configure_pinned(tmp_path, monkeypatch, budget_gb)

    assert (cfg.hann_chunk, cfg.hann_stride, cfg.auto_vram, cfg.low_vram) == (24, 12, False, low_vram)


def test_pinned_profile_that_cannot_fit_fails(tmp_path, monkeypatch):
    with pytest.raises(CorridorKeyError, match="chunk=24, stride=12 does not fit"):
        _configure_pinned(tmp_path, monkeypatch, 4.0)


# --- alpha hints ---


def _hint(clip_dir: Path, values, kind: str) -> None:
    hint_dir = clip_dir / "AlphaHint"
    hint_dir.mkdir()
    for index, value in enumerate(values):
        cv2.imwrite(str(hint_dir / f"{index:05d}.png"), np.full((8, 8), value, np.uint8))
    (hint_dir / ".alpha_hint.json").write_text(f'{{"kind": "{kind}"}}')


@pytest.fixture
def stitched(monkeypatch):
    seen = []

    def stitch(frame_dir, video_path, **_kwargs):
        seen.extend(int(cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)[0, 0]) for p in sorted(Path(frame_dir).iterdir()))
        Path(video_path).write_bytes(b"video")

    monkeypatch.setattr("backend.ffmpeg_tools.stitch_video", stitch)
    return seen


def test_full_hint_sequence_is_sliced_to_the_render_range(tmp_path, fake_model, stitched):
    clip_dir = _make_clip(tmp_path)
    _hint(clip_dir, range(100, 120), "sequence")

    _run(
        _service(),
        clip_dir,
        params=InferenceParams(alpha_hint={"enabled": True}),
        frame_range=(4, 15),
        keep_range=(8, 9),
    )

    assert stitched == list(range(104, 116))


def test_hint_sequence_too_short_for_a_shard_fails(tmp_path, fake_model, stitched):
    clip_dir = _make_clip(tmp_path)
    _hint(clip_dir, range(100, 110), "sequence")

    with pytest.raises(ValueError, match="does not cover the render range"):
        _run(
            _service(),
            clip_dir,
            params=InferenceParams(alpha_hint={"enabled": True}),
            frame_range=(4, 15),
            keep_range=(8, 9),
        )


@pytest.mark.parametrize("subset_download", [False, True])
def test_first_frame_hint_is_rejected_for_a_later_render_start(tmp_path, fake_model, subset_download):
    clip_dir = _make_clip(tmp_path, range(4, 16) if subset_download else range(20))
    _hint(clip_dir, [255], "image")
    job = SimpleNamespace(id="j", params={"_frame_range_subset": subset_download}, is_cancelled=False)

    with pytest.raises(CorridorKeyError, match="first-frame alpha hint"):
        _run(
            _service(),
            clip_dir,
            job=job,
            params=InferenceParams(alpha_hint={"enabled": True}),
            frame_range=(4, 15),
            keep_range=(8, 9),
        )
    assert fake_model == []


def test_first_frame_hint_is_allowed_from_frame_zero(tmp_path, fake_model):
    clip_dir = _make_clip(tmp_path)
    _hint(clip_dir, [255], "image")

    _run(
        _service(),
        clip_dir,
        params=InferenceParams(alpha_hint={"enabled": True}),
        frame_range=(0, 11),
        keep_range=(0, 7),
    )

    assert fake_model[0]["initial_hint_path"].endswith("00000.png")


# --- node agent ---


def _job_params(**extra):
    return {
        "inference_params": {},
        "output_config": OUTPUTS.to_dict(),
        "frame_range": [4, 15],
        "keep_range": [8, 11],
        "temporal_profile": PROFILE,
        **extra,
    }


def test_node_uploads_only_kept_frames(tmp_path, fake_model, monkeypatch):
    clip_dir = _make_clip(tmp_path / "work", range(4, 16))  # what the node downloaded
    uploaded = []

    class Transfer:
        def set_job_id(self, _job_id):
            pass

        def upload_directory(self, _clip, pass_name, src_dir, **_kwargs):
            uploaded.extend((pass_name, name) for name in sorted(os.listdir(src_dir)))
            return 0, SimpleNamespace(bytes_transferred=0, elapsed_seconds=0.0)

    reports = []
    agent = NodeAgent.__new__(NodeAgent)
    agent._gpu_indices = [0]
    agent.file_transfer = Transfer()
    agent._download_job_files = lambda _job: (str(clip_dir.parent), SimpleNamespace(mbps=0.0))
    agent._cleanup_temp = lambda _dir: None
    agent._is_cancelled = lambda _id: False
    agent._report_progress = lambda *_a, **_k: True
    agent._report_result = lambda _id, status, *_a, **_k: reports.append(status)
    monkeypatch.setattr(service_module.CorridorKeyService, "detect_device", lambda self: "cpu")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")

    agent._process_job({"id": "j", "job_type": "inference", "clip_name": "plate", "params": _job_params()})

    assert uploaded == [("matte", f"{n:05d}.exr") for n in range(8, 12)]
    assert reports == ["completed"]
    assert (fake_model[0]["chunk"], fake_model[0]["stride"]) == (8, 4)


def test_gpu_subprocess_forwards_shard_params(monkeypatch):
    from web.shared.gpu_subprocess import gpu_worker_main

    calls = []
    clip = SimpleNamespace(name="plate", state=SimpleNamespace(value="READY"))

    class Service:
        def detect_device(self):
            return "cuda"

        def scan_clips(self, _clips_dir):
            return [clip]

        def run_inference(self, _clip, _params, **kwargs):
            calls.append(kwargs)

        def unload_engines(self):
            pass

    class Queue:
        def __init__(self, items=()):
            self.items = list(items)

        def get(self):
            return self.items.pop(0)

        def put(self, _value):
            pass

    monkeypatch.setattr(service_module, "CorridorKeyService", Service)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    job = {"id": "j", "job_type": "inference", "clip_name": "plate", "params": _job_params()}

    gpu_worker_main(0, Queue([{"action": "run", "clips_dir": "/c", "job": job}, {"action": "stop"}]), Queue())

    assert calls[0]["keep_range"] == [8, 11]
    assert calls[0]["temporal_profile"] == PROFILE


def test_verify_output_counts_kept_frames(tmp_path):
    matte = tmp_path / "Output" / "Matte"
    matte.mkdir(parents=True)
    for n in range(3):
        (matte / f"{n:05d}.exr").write_bytes(b"x")
    agent = NodeAgent.__new__(NodeAgent)

    with pytest.raises(RuntimeError, match="3 of 4 kept frames"):
        agent._verify_output_produced("inference", str(tmp_path), _job_params())
    (matte / "00003.exr").write_bytes(b"x")
    agent._verify_output_produced("inference", str(tmp_path), _job_params())


# --- server ---


def test_result_uploads_add_to_the_output_dir(tmp_path, monkeypatch):
    """Shards upload into one clip; an upload must never clear another's frames."""
    from fastapi import UploadFile

    from web.api.routes import nodes as nodes_routes

    matte = tmp_path / "Output" / "Matte"
    matte.mkdir(parents=True)
    (matte / "00000.exr").write_bytes(b"other shard")
    clip = SimpleNamespace(name="plate", root_path=str(tmp_path))
    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_a: None)
    monkeypatch.setattr(nodes_routes, "_node_clips_dir", lambda *_a, **_k: str(tmp_path))
    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _d: [clip]))

    upload = UploadFile(io.BytesIO(b"mine"), filename="00001.exr")
    asyncio.run(nodes_routes.upload_result_file("n", "plate", "matte", "00001.exr", upload, None, job_id=None))

    assert sorted(os.listdir(matte)) == ["00000.exr", "00001.exr"]


def test_capability_flag_reaches_the_nodes_list(monkeypatch):
    from web.api.routes import nodes as nodes_routes

    monkeypatch.setattr(nodes_routes, "_AUTH_TOKEN", "")
    monkeypatch.setattr("web.node.agent.enumerate_gpus", lambda: [])
    app = FastAPI()
    app.include_router(nodes_routes.router)
    client = TestClient(app)
    payload = {}
    agent = NodeAgent.__new__(NodeAgent)
    agent._gpu_indices = []
    agent.node_id = "shard-node"
    agent.name = "shard-node"
    agent.shared_storage = None
    agent.tray = None
    agent._host_ip = lambda: "127.0.0.1"
    agent._api = lambda _m, _p, json: (
        payload.update(json) or SimpleNamespace(raise_for_status=lambda: None, json=lambda: {})
    )
    agent._register()
    # CPU-only payloads are refused by the VRAM floor; give it a GPU.
    payload.update(gpu_name="g", vram_total_gb=24)

    assert client.post("/api/nodes/register", json=payload).status_code == 200

    node = next(n for n in client.get("/api/nodes").json() if n["node_id"] == "shard-node")
    assert "keep_range_v1" in node["capabilities"]
    from web.api.nodes import NodeInfo

    assert "keep_range_v1" in NodeInfo.from_dict(node).capabilities
