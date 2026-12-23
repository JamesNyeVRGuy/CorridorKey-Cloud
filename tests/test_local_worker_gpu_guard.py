"""Tests for local worker GPU capability guard (CKC-50)."""

from __future__ import annotations

import logging
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from backend.job_queue import GPUJob, JobType
from web.api import worker
from web.api.routes import system as system_routes


@pytest.fixture(autouse=True)
def _reset_worker_state(monkeypatch):
    monkeypatch.setattr(worker, "_local_gpu_enabled", True)
    monkeypatch.setattr(worker, "_vram_limit_gb", 0.0)
    monkeypatch.setattr(worker, "_local_claim_delay", 0.0)
    monkeypatch.setattr(worker, "_running_gpu_count", 0)
    monkeypatch.setattr(worker, "_capability_cache", None)
    monkeypatch.setattr(worker, "_logged_gpu_unavailable_reason", None)
    monkeypatch.delenv("CK_WEIGHTS_DIR", raising=False)
    monkeypatch.delenv("CK_VMS_DIR", raising=False)


class _CountingStopEvent:
    """Stop event that allows a fixed number of wait() calls before stopping."""

    def __init__(self, max_waits: int):
        self.max_waits = max_waits
        self.waits = 0
        self._stopped = False

    def is_set(self) -> bool:
        return self._stopped

    def set(self) -> None:
        self._stopped = True

    def wait(self, timeout: float = 0) -> bool:
        self.waits += 1
        if self.waits >= self.max_waits:
            self._stopped = True
        return self._stopped


class _FakeQueue:
    """Minimal job queue double matching worker_loop's usage."""

    def __init__(self, jobs: list[GPUJob]):
        self.pending = list(jobs)
        self.claimed: list[tuple[str, GPUJob]] = []
        self.claim_calls: list[tuple[str, list[str] | None]] = []

    def claim_job(self, worker_id: str, accepted_types=None):
        self.claim_calls.append((worker_id, list(accepted_types) if accepted_types is not None else None))
        for idx, job in enumerate(self.pending):
            if accepted_types is None or job.job_type.value in accepted_types:
                self.pending.pop(idx)
                self.claimed.append((worker_id, job))
                return job
        return None

    def next_job(self):
        return self.pending[0] if self.pending else None


def _fake_torch(cuda_available: bool) -> types.ModuleType:
    mod = types.ModuleType("torch")
    cuda = types.SimpleNamespace(
        is_available=lambda: cuda_available,
        device_count=lambda: 1 if cuda_available else 0,
    )
    mod.cuda = cuda
    return mod


def _populate_runtime_assets(root: Path) -> None:
    """Create minimal files/dirs expected by backend.v2_engine.build_runtime_paths()."""
    from backend.v2_engine import build_runtime_paths

    paths = build_runtime_paths()
    for path in (paths.weights, paths.foundation_stats, paths.rvm_ckpt, paths.moge_checkpoint):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"ok")
    paths.cradio_dir.mkdir(parents=True, exist_ok=True)


def _run_loop(monkeypatch, queue: _FakeQueue, max_waits: int = 3) -> list[GPUJob]:
    ran: list[GPUJob] = []

    def _fake_run_job(service, job, q, clips_dir):
        ran.append(job)

    monkeypatch.setattr(worker, "_run_job", _fake_run_job)
    stop_event = _CountingStopEvent(max_waits=max_waits)
    worker.worker_loop(MagicMock(), queue, "/tmp/clips", stop_event, max_gpu_workers=1, max_cpu_workers=1)
    return ran


def test_no_torch_does_not_claim_gpu_job(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", None)
    queue = _FakeQueue([GPUJob(job_type=JobType.INFERENCE, clip_name="clip_a")])

    ran = _run_loop(monkeypatch, queue, max_waits=3)

    assert ran == []
    assert queue.claimed == []
    capable, reason = worker.local_gpu_capable()
    assert capable is False
    assert reason is not None
    assert "PyTorch" in reason


def test_cuda_unavailable_does_not_claim_gpu_job(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(cuda_available=False))
    queue = _FakeQueue([GPUJob(job_type=JobType.INFERENCE, clip_name="clip_a")])

    ran = _run_loop(monkeypatch, queue, max_waits=3)

    assert ran == []
    assert queue.claimed == []
    capable, reason = worker.local_gpu_capable()
    assert capable is False
    assert reason == "CUDA is not available"


def test_assets_missing_does_not_claim_gpu_job(monkeypatch, tmp_path):
    # Ensure backend.v2_engine is loaded against real torch (if installed) before patching.
    import backend.v2_engine  # noqa: F401

    monkeypatch.setenv("CK_WEIGHTS_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(cuda_available=True))
    queue = _FakeQueue([GPUJob(job_type=JobType.INFERENCE, clip_name="clip_a")])

    ran = _run_loop(monkeypatch, queue, max_waits=3)

    assert ran == []
    assert queue.claimed == []
    capable, reason = worker.local_gpu_capable()
    assert capable is False
    assert reason is not None
    assert "missing runtime asset(s)" in reason
    assert str(tmp_path) in reason


def test_all_present_claims_gpu_job(monkeypatch, tmp_path):
    import backend.v2_engine  # noqa: F401

    monkeypatch.setenv("CK_WEIGHTS_DIR", str(tmp_path))
    _populate_runtime_assets(tmp_path)
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(cuda_available=True))
    monkeypatch.setattr(worker, "_vram_limit_gb", 4.0)
    monkeypatch.setattr(worker, "_get_free_vram_gb", lambda: 8.0)

    job = GPUJob(job_type=JobType.INFERENCE, clip_name="clip_ok")
    queue = _FakeQueue([job])

    ran = _run_loop(monkeypatch, queue, max_waits=1)

    assert [j.clip_name for j in ran] == ["clip_ok"]
    assert worker.local_gpu_capable() == (True, None)


def test_vram_limit_zero_with_capable_gpu_still_claims(monkeypatch, tmp_path):
    import backend.v2_engine  # noqa: F401

    monkeypatch.setenv("CK_WEIGHTS_DIR", str(tmp_path))
    _populate_runtime_assets(tmp_path)
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(cuda_available=True))
    monkeypatch.setattr(worker, "_vram_limit_gb", 0.0)

    job = GPUJob(job_type=JobType.INFERENCE, clip_name="clip_zero_limit")
    queue = _FakeQueue([job])

    ran = _run_loop(monkeypatch, queue, max_waits=1)

    assert [j.clip_name for j in ran] == ["clip_zero_limit"]


