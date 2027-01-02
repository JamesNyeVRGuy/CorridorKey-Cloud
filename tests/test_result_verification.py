"""Random jobs from untrusted nodes are rendered again elsewhere and compared."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import cv2
import fakeredis
import numpy as np
import pytest

from backend.clip_state import scan_clips_dir
from backend.job_queue import GPUJob, JobStatus, JobType
from tests.test_node_token_authz import TOKEN_A, TOKEN_B, _h, env  # noqa: F401 - env is a fixture
from web.api import media_ops, reaper
from web.api import result_verification as rv
from web.api.credit_guard import job_price
from web.api.media_validate import Limits
from web.api.nodes import NodeInfo
from web.api.redis_state import RedisJobState
from web.api.routes import nodes as nodes_routes
from web.api.state import InMemoryJobState

TOKEN_C = "tok-c-0123456789"
CAPS = ["cuda", nodes_routes._OPAQUE_CAPABILITY]


@pytest.fixture(params=["memory", "redis"])
def queue(request, monkeypatch):
    if request.param == "memory":
        return InMemoryJobState()
    import web.api.redis_client as rc

    rc._script_shas.clear()
    monkeypatch.setattr(rc, "_client", fakeredis.FakeRedis(decode_responses=True))
    monkeypatch.setattr(rc, "_REDIS_URL", "redis://fake:6379/0")
    return RedisJobState()


@pytest.fixture
def farm(env, queue, monkeypatch):  # noqa: F811
    """org-a owns the clip. node-b and node-c are other people's shared nodes."""
    env.tokens[TOKEN_C] = SimpleNamespace(
        token_hash=TOKEN_C, org_id="org-c", created_by="user-c", node_id="node-c", revoked=False, label="c"
    )
    env.state.nodes["node-c"] = NodeInfo(
        node_id="node-c", name="c", host="h", org_id="org-c", owner_user_id="user-c", visibility="shared"
    )
    for node in env.state.nodes.values():
        node.capabilities = CAPS
        node.last_heartbeat = time.time()
    env.state.set_busy = env.state.set_idle = lambda *_a: None
    store = SimpleNamespace(get_user=lambda _id: SimpleNamespace(tier="member"))
    monkeypatch.setattr("web.api.users.get_user_store", lambda: store)
    monkeypatch.setattr("web.api.worker._chain_next_pipeline_step", lambda *_a: None)
    monkeypatch.setattr("web.api.org_prefs.get_orgs_disallowing_shared_nodes", set)
    monkeypatch.setattr("web.api.routes.admin.is_maintenance_active", lambda: False)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=scan_clips_dir))
    monkeypatch.setattr(rv, "VERIFY_PERCENT", 100)
    monkeypatch.setenv("CK_MEDIA_SANDBOX", "off")
    consumed, contributed, events, records = [], [], [], {}
    monkeypatch.setattr("web.api.gpu_credits.add_consumed", lambda org, s: consumed.append((org, s)))
    monkeypatch.setattr("web.api.gpu_credits.add_contributed", lambda org, s: contributed.append((org, s)))
    monkeypatch.setattr("web.api.node_reputation.record_job_completed", lambda *_a, **_k: None)
    for name in ("send_job_status", "send_job_progress", "send_upload_progress", "send_job_warning"):
        monkeypatch.setattr(nodes_routes.manager, name, lambda job_id, *_a, **_k: events.append(job_id))
    monkeypatch.setattr(rv, "create_verification_job", lambda job_id, *_a: records.setdefault(job_id, None))
    monkeypatch.setattr(rv, "record_verification_result", lambda o, _v, ok, d: records.update({o: (ok, d)}))

    past = time.time() - 100
    frames = env.root / "org-a" / "shotA" / "Frames"
    for i in range(12):
        (frames / f"{i:05d}.png").write_bytes(b"frame")
    for path in (*frames.iterdir(), frames):
        os.utime(path, (past, past))
    return SimpleNamespace(
        client=env.client,
        queue=queue,
        state=env.state,
        clip=env.root / "org-a" / "shotA",
        consumed=consumed,
        contributed=contributed,
        events=events,
        records=records,
    )


def _exr(value: float) -> bytes:
    ok, data = cv2.imencode(".exr", np.full((16, 16, 3), value, np.float32))
    assert ok
    return data.tobytes()


def _claim(farm, node, token):
    return farm.client.get(f"/api/nodes/{node}/next-job", headers=_h(token)).json()["job"]


