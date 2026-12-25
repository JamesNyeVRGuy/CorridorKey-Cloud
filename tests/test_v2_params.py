from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import torch
from fastapi import HTTPException
from pydantic import ValidationError

from backend import v2_engine
from backend.frame_ranges import inclusive_frame_slice
from backend.v2_engine import _publish_sequence, build_inference_config
from corridorkey.video_io import apply_linear_adjust
from web.api.routes.jobs import _validated_frame_range
from web.api.schemas import InferenceParamsSchema
from web.node.file_transfer import FileTransfer


def _outputs():
    return SimpleNamespace(enabled_outputs={"fg"}, fg_format="exr")


@pytest.mark.parametrize(
    ("mode", "chunk", "stride", "automatic"),
    [("auto", 80, 40, True), ("short", 8, 4, False), ("medium", 24, 12, False), ("long", 48, 24, False)],
)
def test_time_awareness_config_mapping(mode, chunk, stride, automatic, tmp_path):
    params = InferenceParamsSchema(time_awareness=mode)
    cfg = build_inference_config(params, _outputs(), tmp_path)
    assert (cfg.hann_chunk, cfg.hann_stride, cfg.auto_vram) == (chunk, stride, automatic)


def test_time_awareness_fallback_warns_and_uses_auto(tmp_path, monkeypatch):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    assert v2_engine.cv2.imwrite(str(frame_dir / "000000.png"), np.zeros((8, 8, 3), dtype=np.uint8))
    cfg = build_inference_config(InferenceParamsSchema(time_awareness="long"), _outputs(), tmp_path)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "mem_get_info", lambda: (2 * 2**30, 2 * 2**30))
    monkeypatch.setattr(torch.cuda, "memory_reserved", lambda: 0)
    monkeypatch.setattr(v2_engine, "estimate_peak_vram_gb", lambda *_args: 10.0)
    profile_calls = []
    monkeypatch.setattr(v2_engine, "select_vram_profile", lambda *args: profile_calls.append(args) or (8, 4, True, 1.0))
    warnings = []
    v2_engine._configure_vram(cfg, frame_dir, 1, "long", warnings.append)
    assert cfg.auto_vram is True
    assert "Time awareness 'long' does not fit in 2.0 GB; using auto" in warnings[0]
    assert profile_calls


def test_auto_time_awareness_avoids_cuda_queries_without_cuda(tmp_path, monkeypatch):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    cfg = build_inference_config(InferenceParamsSchema(), _outputs(), tmp_path)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(
        torch.cuda,
        "mem_get_info",
        lambda: pytest.fail("CUDA memory query should not run without CUDA"),
    )
    v2_engine._configure_vram(cfg, frame_dir, 1, "auto", None)
    assert cfg.auto_vram is False
    assert (cfg.hann_chunk, cfg.hann_stride) == (8, 4)


def test_schema_bounds_and_old_payload_defaults():
    old = InferenceParamsSchema(input_is_linear=True)
    assert old.time_awareness == "auto" and old.exr_depth == "half"
    with pytest.raises(ValidationError):
        InferenceParamsSchema(linear_brightness=10.1)
    with pytest.raises(ValidationError):
        InferenceParamsSchema(frame_start=-1)


def test_frame_range_validation():
    assert _validated_frame_range(InferenceParamsSchema(frame_start=4, frame_end=9), 12) == (4, 9)
    assert _validated_frame_range(InferenceParamsSchema(), 12) is None
    with pytest.raises(HTTPException) as error:
        _validated_frame_range(InferenceParamsSchema(frame_start=12), 12)
    assert error.value.status_code == 422


def test_linear_adjustment_formula():
    image = np.full((1, 1, 3), 0.5, dtype=np.float32)
    params = {"linear_brightness": 2.0, "linear_contrast": 1.0, "linear_contrast_pivot": 0.18}
    result = apply_linear_adjust(image, params)
    assert np.allclose(result, 1.0)