def test_cpu_job_still_claimed_when_gpu_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", None)
    cpu_job = GPUJob(job_type=JobType.VIDEO_EXTRACT, clip_name="clip_cpu")
    gpu_job = GPUJob(job_type=JobType.INFERENCE, clip_name="clip_gpu")
    queue = _FakeQueue([cpu_job, gpu_job])

    ran = _run_loop(monkeypatch, queue, max_waits=2)

    assert [j.clip_name for j in ran] == ["clip_cpu"]
    assert [j.clip_name for j in queue.pending] == ["clip_gpu"]


def test_unavailable_reason_logged_once_and_probe_cached(monkeypatch, caplog):
    probe_calls = 0

    def _fake_probe():
        nonlocal probe_calls
        probe_calls += 1
        return False, "CUDA is not available"

    monkeypatch.setattr(worker, "_probe_local_gpu_capability", _fake_probe)
    queue = _FakeQueue([GPUJob(job_type=JobType.INFERENCE, clip_name="clip_a")])

    with caplog.at_level(logging.WARNING, logger="web.api.worker"):
        _run_loop(monkeypatch, queue, max_waits=5)

    warnings = [r.message for r in caplog.records if "Local GPU unavailable" in r.message]
    assert warnings == ["Local GPU unavailable: CUDA is not available"]
    assert probe_calls == 1


def test_capability_cache_ttl_and_settings_invalidation(monkeypatch):
    clock = [100.0]
    calls = 0

    def _fake_probe():
        nonlocal calls
        calls += 1
        return (False, "missing runtime asset(s)") if calls == 1 else (True, None)

    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker, "_probe_local_gpu_capability", _fake_probe)

    fake_storage = MagicMock()
    fake_storage.get_setting.side_effect = lambda key, default=None: default
    monkeypatch.setattr("web.api.database.get_storage", lambda: fake_storage)

    # First call probes and caches.
    assert worker.local_gpu_capable() == (False, "missing runtime asset(s)")
    assert calls == 1

    # Within TTL: cache hit.
    clock[0] += worker._CAPABILITY_TTL_SECONDS - 1.0
    assert worker.local_gpu_capable() == (False, "missing runtime asset(s)")
    assert calls == 1

    # Past TTL: re-probes.
    clock[0] += 2.0
    assert worker.local_gpu_capable() == (True, None)
    assert calls == 2

    # Settings change invalidates cache.
    worker.set_local_gpu_enabled(False)
    assert worker.local_gpu_capable() == (True, None)
    assert calls == 3

    worker.set_vram_limit(2.0)
    assert worker.local_gpu_capable() == (True, None)
    assert calls == 4

    worker.restore_settings()
    assert worker.local_gpu_capable() == (True, None)
    assert calls == 5


def test_local_gpu_status_endpoint_and_toggle(monkeypatch):
    fake_storage = MagicMock()
    monkeypatch.setattr("web.api.database.get_storage", lambda: fake_storage)
    monkeypatch.setattr(
        worker,
        "_probe_local_gpu_capability",
        lambda: (False, "missing runtime asset(s): /app/weights/corridorkey_v2.safetensors"),
    )

    status = system_routes.get_local_gpu_setting()
    assert status == {
        "enabled": True,
        "capable": False,
        "reason": "missing runtime asset(s): /app/weights/corridorkey_v2.safetensors",
    }

    result = system_routes.set_local_gpu_setting(enabled=False)
    assert result == {"status": "ok", "enabled": False}
    assert worker.get_local_gpu_enabled() is False
    fake_storage.set_setting.assert_called_with("local_gpu_enabled", False)

    monkeypatch.setattr(worker, "_probe_local_gpu_capability", lambda: (True, None))
    status_after = system_routes.get_local_gpu_setting()
    assert status_after == {"enabled": False, "capable": True, "reason": None}