def _render(farm, node, token, job, value, frames=12, status="completed"):
    base = f"/api/nodes/{node}"
    for i in range(frames):
        files = {"file": (f"{i:05d}.exr", _exr(value))}
        url = f"{base}/jobs/{job['id']}/files/processed/{i:05d}.exr"
        assert farm.client.post(url, headers=_h(token), files=files).status_code == 200
    r = farm.client.post(f"{base}/job-result", headers=_h(token), json={"job_id": job["id"], "status": status})
    assert r.json() == {"status": "ok"}


def _first_render(farm):
    params = {"frame_range": [0, 11], "output_config": {"comp_enabled": False}}
    original = GPUJob(JobType.INFERENCE, "shotA", org_id="org-a", params=params)
    original.billable_frames = 12
    assert farm.queue.submit(original)
    job = _claim(farm, "node-b", TOKEN_B)
    assert job["id"] == original.id
    _render(farm, "node-b", TOKEN_B, job, 0.5)
    return job


@pytest.mark.parametrize(("second_value", "passed"), [(0.5, True), (0.52, True), (0.6, False)])
def test_second_render_is_compared_without_touching_outputs(farm, second_value, passed):
    first = _first_render(farm)
    # The node being checked can't take the check itself.
    assert _claim(farm, "node-b", TOKEN_B) is None

    check = _claim(farm, "node-c", TOKEN_C)
    # It looks exactly like the first job, apart from the id.
    assert {**check, "id": None} == {**first, "id": None}
    farm.events.clear()
    _render(farm, "node-c", TOKEN_C, check, second_value)

    ok, details = farm.records[first["id"]]
    assert ok is passed
    assert details["original_node"] == "node-b" and details["verifying_node"] == "node-c"
    assert details["compared"] == rv.VERIFY_FRAMES
    # The org isn't billed or notified, the second node earns the same price, the outputs are the first node's.
    price = job_price("inference", 12)
    assert price > 0
    assert farm.consumed == [("org-a", price)] and farm.contributed == [("org-b", price), ("org-c", price)]
    assert farm.events == []
    outputs = sorted((farm.clip / "Output" / "Processed").iterdir())
    assert len(outputs) == 12 and all(p.read_bytes() == _exr(0.5) for p in outputs)
    assert not (farm.clip / ".verify").exists()
    # A check is not itself checked.
    assert _claim(farm, "node-b", TOKEN_B) is None


def test_only_sampled_frames_are_kept_while_uploading(farm):
    _first_render(farm)
    check = _claim(farm, "node-c", TOKEN_C)
    for i in range(12):
        farm.client.post(
            f"/api/nodes/node-c/jobs/{check['id']}/files/processed/{i:05d}.exr",
            headers=_h(TOKEN_C),
            files={"file": ("x", _exr(0.5))},
        )
    kept = list((farm.clip / ".verify" / check["id"] / "result" / "Output" / "Processed").iterdir())
    assert len(kept) == rv.VERIFY_FRAMES


def test_changed_inputs_failed_and_incomplete_renders_are_inconclusive(farm):
    first = _first_render(farm)
    check = _claim(farm, "node-c", TOKEN_C)
    os.utime(farm.clip / "Frames" / "00000.png")
    _render(farm, "node-c", TOKEN_C, check, 0.9)
    assert farm.records[first["id"]][0] is None

    for frames, status in ((0, "failed"), (0, "completed")):
        os.utime(farm.clip / "Frames" / "00000.png", (1, 1))
        first = _first_render(farm)
        _render(farm, "node-c", TOKEN_C, _claim(farm, "node-c", TOKEN_C), 0.5, frames, status)
        assert farm.records[first["id"]][0] is None
        assert not (farm.clip / ".verify").exists()
    # Only the check that uploaded its frames was paid.
    assert [org for org, _s in farm.contributed if org == "org-c"] == ["org-c"]


def test_another_org_of_the_same_owner_is_not_checked(farm, monkeypatch):
    monkeypatch.setattr("web.api.credit_guard.is_own_gpu", lambda *_a: True)
    _first_render(farm)
    assert farm.queue.queue_snapshot == [] and farm.records == {}


def test_trusted_nodes_and_zero_percent_are_not_checked(farm, monkeypatch):
    params = {"output_config": {"comp_enabled": False}}
    farm.queue.submit(GPUJob(JobType.INFERENCE, "shotA", org_id="org-a", params=params))
    _render(farm, "node-a", TOKEN_A, _claim(farm, "node-a", TOKEN_A), 0.5)
    monkeypatch.setattr(rv, "VERIFY_PERCENT", 0)
    _first_render(farm)
    assert farm.queue.queue_snapshot == [] and farm.records == {}


