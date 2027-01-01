"""Local GPU jobs run in a confined worker that holds none of the API's secrets."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")

import cv2
import numpy as np
import pytest

from backend.errors import CorridorKeyError
from backend.job_queue import GPUJob, JobStatus, JobType
from backend.service import CorridorKeyService
from web.api import auth, gpu_sandbox, gpu_sandbox_worker, media_confine, org_isolation, worker
from web.api.media_validate import InvalidMedia
from web.api.routes import system
from web.api.state import InMemoryJobState

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sandbox needs Linux")
needs_landlock = pytest.mark.skipif(not media_confine.landlock_abi(), reason="kernel has no Landlock")

_REPO = Path(__file__).resolve().parent.parent
_FAKE_WORKER = str(Path(__file__).with_name("gpu_sandbox_fake_worker.py"))
_SECRETS = (
    "CK_JWT_SECRET",
    "CK_DATABASE_URL",
    "CK_MIGRATION_URL",
    "CK_REDIS_URL",
    "CK_SUPABASE_SERVICE_KEY",
    "CK_GOTRUE_INTERNAL_URL",
    "CK_AUTH_TOKEN",
    "CK_SMTP_PASS",
    "CK_S3_SECRET_ACCESS_KEY",
    "CK_DISCORD_WEBHOOK_URL",
    "POSTGRES_PASSWORD",
    "DATABASE_URL",
    "JWT_SECRET",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "NVIDIA_API_KEY",
    "CUDA_SECRET",
)


@pytest.fixture(autouse=True)
def _environment(monkeypatch, tmp_path):
    for name in (
        "CK_LOCAL_GPU_SANDBOX",
        "CK_LOCAL_GPU_SCOPE",
        "CK_LOCAL_GPU_MEMORY_MB",
        "CK_LOCAL_GPU_SECONDS_PER_FRAME",
        "CK_MEDIA_SANDBOX",
        "CK_WEIGHTS_DIR",
        "CK_VMS_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    for name in _SECRETS:
        monkeypatch.setenv(name, f"secret-{name}")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("CK_TEMP_DIR", str(scratch))
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)


def _clip(clips_dir: Path, name: str = "shot") -> Path:
    frames = clips_dir / name / "Frames"
    frames.mkdir(parents=True)
    assert cv2.imwrite(str(frames / "frame_000000.png"), np.zeros((16, 24, 3), np.uint8))
    return clips_dir / name


def _sign_in_on(monkeypatch, base: Path) -> None:
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(org_isolation, "_base_clips_dir", str(base))


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setattr(gpu_sandbox, "_WORKER_SCRIPT", _FAKE_WORKER)
    pool = gpu_sandbox.GPUSandbox()
    gpu_sandbox.set_pool(pool)
    yield pool
    pool.close()
    gpu_sandbox.set_pool(None)


@pytest.fixture
def events(monkeypatch):
    manager = MagicMock()
    monkeypatch.setattr(worker, "manager", manager)
    return manager


def _submit(queue: InMemoryJobState, clip_name: str = "shot", **params) -> GPUJob:
    assert queue.submit(GPUJob(job_type=JobType.INFERENCE, clip_name=clip_name, params=params))
    return queue.claim_job("local")


def _run(queue: InMemoryJobState, job: GPUJob, clips_dir: Path) -> None:
    worker._run_job(CorridorKeyService(), job, queue, str(clips_dir))


def _statuses(events) -> list[str]:
    return [c.args[1] for c in events.send_job_status.call_args_list]


def _worker_pid(clip: Path) -> int:
    return int((clip / "Output" / "Comp" / "00000.exr").read_bytes())


# --- Environment ---


def test_worker_environment_is_an_allowlist(monkeypatch, tmp_path):
    monkeypatch.setenv("CUDA_DEVICE_ORDER", "PCI_BUS_ID")
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "all")
    monkeypatch.setenv("CORRIDORKEY_DEVICE", "cuda")
    monkeypatch.setenv("SOMETHING_ELSE", "1")
    env = gpu_sandbox.child_env(str(tmp_path), "1")
    assert not set(_SECRETS) & set(env)
    assert not any(value.startswith("secret-") for value in env.values())
    assert "SOMETHING_ELSE" not in env
    assert env["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    assert env["NVIDIA_VISIBLE_DEVICES"] == "all"
    assert env["CORRIDORKEY_DEVICE"] == "cuda"
    assert env["CUDA_VISIBLE_DEVICES"] == "1"
    assert env["HOME"] == env["CK_TEMP_DIR"] == str(tmp_path)
    assert env["HF_HOME"].startswith(str(tmp_path))


def test_each_gpu_gets_its_own_device(monkeypatch):
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    assert gpu_sandbox.gpu_ids(1) == [None]
    assert gpu_sandbox.gpu_ids(2) == ["0", "1"]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,3")
    assert gpu_sandbox.gpu_ids(2) == ["2", "3"]


# --- What gets confined to what ---


def test_policy_reaches_only_the_scope_and_runtime(tmp_path):
    org = tmp_path / "org-a"
    org.mkdir()
    policy = gpu_sandbox.build_policy(str(org), str(tmp_path / "scratch"))
    assert os.path.realpath(org) in policy["write"]
    assert policy["links"] == [os.path.realpath(tmp_path / "scratch")]
    reachable = policy["read"] + policy["write"]
    for hidden in (_REPO, _REPO / "web", _REPO / "deploy", tmp_path, "/", "/etc", "/proc", "/opt"):
        assert os.path.realpath(hidden) not in reachable
    assert str(_REPO / "backend") in policy["read"]
    assert str(_REPO / "weights" / "corridorkey_v2.safetensors") in policy["read"]


def test_confinement_is_applied_with_the_policy(monkeypatch):
    calls = {}
    monkeypatch.setattr(gpu_sandbox_worker.resource, "setrlimit", lambda *a: None)
    monkeypatch.setattr(gpu_sandbox_worker, "prefer_oom_kill", lambda: None)
    monkeypatch.setattr(media_confine, "restrict_filesystem", lambda **kw: calls.update(fs=kw) or True)
    monkeypatch.setattr(media_confine, "block_syscalls", lambda **kw: calls.update(syscalls=kw))
    policy = {"read": ["/r"], "write": ["/w"], "execute": ["/x"], "links": ["/s"]}
    assert gpu_sandbox_worker.confine(policy) == {"landlock": True, "seccomp": True}
    assert calls["fs"] == policy
    assert calls["syscalls"] == {"allow_exec": True, "allow_processes": True, "allow_unix_sockets": True}


@pytest.mark.parametrize(
    ("setting", "per_org"),
    [(None, False), ("", False), ("clip", False), ("organization", False), ("org", True), (" ORG ", True)],
)
def test_scope_is_the_clip_unless_set_to_org(monkeypatch, tmp_path, setting, per_org):
    _sign_in_on(monkeypatch, tmp_path)
    if setting is not None:
        monkeypatch.setenv("CK_LOCAL_GPU_SCOPE", setting)
    clip = _clip(tmp_path / "org-a")
    expected = tmp_path / "org-a" if per_org else clip
    assert gpu_sandbox.job_scope(str(clip), str(tmp_path / "org-a")) == os.path.realpath(expected)
    # No organization: the base directory would expose every tenant.
    assert gpu_sandbox.job_scope(str(clip), str(tmp_path)) == os.path.realpath(clip)
    with pytest.raises(CorridorKeyError):
        gpu_sandbox.job_scope(str(clip), str(tmp_path / "org-b"))


# --- Input validation ---


def _entry(root: Path, asset_type: str = "sequence", path: Path | None = None):
    asset = SimpleNamespace(asset_type=asset_type, path=str(path or root / "Frames"))
    return SimpleNamespace(root_path=str(root), input_asset=asset)


@pytest.mark.parametrize(
    "content",
    [
        b"not a png",
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + struct.pack(">II", 60000, 60000) + bytes(9),
    ],
    ids=["mislabelled", "oversized"],
)
def test_bad_frames_and_hints_are_rejected(tmp_path, content):
    clip = _clip(tmp_path)
    hint = {"inference_params": {"alpha_hint": {"enabled": True}}}
    gpu_sandbox_worker.validate_inputs(_entry(clip), hint)
    (clip / "AlphaHint").mkdir()
    (clip / "AlphaHint" / "00000.png").write_bytes(content)
    with pytest.raises(InvalidMedia):
        gpu_sandbox_worker.validate_inputs(_entry(clip), hint)
    (clip / "Frames" / "frame_000001.png").write_bytes(content)
    with pytest.raises(InvalidMedia):
        gpu_sandbox_worker.validate_inputs(_entry(clip), {})


def test_mislabelled_video_is_rejected_and_not_counted(tmp_path):
    video = tmp_path / "a.mp4"
    video.write_bytes(b"#EXTM3U\nhttp://example.invalid/x.ts\n")
    assert gpu_sandbox_worker.count_video_frames(str(video)) == 0
    with pytest.raises(InvalidMedia):
        gpu_sandbox_worker.validate_inputs(_entry(tmp_path, "video", video), {})


def test_output_folder_must_stay_in_the_clip(tmp_path):
    clip = _clip(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (clip / "Output").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(CorridorKeyError):
        gpu_sandbox_worker.check_output_paths(str(clip))


# --- Jobs through a real worker process ---


@linux_only
def test_callbacks_fire_and_the_worker_is_reused_within_a_scope(pool, events, tmp_path):
    first, second = _clip(tmp_path / "org-a", "one"), _clip(tmp_path / "org-a", "two")
    queue = InMemoryJobState()
    job = _submit(queue, "one")
    _run(queue, job, tmp_path / "org-a")

    assert job.status == JobStatus.COMPLETED
    assert _statuses(events) == ["running", "completed"]
    assert (job.current_frame, job.total_frames, job.phase) == (20, 20, "first_pass")
    assert events.send_job_progress.call_args.args[1:4] == ("one", 20, 20)
    assert events.send_vram_update.call_args.args[0]["name"] == "fake"
    assert events.send_clip_state_changed.call_args.args == ("one", "COMPLETE")

    _run(queue, _submit(queue, "two"), tmp_path / "org-a")
    assert _worker_pid(first) == _worker_pid(second)

    other = _clip(tmp_path / "org-b", "three")
    _run(queue, _submit(queue, "three"), tmp_path / "org-b")
    assert _worker_pid(other) != _worker_pid(first)
    with pytest.raises(ProcessLookupError):
        os.kill(_worker_pid(first), 0)


@linux_only
@pytest.mark.parametrize("setting", ["clip", "org"])
def test_with_sign_in_on_the_worker_is_reused_for_the_same_clip(pool, events, monkeypatch, tmp_path, setting):
    _sign_in_on(monkeypatch, tmp_path)
    monkeypatch.setenv("CK_LOCAL_GPU_SCOPE", setting)
    org = tmp_path / "org-a"
    _clip(org, "one"), _clip(org, "two")
    queue = InMemoryJobState()

    def run(name: str) -> int:
        job = _submit(queue, name)
        _run(queue, job, org)
        assert job.status == JobStatus.COMPLETED, job.error_message
        return _worker_pid(org / name)

    pid = run("one")
    assert run("one") == pid
    other = run("two")
    assert (other == pid) == (setting == "org")
    assert _alive(pid) == (setting == "org")


@linux_only
@needs_landlock
@pytest.mark.parametrize(("setting", "outcome"), [("clip", "PermissionError"), ("org", "allowed")])
def test_another_clip_of_the_organization_is_out_of_reach(pool, events, monkeypatch, tmp_path, setting, outcome):
    _sign_in_on(monkeypatch, tmp_path)
    monkeypatch.setenv("CK_LOCAL_GPU_SCOPE", setting)
    org = tmp_path / "org-a"
    clip = _clip(org)
    sibling = _clip(org, "other") / "Frames" / "frame_000000.png"
    nowhere = str(tmp_path / "nowhere")
    targets = dict.fromkeys(("other_org", "app_secret", "outside", "unix_socket"), nowhere)
    queue = InMemoryJobState()
    job = _submit(queue, fake="probe", targets={**targets, "sibling": str(sibling)})
    _run(queue, job, org)
    assert job.status == JobStatus.COMPLETED, job.error_message
    seen = json.loads((clip / "probe.json").read_text())
    assert (seen["read_sibling"], seen["write_sibling"], seen["write_clip"]) == (outcome, outcome, "allowed")


@linux_only
def test_a_recreated_clip_gets_a_new_worker(pool, events, monkeypatch, tmp_path, caplog):
    _sign_in_on(monkeypatch, tmp_path)
    org = tmp_path / "org-a"
    clip = _clip(org)
    queue = InMemoryJobState()
    with caplog.at_level("INFO", logger="web.api.gpu_sandbox"):
        _run(queue, _submit(queue), org)
        first = _worker_pid(clip)
        shutil.rmtree(clip)
        _clip(org)
        job = _submit(queue)
        _run(queue, job, org)
    assert job.status == JobStatus.COMPLETED, job.error_message
    assert _worker_pid(clip) != first
    logged = [r.getMessage() for r in caplog.records if r.name == "web.api.gpu_sandbox"]
    assert any(line.startswith("Started a GPU worker; ready in ") for line in logged)
    assert any(line.startswith("Replaced the GPU worker (the folder was recreated); ready in ") for line in logged)
    assert not any("shot" in line or "org-a" in line for line in logged)


@linux_only
def test_closing_a_worker_ends_every_process_it_started(pool, events, tmp_path):
    clip = _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="leave_child")
    _run(queue, job, tmp_path)
    assert job.status == JobStatus.COMPLETED, job.error_message
    child = int((clip / "child.pid").read_text())
    assert _alive(child)
    gpu_sandbox.unload()
    try:
        _wait_for(lambda: not _alive(child), 5)
    finally:
        if _alive(child):
            os.kill(child, signal.SIGKILL)


@linux_only
@needs_landlock
def test_a_running_worker_holds_no_secrets_and_cannot_reach_out(pool, events, tmp_path, tmp_path_factory):
    clip = _clip(tmp_path / "org-a")
    other = tmp_path / "org-b" / "private.bin"
    other.parent.mkdir()
    other.write_bytes(b"x")
    sock_path = tmp_path_factory.mktemp("s") / "h.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock_path))
    listener.listen(1)
    targets = {
        "other_org": str(other),
        "app_secret": str(_REPO / "pyproject.toml"),
        "outside": str(tmp_path / "outside.bin"),
        "unix_socket": str(sock_path),
    }
    try:
        queue = InMemoryJobState()
        job = _submit(queue, fake="probe", targets=targets)
        _run(queue, job, tmp_path / "org-a")
    finally:
        listener.close()

    assert job.status == JobStatus.COMPLETED, job.error_message
    assert len(events.send_job_warning.call_args.args[1]) == 2000  # worker text is bounded
    seen = json.loads((clip / "probe.json").read_text())
    assert not set(_SECRETS) & set(seen.pop("env"))
    assert seen.pop("write_clip") == "allowed"
    assert seen.pop("unix_stream_pair") == "allowed"
    assert seen == dict.fromkeys(seen, "PermissionError")
    environ = Path(f"/proc/{pool._slots[0].worker.proc.pid}/environ").read_bytes()
    assert b"secret-" not in environ
    assert (clip / "ok.bin").exists()


@linux_only
def test_cancel_reaches_the_worker(pool, events, tmp_path):
    _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="wait")
    thread = threading.Thread(target=_run, args=(queue, job, tmp_path))
    thread.start()
    deadline = time.monotonic() + 60
    while not events.send_job_progress.called and time.monotonic() < deadline:
        time.sleep(0.02)
    assert worker.cancel_local_job(job.id)
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert job.status == JobStatus.CANCELLED
    assert _statuses(events) == ["running", "cancelled"]


@linux_only
@pytest.mark.parametrize(
    ("mode", "message"),
    [("oom", "GPU ran out of memory"), ("crash", "Internal processing error")],
)
def test_failures_fail_the_job_and_replace_the_worker(pool, events, tmp_path, mode, message):
    _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake=mode)
    _run(queue, job, tmp_path)
    assert job.status == JobStatus.FAILED
    assert events.send_job_status.call_args.kwargs["error"].startswith(message)
    assert pool._slots[0].worker is None and not pool._slots[0].busy

    again = _submit(queue)
    _run(queue, again, tmp_path)
    assert again.status == JobStatus.COMPLETED


@linux_only
def test_a_repeated_done_does_not_complete_the_next_job(pool, events, tmp_path):
    _clip(tmp_path)
    queue = InMemoryJobState()
    _run(queue, _submit(queue, fake="twice"), tmp_path)
    process = pool._slots[0].worker.proc
    time.sleep(1)  # the second "done" is now waiting in the pipe
    job = _submit(queue, fake="oom")
    _run(queue, job, tmp_path)
    assert process.poll() is not None  # the same worker took the job, and its failure replaced it
    assert job.status == JobStatus.FAILED


@linux_only
def test_invalid_input_fails_the_job_without_naming_files(pool, events, tmp_path):
    clip = _clip(tmp_path)
    (clip / "Frames" / "frame_000000.png").write_bytes(b"not a png")
    queue = InMemoryJobState()
    job = _submit(queue)
    _run(queue, job, tmp_path)
    assert job.status == JobStatus.FAILED
    error = events.send_job_status.call_args.kwargs["error"]
    assert error == "Invalid input media: File content does not match its extension"
    assert not (clip / "Output" / "Comp" / "00000.exr").exists()


@linux_only
def test_unload_stops_the_idle_worker(pool, events, tmp_path):
    _clip(tmp_path)
    queue = InMemoryJobState()
    _run(queue, _submit(queue), tmp_path)
    process = pool._slots[0].worker.proc
    gpu_sandbox.unload()
    assert process.poll() is not None
    assert pool._slots[0].worker is None


# --- Worker logs ---


def _worker_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "web.api.gpu_sandbox.worker"]


@linux_only
def test_worker_output_reaches_the_api_log_and_never_stalls_the_job(pool, events, tmp_path, caplog):
    _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="noisy")
    with caplog.at_level("INFO"):
        thread = _start(queue, job, tmp_path)
        thread.join(timeout=60)
        assert not thread.is_alive()
        gpu_sandbox.unload()
    assert job.status == JobStatus.COMPLETED, job.error_message
    lines = _worker_lines(caplog)
    assert "[gpu-worker 0] hello from the worker" in lines
    assert len(lines) < 1000  # 100000 were written
    assert any("suppressed" in line for line in lines)


def _forwarded(caplog, data: bytes) -> list[str]:
    read, write = os.pipe()
    thread = threading.Thread(target=gpu_sandbox._forward_log, args=(os.fdopen(read, "rb", 0), "0"))
    with caplog.at_level("INFO"):
        thread.start()
        with os.fdopen(write, "wb") as stream:
            stream.write(data)
        thread.join(timeout=10)
    return [line.removeprefix("[gpu-worker 0] ") for line in _worker_lines(caplog)]


def test_worker_log_lines_are_cleaned(caplog):
    data = (
        b"\x1b[31mred\x1b[0m \x1b]0;title\x07a\tb\x00\x08\xe2\x80\xa8c\r\n"
        b" 10%|#\r 99%|##\r100%|###\n"
        b"\n" + b"y" * 100_000 + b"\n" + b"bad \xff\nlast"
    )
    assert _forwarded(caplog, data) == ["red a bc", "100%|###", "y" * 2000, "bad \ufffd", "last"]


def test_worker_log_lines_are_limited_per_second(caplog, monkeypatch):
    monkeypatch.setattr(gpu_sandbox.time, "monotonic", lambda: 100.0)
    lines = _forwarded(caplog, b"x\n" * 60)
    assert lines == ["x"] * 50 + ["suppressed 10 log lines"]


# --- VRAM without nvidia-smi ---


@linux_only
def test_vram_comes_from_the_worker_when_nvidia_smi_is_missing(pool, events, tmp_path, monkeypatch):
    service = MagicMock()
    service.get_vram_info.return_value = {}
    monkeypatch.setattr(system, "get_service", lambda: service)
    monkeypatch.setattr(system, "_nvidia_smi_vram", lambda: None)
    assert not system.get_vram().available
    _clip(tmp_path)
    queue = InMemoryJobState()
    _run(queue, _submit(queue), tmp_path)
    info = system.get_vram()
    assert (info.available, info.total, info.free, info.name) == (True, 8.0, 6.0, "fake")
    gpu_sandbox.unload()
    assert not system.get_vram().available


def test_impossible_vram_values_are_dropped():
    info = gpu_sandbox._vram({"total": float("nan"), "free": float("inf"), "reserved": 10**400, "allocated": -1})
    assert info == {"name": ""}


# --- Time, cancel and memory limits ---


def _start(queue: InMemoryJobState, job: GPUJob, clips_dir: Path) -> threading.Thread:
    thread = threading.Thread(target=_run, args=(queue, job, clips_dir), daemon=True)
    thread.start()
    return thread


def _wait_for(condition, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def _held_pids(clip: Path) -> list[int]:
    """The worker's and its child's pid, once the fake engine is stuck."""
    path = clip / "pids.json"
    _wait_for(lambda: path.exists() and path.read_text().endswith("]"))
    return json.loads(path.read_text())


def _assert_stopped_and_replaced(pool, queue, clips_dir: Path, pids: list[int]) -> None:
    assert pool._slots[0].worker is None and not pool._slots[0].busy
    _wait_for(lambda: not any(map(_alive, pids)), 5)
    again = _submit(queue)
    _run(queue, again, clips_dir)
    assert again.status == JobStatus.COMPLETED, again.error_message
    assert _worker_pid(clips_dir / "shot") not in pids


@linux_only
def test_cancel_kills_a_worker_that_ignores_it(pool, events, tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_sandbox, "_CANCEL_GRACE", 1.0)
    clip = _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="hang")
    thread = _start(queue, job, tmp_path)
    pids = _held_pids(clip)
    for pid in pids:  # the worker, and the child that inherits it
        assert Path(f"/proc/{pid}/oom_score_adj").read_text().strip() == "1000"
    assert worker.cancel_local_job(job.id)
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert job.status == JobStatus.CANCELLED
    assert _statuses(events) == ["running", "cancelled"]
    _assert_stopped_and_replaced(pool, queue, tmp_path, pids)


@linux_only
def test_a_job_over_its_time_limit_is_stopped(pool, events, tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_sandbox, "_JOB_BASE_SECONDS", 2)
    monkeypatch.setenv("CK_LOCAL_GPU_SECONDS_PER_FRAME", "1")
    clip = _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="hang")
    thread = _start(queue, job, tmp_path)
    pids = _held_pids(clip)
    thread.join(timeout=50)
    assert not thread.is_alive()
    assert job.status == JobStatus.FAILED
    assert events.send_job_status.call_args.kwargs["error"] == "Processing took too long and was stopped."
    monkeypatch.setattr(gpu_sandbox, "_JOB_BASE_SECONDS", 1800)
    _assert_stopped_and_replaced(pool, queue, tmp_path, pids)


@linux_only
@pytest.mark.parametrize(("own_mb", "child_mb"), [(400, 0), (0, 400), (250, 250)], ids=["own", "child", "both"])
def test_a_worker_over_the_memory_limit_is_stopped(pool, events, tmp_path, monkeypatch, own_mb, child_mb):
    clip = _clip(tmp_path)
    queue = InMemoryJobState()
    _run(queue, _submit(queue), tmp_path)
    idle = gpu_sandbox.group_usage(pool._slots[0].worker.proc.pid)[0]
    monkeypatch.setenv("CK_LOCAL_GPU_MEMORY_MB", str((idle >> 20) + 350))
    job = _submit(queue, fake="hang", own_mb=own_mb, child_mb=child_mb)
    thread = _start(queue, job, tmp_path)
    pids = _held_pids(clip)
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert job.status == JobStatus.FAILED
    assert events.send_job_status.call_args.kwargs["error"] == "Processing used too much memory and was stopped."
    _assert_stopped_and_replaced(pool, queue, tmp_path, pids)


@linux_only
def test_the_slot_is_released_when_closing_the_worker_fails(pool, events, tmp_path, monkeypatch, caplog):
    close = gpu_sandbox._Worker.close

    def stuck(self):
        close(self)
        raise subprocess.TimeoutExpired("gpu worker", 30)

    _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="oom")
    with monkeypatch.context() as patch:
        patch.setattr(gpu_sandbox._Worker, "close", stuck)
        thread = _start(queue, job, tmp_path)
        thread.join(timeout=50)
    assert job.status == JobStatus.FAILED
    assert events.send_job_status.call_args.kwargs["error"].startswith("GPU ran out of memory")
    assert pool._slots[0].worker is None and not pool._slots[0].busy
    assert "Could not stop GPU worker" in caplog.text
    again = _submit(queue)
    _run(queue, again, tmp_path)
    assert again.status == JobStatus.COMPLETED


@linux_only
def test_cancel_ends_a_job_whose_worker_filled_the_request_pipe(pool, events, tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_sandbox, "_SEND_TIMEOUT", 0.5)
    monkeypatch.setattr(gpu_sandbox, "_CANCEL_GRACE", 0.5)
    clip = _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="jam_hang")
    thread = _start(queue, job, tmp_path)
    pids = _held_pids(clip)
    assert worker.cancel_local_job(job.id)
    thread.join(timeout=10)
    stuck = thread.is_alive()
    if stuck:
        os.killpg(pids[0], signal.SIGKILL)
    assert not stuck
    assert job.status == JobStatus.CANCELLED
    _assert_stopped_and_replaced(pool, queue, tmp_path, pids)


@linux_only
def test_a_warm_worker_that_takes_no_requests_is_replaced(pool, events, tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_sandbox, "_SEND_TIMEOUT", 0.5)
    clip = _clip(tmp_path)
    queue = InMemoryJobState()
    _run(queue, _submit(queue, fake="jam"), tmp_path)
    jammed = _worker_pid(clip)
    assert pool._slots[0].worker.proc.pid == jammed

    job = _submit(queue)
    thread = _start(queue, job, tmp_path)
    thread.join(timeout=30)
    stuck = thread.is_alive()
    if stuck:
        os.killpg(jammed, signal.SIGKILL)
    assert not stuck
    assert job.status == JobStatus.COMPLETED, job.error_message
    assert _worker_pid(clip) != jammed


@linux_only
def test_a_large_request_gets_through(pool, events, tmp_path):
    _clip(tmp_path)
    queue = InMemoryJobState()
    for _ in range(2):  # a new worker, then a warm one
        job = _submit(queue, padding="x" * (4 << 20))
        _run(queue, job, tmp_path)
        assert job.status == JobStatus.COMPLETED, job.error_message


@linux_only
@pytest.mark.parametrize("ending", ["worker dies", "time limit"])
def test_a_cancelled_job_that_ends_in_the_grace_period_is_cancelled(pool, events, tmp_path, monkeypatch, ending):
    dies = ending == "worker dies"
    if not dies:
        monkeypatch.setattr(gpu_sandbox, "_JOB_BASE_SECONDS", 2)
        monkeypatch.setenv("CK_LOCAL_GPU_SECONDS_PER_FRAME", "1")
    _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="die_after_cancel" if dies else "hang")
    thread = _start(queue, job, tmp_path)
    _wait_for(lambda: events.send_job_progress.called)
    assert worker.cancel_local_job(job.id)
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert job.status == JobStatus.CANCELLED
    assert _statuses(events) == ["running", "cancelled"]


@linux_only
def test_a_worker_that_lowers_its_oom_score_is_stopped(pool, events, tmp_path):
    # Anyone may lower the score as far as the value this process started with.
    score = int(Path("/proc/self/oom_score_adj").read_text())
    if score >= 1000:
        pytest.skip("already the first choice of the OOM killer")
    clip = _clip(tmp_path)
    queue = InMemoryJobState()
    job = _submit(queue, fake="lower_oom", score=score)
    thread = _start(queue, job, tmp_path)
    # It can be stopped before it has started holding, so wait for the end only.
    thread.join(timeout=60)
    stopped = not thread.is_alive()
    if not stopped:
        os.killpg(_held_pids(clip)[0], signal.SIGKILL)
    assert stopped
    assert job.status == JobStatus.FAILED
    assert events.send_job_status.call_args.kwargs["error"] == "Processing changed a safety setting and was stopped."


def test_a_flood_of_messages_does_not_postpone_the_limits(monkeypatch):
    monkeypatch.setattr(gpu_sandbox, "group_usage", lambda pgid: (0, 1000))
    flood = SimpleNamespace(
        proc=SimpleNamespace(pid=0),
        prefers_oom_kill=True,
        receive=lambda timeout: [{"type": "warning", "message": "x"}] * 5000,
    )
    job = SimpleNamespace(id="j", clip_name="shot", is_cancelled=False)
    started = time.monotonic()
    with pytest.raises(CorridorKeyError, match="took too long"):
        gpu_sandbox.GPUSandbox()._follow(flood, job, 0.2, None, None, lambda message: time.sleep(0.001), None)
    assert time.monotonic() - started < 2


def test_a_waiting_job_starts_when_a_slot_is_released():
    pool = gpu_sandbox.GPUSandbox()
    slot = pool._acquire("a")
    got = []
    thread = threading.Thread(target=lambda: got.append(pool._acquire("b")), daemon=True)
    thread.start()
    thread.join(timeout=0.2)
    assert not got
    pool._release(slot, keep=False)
    thread.join(timeout=2)
    assert got == [slot]


def _spawn(code: str) -> subprocess.Popen:
    """A process in its own group that runs ``code``, then waits to be killed."""
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", f"import mmap, time\n{code}\nprint(flush=True)\ntime.sleep(60)"],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    proc.stdout.readline()
    return proc


def _kill(*procs: subprocess.Popen) -> None:
    for proc in procs:
        proc.kill()
        proc.wait()
        proc.stdout.close()


@linux_only
def test_shared_memory_counts():
    proc = _spawn("data = mmap.mmap(-1, 200 << 20)\ndata.write(bytes(200 << 20))")
    try:
        assert gpu_sandbox.group_usage(proc.pid)[0] >= 200 << 20
    finally:
        _kill(proc)


@linux_only
def test_an_unrelated_process_does_not_count():
    small, big = _spawn(""), _spawn("data = b'x' * (200 << 20)")
    try:
        assert gpu_sandbox.group_usage(small.pid)[0] < 100 << 20
    finally:
        _kill(small, big)


def test_swapped_memory_counts(monkeypatch):
    files = {
        "/proc/7/stat": "7 (a worker) S 1 7 7",
        "/proc/7/status": "RssAnon:\t 1 kB\nRssFile:\t 900 kB\nRssShmem:\t 2 kB\nVmSwap:\t 4 kB\n",
        "/proc/7/oom_score_adj": "1000\n",
    }
    monkeypatch.setattr(gpu_sandbox.os, "listdir", lambda path: ["7", "self"])
    monkeypatch.setattr(gpu_sandbox, "_read_text", files.__getitem__)
    assert gpu_sandbox.group_usage(7) == (7 * 1024, 1000)


def test_time_limit_grows_with_the_frame_count(monkeypatch):
    def seconds(frames):
        return gpu_sandbox.job_seconds(SimpleNamespace(input_asset=SimpleNamespace(frame_count=frames)))

    assert seconds(100) == 1800 + 30 * 100
    assert seconds(10**12) == 86400
    assert seconds(-(10**17)) == 1800
    assert gpu_sandbox.job_seconds(SimpleNamespace(input_asset=None)) == 1800
    monkeypatch.setenv("CK_LOCAL_GPU_SECONDS_PER_FRAME", "2.5")
    assert seconds(100) == 2050
    monkeypatch.setenv("CK_LOCAL_GPU_SECONDS_PER_FRAME", "nonsense")
    assert seconds(100) == 4800
    monkeypatch.setenv("CK_LOCAL_GPU_SECONDS_PER_FRAME", "0")
    assert seconds(100) is None


@pytest.mark.parametrize(("cgroup", "expected"), [("max\n", 12), ("8589934592\n", 6), (None, 12)])
def test_memory_limit_defaults_to_three_quarters(monkeypatch, cgroup, expected):
    def read(path):
        if path == "/proc/meminfo":
            return "MemTotal:       16777216 kB\n"
        if cgroup is None:
            raise FileNotFoundError(path)
        return cgroup

    monkeypatch.setattr(gpu_sandbox, "_read_text", read)
    assert gpu_sandbox.memory_limit() == expected * 1024**3
    monkeypatch.setenv("CK_LOCAL_GPU_MEMORY_MB", "0")
    assert gpu_sandbox.memory_limit() == expected * 1024**3
    monkeypatch.setenv("CK_LOCAL_GPU_MEMORY_MB", "2048")
    assert gpu_sandbox.memory_limit() == 2 * 1024**3
    assert gpu_sandbox.memory_limit(2) == 2 * 1024**3
    monkeypatch.delenv("CK_LOCAL_GPU_MEMORY_MB")
    assert gpu_sandbox.memory_limit(2) == expected * 1024**3 // 2


def test_memory_limit_reads_a_cgroup_v1_limit(monkeypatch):
    files = {
        "/proc/meminfo": "MemTotal:       16777216 kB\n",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes": "8589934592\n",
    }

    def read(path):
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    monkeypatch.setattr(gpu_sandbox, "_read_text", read)
    assert gpu_sandbox.memory_limit() == 6 * 1024**3


# --- Opting out ---


def test_off_switch_runs_in_process_and_says_so(monkeypatch, events, tmp_path, caplog):
    monkeypatch.setenv("CK_LOCAL_GPU_SANDBOX", "off")
    monkeypatch.setattr(gpu_sandbox, "_warned", set())
    monkeypatch.setattr(gpu_sandbox, "get_pool", lambda: pytest.fail("sandbox used"))
    _clip(tmp_path)
    service = MagicMock(wraps=CorridorKeyService())
    service.run_inference = MagicMock()
    queue = InMemoryJobState()
    job = _submit(queue)
    worker._run_job(service, job, queue, str(tmp_path))
    assert job.status == JobStatus.COMPLETED
    service.run_inference.assert_called_once()
    assert "CK_LOCAL_GPU_SANDBOX=off" in caplog.text
