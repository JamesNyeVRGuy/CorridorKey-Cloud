"""Run one GPU job against the engine service.

Shared by the in-process worker and the sandboxed GPU worker, so keep it free
of web and database imports.
"""

from __future__ import annotations

from backend.job_queue import GPUJob, JobType
from backend.service import InferenceParams, OutputConfig


def run_engine_job(service, clip, job: GPUJob, *, on_progress, on_phase_progress, on_warning) -> None:
    """Call the engine method for ``job``."""
    params = InferenceParams.from_dict(job.params.get("inference_params", {}))
    output_config = OutputConfig.from_dict(job.params.get("output_config", {}))
    frame_range = job.params.get("frame_range")
    frame_range = tuple(frame_range) if frame_range else None

    if job.job_type == JobType.INFERENCE:
        service.run_inference(
            clip,
            params,
            job=job,
            on_progress=on_progress,
            on_phase_progress=on_phase_progress,
            on_warning=on_warning,
            output_config=output_config,
            frame_range=frame_range,
        )