def test_claim_rules(queue):
    check = GPUJob(JobType.VERIFY_INFERENCE, "c", org_id="o", params={"_verify_not_by": ["node:n1", "owner:u1"]})
    queue.submit(check)
    assert queue.claim_job("local") is None
    assert queue.claim_job("local:replica-1", claimer_tags=["node:x"]) is None
    assert queue.claim_job("n2") is None
    assert queue.claim_job("n2", claimer_tags=["node:n2", "owner:u1"]) is None
    assert queue.claim_job("n2", accepted_types=["video_extract"], claimer_tags=["node:n2"]) is None
    assert queue.claim_job("n2", accepted_types=["inference"], claimer_tags=["node:n2"]).id == check.id


def test_a_check_needs_as_much_vram_as_the_job_it_checks(queue, tmp_path, monkeypatch):
    output = tmp_path / "Output" / "Processed"
    output.mkdir(parents=True)
    for i in range(4):
        (output / f"{i:05d}.exr").write_bytes(_exr(0.5))
    monkeypatch.setattr(rv, "create_verification_job", lambda *a: None)
    monkeypatch.setattr(rv, "VERIFY_PERCENT", 100)
    job = GPUJob(JobType.INFERENCE, "c", org_id="o", min_vram_gb=10.0)
    check = rv.start(job, "n1", ["node:n1"], str(tmp_path), queue)
    assert queue.claim_job("small", vram_gb=4.0, claimer_tags=["node:small"]) is None
    assert queue.claim_job("big", vram_gb=24.0, claimer_tags=["node:big"]).id == check.id


def test_a_check_does_not_block_a_new_render(queue):
    check = GPUJob(JobType.VERIFY_INFERENCE, "c", shard_group="verify-1", params={"_verify_not_by": ["node:n1"]})
    assert queue.submit(check)
    assert queue.submit(GPUJob(JobType.INFERENCE, "c"))


def test_reaper_drops_checks_nobody_picks_up(farm, monkeypatch):
    first = _first_render(farm)
    nodes = SimpleNamespace()
    reaper._reap_once(farm.queue, nodes)
    assert len(farm.queue.queue_snapshot) == 1
    monkeypatch.setattr(rv, "VERIFY_MAX_WAIT_HOURS", -1)
    reaper._reap_once(farm.queue, nodes)
    assert farm.queue.queue_snapshot == []
    assert farm.queue.history_snapshot[-1].status == JobStatus.CANCELLED
    assert farm.records[first["id"]][0] is None
    assert not (farm.clip / ".verify").exists()


def test_psnr_scores_float_frames_on_their_real_range(tmp_path):
    def psnr(a, b):
        paths = []
        for name, value in (("a.exr", a), ("b.exr", b)):
            paths.append(str(tmp_path / name))
            cv2.imwrite(paths[-1], np.full((8, 8, 3), value, np.float32))
        return media_ops.frame_psnr(paths[0], Limits(), other=paths[1])

    assert psnr(0.5, 0.6) == pytest.approx(20, abs=0.1)  # was ~116 dB, so everything "matched"
    assert psnr(0.5, 0.5) == float("inf")
    assert psnr(0.5, float("nan")) is None


def test_list_verifications_uses_storage_without_postgres(monkeypatch):
    settings = {}
    storage = SimpleNamespace(get_setting=lambda k, d=None: settings.get(k, d), set_setting=settings.__setitem__)
    monkeypatch.setattr("web.api.database.get_storage", lambda: storage)

    class _NoConn:
        __enter__ = __exit__ = lambda *_a: None

    monkeypatch.setattr("web.api.database.get_pg_conn", _NoConn)
    for job_id, passed in (("j1", True), ("j2", False), ("j3", None)):
        rv.create_verification_job(job_id, "org-a", {"original_node": "n1"})
        rv.record_verification_result(job_id, "v", passed, {})
    assert [r["status"] for r in rv.list_verifications()] == ["inconclusive", "failed", "passed"]
    assert [r["original_job_id"] for r in rv.list_verifications(status="failed")] == ["j2"]


def _write_files(directory, names, *, mtime):
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        path = directory / name
        path.write_bytes(b"frame")
        os.utime(path, (mtime, mtime))


def _assert_picked(samples: dict[str, list[str]], expected: list[str]) -> None:
    picked = samples["Output/Processed"]
    assert picked
    assert set(picked) <= set(expected)
    assert len(picked) == min(rv.VERIFY_FRAMES, len(expected))


def test_pick_samples_maps_frame_range_using_input_frames(tmp_path):
    started = time.time() - 10
    _write_files(tmp_path / "Frames", [f"{i}.png" for i in range(1001, 1011)], mtime=started - 50)
    _write_files(tmp_path / "Output" / "Processed", [f"{i:05d}.exr" for i in range(1001, 1011)], mtime=started + 5)

    first = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [0, 4]})
    first.started_at = started
    _assert_picked(rv._pick_samples(first, str(tmp_path)), [f"{i:05d}.exr" for i in range(1001, 1006)])

    second = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [5, 9]})
    second.started_at = started
    _assert_picked(rv._pick_samples(second, str(tmp_path)), [f"{i:05d}.exr" for i in range(1006, 1011)])


