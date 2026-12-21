from backend.clip_state import ClipAsset, ClipEntry, ClipState
from backend.job_queue import GPUJob, GPUJobQueue, JobType
from web.api.worker import _chain_next_pipeline_step


def test_video_extract_chains_to_one_unsharded_v2_inference(tmp_path, monkeypatch):
    frames = tmp_path / "Frames"
    frames.mkdir()
    (frames / "00000.png").write_bytes(b"frame")
    clip = ClipEntry(
        name="clip",
        root_path=str(tmp_path),
        state=ClipState.RAW,
        input_asset=ClipAsset(str(frames), "sequence", frame_count=240),
    )

    class Service:
        def scan_clips(self, _clips_dir):
            return [clip]

    queue = GPUJobQueue()
    job = GPUJob(
        JobType.VIDEO_EXTRACT,
        "clip",
        params={
            "pipeline": True,
            "alpha_method": "gvm",
            "inference_params": {"engine": "v2", "despill_strength": 0.6},
            "output_config": {"fg_enabled": True},
        },
    )

    _chain_next_pipeline_step(job, queue, str(tmp_path), Service())

    chained = queue.next_job()
    assert chained is not None
    assert chained.job_type == JobType.INFERENCE
    assert chained.shard_total == 1
    assert chained.params["inference_params"]["engine"] == "v2"
    assert chained.params["output_config"]["fg_enabled"] is True