@pytest.mark.parametrize(("exr_depth", "expected_pixel_type"), [("half", 1), ("float", 2)])
def test_linear_adjustment_changes_staged_frame_pixels(tmp_path, exr_depth, expected_pixel_type):
    frame_dir = tmp_path / "frames"
    frame_dir.mkdir()
    source = np.full((2, 2, 3), 0.5, dtype=np.float32)
    source_path = frame_dir / "000000.exr"
    assert v2_engine.cv2.imwrite(str(source_path), source)
    params = SimpleNamespace(
        linear_brightness=2.0,
        linear_contrast=1.0,
        linear_contrast_pivot=0.18,
        exr_depth=exr_depth,
    )
    v2_engine._adjust_linear_frames(frame_dir, params)
    adjusted = v2_engine.cv2.imread(str(frame_dir / "000000.exr"), v2_engine.cv2.IMREAD_UNCHANGED)
    assert np.allclose(adjusted, 1.0)
    output_dir = tmp_path / "clip_fg_exr"
    output_dir.mkdir()
    output_path = output_dir / "fg_000000.exr"
    assert v2_engine.cv2.imwrite(str(output_path), adjusted)
    v2_engine._invert_linear_outputs(tmp_path, params)
    restored = v2_engine.cv2.imread(str(output_path), v2_engine.cv2.IMREAD_UNCHANGED)
    assert np.allclose(restored, source, atol=1e-5)
    header = _read_exr_header(output_path)
    assert {pixel_type for _name, pixel_type in header["channels"]} == {expected_pixel_type}
    assert header["compression"] == 3


def _read_exr_header(path):
    data = Path(path).read_bytes()
    assert int.from_bytes(data[:4], "little") == 20000630
    cursor = 8
    attributes = {}
    while data[cursor] != 0:
        name_end = data.index(b"\0", cursor)
        name = data[cursor:name_end].decode()
        type_start = name_end + 1
        type_end = data.index(b"\0", type_start)
        attr_type = data[type_start:type_end].decode()
        size = int.from_bytes(data[type_end + 1 : type_end + 5], "little")
        value_start = type_end + 5
        attributes[name] = (attr_type, data[value_start : value_start + size])
        cursor = value_start + size
    chlist = attributes["channels"][1]
    channels = []
    pos = 0
    while chlist[pos] != 0:
        name_end = chlist.index(b"\0", pos)
        channel = chlist[pos:name_end].decode()
        pixel_type = int.from_bytes(chlist[name_end + 1 : name_end + 5], "little")
        channels.append((channel, pixel_type))
        pos = name_end + 1 + 16
    return {"channels": channels, "compression": attributes["compression"][1][0]}


def test_linear_checker_rebuild_preserves_checker_background(tmp_path):
    fg_dir = tmp_path / "clip_fg_exr"
    alpha_dir = tmp_path / "clip_alpha_exr"
    comp_dir = tmp_path / "clip_checker_comp_despill100_exr"
    for directory in (fg_dir, alpha_dir, comp_dir):
        directory.mkdir()
    params = SimpleNamespace(
        linear_brightness=2.0,
        linear_contrast=1.0,
        linear_contrast_pivot=0.18,
        exr_depth="float",
        despill_strength=0.0,
    )
    adjusted_fg = np.full((2, 2, 3), 1.0, dtype=np.float32)
    alpha = np.array([[0.0, 1.0], [0.0, 1.0]], dtype=np.float32)
    checker = v2_engine.srgb_to_linear(v2_engine.make_checker(2, 2))
    comp = np.ascontiguousarray(checker[::-1].transpose(1, 2, 0))
    assert v2_engine.cv2.imwrite(str(fg_dir / "fg_000000.exr"), adjusted_fg)
    assert v2_engine.cv2.imwrite(str(alpha_dir / "alpha_000000.exr"), alpha)
    comp_path = comp_dir / "checker_comp_despill100_000000.exr"
    assert v2_engine.cv2.imwrite(str(comp_path), comp)

    v2_engine._invert_linear_outputs(tmp_path, params)

    output = v2_engine.cv2.imread(str(comp_path), v2_engine.cv2.IMREAD_UNCHANGED)
    expected_background = comp[0, 0]
    assert np.allclose(output[0, 0], expected_background, atol=1e-6)


