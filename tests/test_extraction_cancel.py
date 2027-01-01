"""Cancelling a frame extraction job ends it as cancelled and leaves the clip unextracted."""

from __future__ import annotations

import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from backend.clip_state import ClipEntry, ClipState
from backend.errors import JobCancelledError
from backend.job_queue import GPUJob, GPUJobQueue, JobType
from web.api import worker


@pytest.mark.parametrize("frame_count", [240, 0])
def test_cancel_during_extraction(tmp_path, monkeypatch, frame_count):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is not installed")
    root = tmp_path / "shot"
    (root / "Source").mkdir(parents=True)
    source = ["-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=24:d=10"]
    video = str(root / "Source" / "v.mp4")
    subprocess.run(
        [ffmpeg, "-loglevel", "error", *source, "-c:v", "libx264", "-preset", "ultrafast", video], check=True
    )
    calls = []
    manager = SimpleNamespace(
        send_job_progress=lambda *a, **k: None,
        send_clip_state_changed=lambda *a, **k: calls.append(a),
    )
    monkeypatch.setattr(worker, "manager", manager)
    # Without a frame count ffmpeg progress is never reported, so cancel cannot depend on it.
    monkeypatch.setattr(worker.media_sandbox, "probe_video", lambda _path: {"frame_count": frame_count})
    monkeypatch.setattr("backend.ffmpeg_tools.probe_video", lambda *_a, **_k: {"frame_count": frame_count})
    monkeypatch.setattr(worker.media_sandbox, "validate_video", lambda _path: "mov")

    queue = GPUJobQueue()
    job = GPUJob(job_type=JobType.VIDEO_EXTRACT, clip_name="shot")
    queue.submit(job)
    queue.start_job(job)
    clip = ClipEntry(name="shot", root_path=str(root))
    clip.find_assets()

    started = threading.Event()
    popen = subprocess.Popen

    def start(*args, **kwargs):
        proc = popen(*args, **kwargs)
        started.set()
        return proc

    monkeypatch.setattr("backend.ffmpeg_tools.subprocess.Popen", start)
    threading.Thread(target=lambda: (started.wait(10), queue.cancel_job(job)), daemon=True).start()

    with pytest.raises(JobCancelledError):
        worker._execute_extraction(job, clip, str(tmp_path))
    assert calls == []
    assert sorted(p.name for p in root.iterdir()) == ["Source"]
    clip.find_assets()
    assert clip.state is ClipState.EXTRACTING