def test_pick_samples_incomplete_outputs_use_input_frame_positions(tmp_path):
    started = time.time() - 10
    _write_files(tmp_path / "Frames", [f"{i}.png" for i in range(1001, 1011)], mtime=started - 50)
    _write_files(tmp_path / "Output" / "Processed", [f"{i:05d}.exr" for i in range(1006, 1011)], mtime=started + 5)

    later = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [5, 9]})
    later.started_at = started
    _assert_picked(rv._pick_samples(later, str(tmp_path)), [f"{i:05d}.exr" for i in range(1006, 1011)])

    earlier = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [0, 4]})
    earlier.started_at = started
    assert rv._pick_samples(earlier, str(tmp_path)) == {}


def test_pick_samples_handles_gaps_and_unrelated_outputs(tmp_path):
    started = time.time() - 10
    _write_files(tmp_path / "Frames", ["1001.png", "1003.png", "1007.png", "1009.png"], mtime=started - 50)
    _write_files(
        tmp_path / "Output" / "Processed",
        ["01001.exr", "01002.exr", "01003.exr", "01007.exr", "01009.exr", "bad.exr"],
        mtime=started + 5,
    )

    first = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [0, 1]})
    first.started_at = started
    _assert_picked(rv._pick_samples(first, str(tmp_path)), ["01001.exr", "01003.exr"])

    middle = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [1, 2]})
    middle.started_at = started
    _assert_picked(rv._pick_samples(middle, str(tmp_path)), ["01003.exr", "01007.exr"])

    beyond = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [4, 6]})
    beyond.started_at = started
    assert rv._pick_samples(beyond, str(tmp_path)) == {}


def test_pick_samples_respects_zero_based_mtime_and_video_fallback(tmp_path):
    started = time.time() - 10
    _write_files(tmp_path / "Frames", [f"{i:05d}.png" for i in range(6)], mtime=started - 50)
    _write_files(
        tmp_path / "Output" / "Processed",
        [f"{i:05d}.exr" for i in range(1, 6)] + ["note.exr"],
        mtime=started + 5,
    )
    _write_files(tmp_path / "Output" / "Processed", ["00000.exr"], mtime=started - 5)

    zero_based = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [0, 2]})
    zero_based.started_at = started
    _assert_picked(rv._pick_samples(zero_based, str(tmp_path)), ["00001.exr", "00002.exr"])

    video_root = tmp_path / "video_clip"
    _write_files(video_root / "Source", ["clip.mp4"], mtime=started - 50)
    _write_files(
        video_root / "Output" / "Processed",
        [f"{i:05d}.exr" for i in range(6)] + ["note.exr"],
        mtime=started + 5,
    )
    video_job = GPUJob(JobType.INFERENCE, "video_clip", params={"frame_range": [1, 3]})
    video_job.started_at = started
    _assert_picked(rv._pick_samples(video_job, str(video_root)), ["00001.exr", "00002.exr", "00003.exr"])

    no_range = GPUJob(JobType.INFERENCE, "video_clip")
    no_range.started_at = started
    _assert_picked(rv._pick_samples(no_range, str(video_root)), [f"{i:05d}.exr" for i in range(6)])


def test_pick_samples_uses_whole_input_folder_for_numbering(tmp_path):
    started = time.time() - 10
    _write_files(tmp_path / "Frames", ["shot_0001.png", "shot_0002.png", "shot_final.png"], mtime=started - 50)
    _write_files(tmp_path / "Output" / "Processed", ["00000.exr", "00001.exr", "00002.exr"], mtime=started + 5)

    job = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [0, 1]})
    job.started_at = started
    _assert_picked(rv._pick_samples(job, str(tmp_path)), ["00000.exr", "00001.exr"])


def test_pick_samples_supports_legacy_input_dir(tmp_path):
    started = time.time() - 10
    _write_files(tmp_path / "Input", [f"{i}.png" for i in range(1001, 1006)], mtime=started - 50)
    _write_files(tmp_path / "Output" / "Processed", [f"{i:05d}.exr" for i in range(1001, 1006)], mtime=started + 5)

    job = GPUJob(JobType.INFERENCE, "shot", params={"frame_range": [0, 2]})
    job.started_at = started
    _assert_picked(rv._pick_samples(job, str(tmp_path)), ["01001.exr", "01002.exr", "01003.exr"])