def test_exr_depth_mapping(tmp_path: Path):
    cfg = build_inference_config(InferenceParamsSchema(exr_depth="float"), _outputs(), tmp_path)
    assert cfg.exr_dtype == "float"


def test_selected_frames_keep_source_numbering(tmp_path: Path):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / "fg_000000.exr").write_bytes(b"frame 57")
    (source / "fg_000001.exr").write_bytes(b"frame 58")
    assert _publish_sequence(source, str(destination), "exr", "clip", False, 57) == 2
    assert sorted(p.name for p in destination.iterdir()) == ["00057.exr", "00058.exr"]


def test_selected_remote_frames_use_source_file_numbers(tmp_path: Path):
    source = tmp_path / "remote"
    destination = tmp_path / "selected"
    source.mkdir()
    (source / "000057.png").write_bytes(b"frame 57")
    (source / "000058.png").write_bytes(b"frame 58")
    assert v2_engine._source_frames(source, (0, 1), destination) == [57, 58]
    assert sorted(path.name for path in destination.iterdir()) == ["000000.png", "000001.png"]


def test_unranged_nonzero_sequence_keeps_natural_source_numbering(tmp_path: Path):
    source = tmp_path / "plate"
    destination = tmp_path / "selected"
    source.mkdir()
    for name in ("10.exr", "2.exr", "1.exr"):
        (source / name).write_bytes(name.encode())
    assert v2_engine._source_frames(source, None, destination) == [1, 2, 10]


def test_unranged_wrapper_maps_nonzero_sequence_to_source_indices(tmp_path, monkeypatch):
    source = tmp_path / "plate"
    scratch = tmp_path / "scratch"
    source.mkdir()
    scratch.mkdir()
    for name in ("plate_1001.png", "plate_1002.png"):
        (source / name).write_bytes(b"source")

    def fake_runtime(_model, _input, output_dir, *_args, **_kwargs):
        out = Path(output_dir) / "plate_fg_exr"
        out.mkdir()
        (out / "fg_000000.exr").write_bytes(b"first")
        (out / "fg_000001.exr").write_bytes(b"second")

    monkeypatch.setattr(v2_engine, "_v2_run_inference", fake_runtime)
    frame_numbers = v2_engine.run_clip_inference(
        object(),
        source,
        scratch,
        params=InferenceParamsSchema(),
        output_config=_outputs(),
        clip_name="plate",
    )
    destination = tmp_path / "published"
    destination.mkdir()
    assert frame_numbers == [1001, 1002]
    assert (
        _publish_sequence(
            scratch / "plate_fg_exr", str(destination), "exr", "plate", False, frame_numbers=frame_numbers
        )
        == 2
    )
    assert sorted(path.name for path in destination.iterdir()) == ["01001.exr", "01002.exr"]


@pytest.mark.parametrize(
    ("frame_range", "expected"),
    [((0, 0), ["f0.exr"]), ((1, 2), ["f1.exr", "f2.exr"])],
)
def test_remote_per_file_transfer_uses_inclusive_range(tmp_path, monkeypatch, frame_range, expected):
    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        def iter_bytes(self, chunk_size):
            return [b"pixels"]

    class Client:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return Stream()

    monkeypatch.setattr("web.node.file_transfer.httpx.Client", Client)
    transfer = FileTransfer("http://server", "node")
    transfer.list_files = lambda *_args: ("Frames", ["f0.exr", "f1.exr", "f2.exr", "f3.exr"])
    count, _stats = transfer._download_per_file("clip", "input", str(tmp_path), frame_range)
    assert count == len(expected)
    assert sorted(p.name for p in (tmp_path / "Frames").iterdir()) == expected
    assert inclusive_frame_slice(["f0.exr", "f1.exr", "f2.exr"], frame_range) == expected


