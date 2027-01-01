"""Jobs for the multi-GPU subprocess pool get the folder of their own organization."""

import threading
from unittest.mock import MagicMock

import pytest

from backend.job_queue import GPUJob, GPUJobQueue, JobType
from web.api import gpu_sandbox, org_isolation, worker


@pytest.mark.parametrize("org_id, folder", [("org-b", "org-b"), (None, "")])
def test_pool_gets_the_folder_of_the_jobs_organization(monkeypatch, tmp_path, org_id, folder):
    monkeypatch.setattr(org_isolation, "AUTH_ENABLED", True)
    monkeypatch.setattr(org_isolation, "_base_clips_dir", str(tmp_path))
    monkeypatch.setattr(gpu_sandbox, "enabled", lambda: False)
    monkeypatch.setattr(worker, "local_gpu_allowed", lambda: True)
    monkeypatch.setattr(worker, "local_gpu_capable", lambda force=False: (True, ""))
    queue = GPUJobQueue()
    queue.submit(GPUJob(job_type=JobType.INFERENCE, clip_name="shot", org_id=org_id))
    stop = threading.Event()
    dispatched = []

    class _Pool:
        def __getattr__(self, _name):
            return MagicMock()

        def has_idle_gpu(self):
            return True

        def submit(self, job, clips_dir):
            dispatched.append(clips_dir)
            stop.set()
            return True

    monkeypatch.setattr("web.api.gpu_pool.GPUWorkerPool", _Pool)
    timer = threading.Timer(5, stop.set)
    timer.start()
    worker.worker_loop(MagicMock(), queue, str(tmp_path), stop, max_gpu_workers=2, max_cpu_workers=1)
    timer.cancel()

    assert dispatched == [str(tmp_path / folder) if folder else str(tmp_path)]