def test_remote_per_file_transfer_enforces_remaining_byte_budget(tmp_path, monkeypatch):
    from web.node.file_transfer import TransferSizeExceeded

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        def iter_bytes(self, chunk_size):
            return [b"too many bytes"]

    class Client:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return Stream()

    monkeypatch.setattr("web.node.file_transfer.httpx.Client", Client)
    transfer = FileTransfer("http://server", "node")
    transfer.list_files = lambda *_args: ("AlphaHint", ["000000.png"])
    with pytest.raises(TransferSizeExceeded, match="byte limit"):
        transfer._download_per_file("clip", "alpha", str(tmp_path), None, max_bytes=3)
    assert not (tmp_path / "AlphaHint" / "000000.png.part").exists()


def test_pipeline_jobs_keep_per_clip_ranges(monkeypatch):
    from types import SimpleNamespace

    from backend.clip_state import ClipState
    from web.api.routes import jobs as jobs_routes
    from web.api.schemas import PipelineJobRequest

    clips = [
        SimpleNamespace(
            name="short",
            state=ClipState.READY,
            input_asset=SimpleNamespace(frame_count=30, asset_type="sequence"),
        ),
        SimpleNamespace(
            name="long",
            state=ClipState.READY,
            input_asset=SimpleNamespace(frame_count=50, asset_type="sequence"),
        ),
    ]
    queued = []

    class Queue:
        def submit(self, job):
            queued.append(job)
            return True

    class Service:
        def scan_clips(self, _path):
            return clips

    monkeypatch.setattr(jobs_routes, "get_queue", lambda: Queue())
    monkeypatch.setattr(jobs_routes, "get_service", lambda: Service())
    monkeypatch.setattr(jobs_routes, "_stamp_job", lambda job, *_args, **_kwargs: job)
    monkeypatch.setattr(jobs_routes, "_job_to_schema", lambda job: job)
    monkeypatch.setattr(jobs_routes, "estimate_gpu_seconds", lambda *_args: 1.0)
    monkeypatch.setattr("web.api.org_isolation.resolve_clips_dir", lambda _request: "/clips")

    jobs_routes.submit_pipeline(
        PipelineJobRequest(clip_names=["short", "long"], params=InferenceParamsSchema(frame_start=10)),
        object(),
    )
    assert [job.params["frame_range"] for job in queued] == [[10, 29], [10, 49]]
    assert queued[0].params is not queued[1].params


def test_video_cannot_use_linear_frame_controls():
    from fastapi import HTTPException

    from web.api.routes.jobs import _validate_linear_source

    clip = SimpleNamespace(input_asset=SimpleNamespace(asset_type="video"))
    with pytest.raises(HTTPException) as error:
        _validate_linear_source(InferenceParamsSchema(input_is_linear=True), clip)
    assert error.value.status_code == 422


def test_display_coded_sequence_cannot_use_linear_frame_controls():
    from fastapi import HTTPException

    from web.api.routes.jobs import _validate_linear_source

    asset = SimpleNamespace(
        asset_type="sequence",
        get_frame_files=lambda: ["frame_00001.png", "frame_00002.png"],
    )
    with pytest.raises(HTTPException) as error:
        _validate_linear_source(InferenceParamsSchema(input_is_linear=True), SimpleNamespace(input_asset=asset))
    assert error.value.status_code == 422


def test_node_warning_is_forwarded_to_job(monkeypatch):
    from backend.job_queue import GPUJob, JobType
    from web.api.routes import nodes as node_routes

    job = GPUJob(JobType.INFERENCE, "clip", claimed_by="node-a", org_id="org")
    sent = []
    monkeypatch.setattr(node_routes, "_check_node_identity", lambda *_args: None)
    monkeypatch.setattr(node_routes, "get_queue", lambda: SimpleNamespace(find_job_by_id=lambda _job_id: job))
    monkeypatch.setattr(
        node_routes.manager,
        "send_job_warning",
        lambda job_id, message, org_id=None, clip_name=None: sent.append((job_id, message, org_id, clip_name)),
    )
    response = node_routes.report_job_warning(
        "node-a", node_routes.JobWarningRequest(job_id=job.id, message="using auto"), object()
    )
    assert response == {"status": "ok"}
    assert sent == [(job.id, "using auto", "org", "clip")]
