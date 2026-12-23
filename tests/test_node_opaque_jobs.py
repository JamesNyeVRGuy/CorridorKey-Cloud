"""Nodes work from an opaque job id and never learn clip, project or file names."""

from __future__ import annotations

import io
import json
import logging
import os
import tarfile
import tempfile
import threading
from types import SimpleNamespace

import cv2
import httpx
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.clip_state import scan_clips_dir
from backend.job_queue import GPUJob, GPUJobQueue, JobStatus, JobType
from tests.test_node_token_authz import TOKEN_A, _h, env  # noqa: F401 - env is a fixture
from web.api.node_file_names import node_file_aliases
from web.api.nodes import NodeInfo
from web.api.routes import nodes as nodes_routes
from web.node import agent as agent_module
from web.node import file_transfer as transfer_module
from web.shared.gpu_subprocess import find_job_clip

CAPABILITY = "opaque_job_files_v1"


# --- Aliases ----------------------------------------------------------------------------------


def test_numbered_names_are_left_alone():
    names = [".alpha_hint.json", "000000.png", "000001.png"]
    assert list(node_file_aliases(names)) == names


def test_aliases_keep_order_and_frame_numbers_and_drop_hidden_files():
    names = ["._Acme_1001.png", "Acme_1001.PNG", "Acme_1002.PNG", "Acme_final.png", "notes.AcmeCo"]
    aliases = node_file_aliases(names)
    assert aliases == {
        "000000_1001.PNG": "Acme_1001.PNG",
        "000001_1002.PNG": "Acme_1002.PNG",
        "000002x.png": "Acme_final.png",
        "000003x.bin": "notes.AcmeCo",
    }


# --- Job payload ------------------------------------------------------------------------------


def _next_job(env, monkeypatch, capabilities, shared_storage=None, job_org="org-a"):  # noqa: F811
    node = env.state.nodes["node-a"]
    node.capabilities = capabilities
    node.shared_storage = shared_storage
    env.state.set_busy = lambda *_args: None
    env.job_a.org_id = job_org
    env.job_a.clip_name = scan_clips_dir(str(env.root / job_org))[0].name
    monkeypatch.setattr(env.queue, "claim_job", lambda *_a, **_k: env.job_a, raising=False)
    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=scan_clips_dir))
    r = env.client.get("/api/nodes/node-a/next-job", headers=_h(TOKEN_A))
    assert r.status_code == 200
    return r.json()["job"]


def test_capable_node_gets_no_clip_name(env, monkeypatch):  # noqa: F811
    job = _next_job(env, monkeypatch, ["cuda", CAPABILITY])
    assert job["id"] == env.job_a.id
    assert "clip_name" not in job and "clip" not in job
    assert job["shared_clip_root"] is None
    assert "shotA" not in json.dumps(job)


def test_older_node_still_gets_the_clip_name(env, monkeypatch):  # noqa: F811
    job = _next_job(env, monkeypatch, ["cuda"])
    assert job["clip_name"] == "shotA"
    assert job["clip"]["name"] == "shotA"


def test_capable_shared_storage_node_still_gets_the_path(env, monkeypatch):  # noqa: F811
    job = _next_job(env, monkeypatch, ["cuda", CAPABILITY], shared_storage="/mnt/clips")
    assert "clip_name" not in job and "clip" not in job
    assert job["shared_clip_root"] == str(env.root / "org-a" / "shotA")


def _owner_tier(monkeypatch, tier):
    store = SimpleNamespace(get_user=lambda _user_id: SimpleNamespace(tier=tier))
    monkeypatch.setattr("web.api.users.get_user_store", lambda: store)


@pytest.mark.parametrize("capabilities", [["cuda", CAPABILITY], ["cuda"]], ids=["new-agent", "old-agent"])
def test_another_orgs_job_never_gets_a_shared_path(env, monkeypatch, caplog, capabilities):  # noqa: F811
    _owner_tier(monkeypatch, "org_admin")
    with caplog.at_level(logging.INFO, logger=nodes_routes.__name__):
        job = _next_job(env, monkeypatch, capabilities, shared_storage="/mnt/clips", job_org="org-b")

    assert job["use_shared_storage"] is False
    assert job["shared_clip_root"] is None
    downgrade = [r.getMessage() for r in caplog.records if "uses file transfer" in r.getMessage()]
    assert downgrade and "shotB" not in downgrade[0]


def test_platform_admins_node_keeps_the_shared_path_for_another_org(env, monkeypatch):  # noqa: F811
    _owner_tier(monkeypatch, "platform_admin")
    job = _next_job(env, monkeypatch, ["cuda", CAPABILITY], shared_storage="/mnt/clips", job_org="org-b")
    assert job["use_shared_storage"] is True
    assert job["shared_clip_root"] == str(env.root / "org-b" / "shotB")


def test_node_messages_get_the_clip_name_back(env, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setattr(nodes_routes.manager, "send_job_warning", lambda _id, message, **_k: sent.append(message))
    monkeypatch.setattr(env.queue, "fail_job", lambda job, error: sent.append(error), raising=False)
    env.state.set_idle = lambda *_args: None
    job_id = env.job_a.id
    text = f"Clip '{job_id}': failed to read frame 3 (/tmp/ck-node-{job_id}-x/{job_id})"
    restored = f"Clip 'shotA': failed to read frame 3 (/tmp/ck-node-{job_id}-x/{job_id})"

    env.client.post("/api/nodes/node-a/job-warning", headers=_h(TOKEN_A), json={"job_id": job_id, "message": text})
    r = env.client.post(
        "/api/nodes/node-a/job-result",
        headers=_h(TOKEN_A),
        json={"job_id": job_id, "status": "failed", "error_message": text},
    )

    assert r.status_code == 200
    assert sent == [restored, restored]


# --- Job-keyed routes -------------------------------------------------------------------------


def _tar_bytes():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("00000.exr")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"data"))
    return buf.getvalue()


_ROUTES = [
    ("get", "input", {}),
    ("get", "input/00000.png", {}),
    ("get", "input/bundle", {}),
    ("post", "fg/00000.exr", {"files": {"file": ("00000.exr", b"data")}}),
    ("post", "fg/bundle", {"content": _tar_bytes()}),
]


def _call(env, method, job_id, path, kwargs, node="node-a"):  # noqa: F811
    return getattr(env.client, method)(f"/api/nodes/{node}/jobs/{job_id}/files/{path}", headers=_h(TOKEN_A), **kwargs)


@pytest.mark.parametrize(("method", "path", "kwargs"), _ROUTES)
def test_job_routes_serve_the_claimed_job(env, method, path, kwargs):  # noqa: F811
    assert _call(env, method, env.job_a.id, path, kwargs).status_code == 200


def _other_org(env):  # noqa: F811
    return env.job_b.id


def _not_running(env):  # noqa: F811
    env.job_a.status = JobStatus.COMPLETED
    return env.job_a.id


def _other_node(env):  # noqa: F811
    env.job_a.claimed_by = "node-z"
    return env.job_a.id


def _clip_only_in_another_org(env):  # noqa: F811
    env.job_a.clip_name = "shotB"  # the clips dir must come from the job's own org
    return env.job_a.id


def _unknown_job(_env):
    return "nope"


@pytest.mark.parametrize("setup", [_other_org, _not_running, _other_node, _clip_only_in_another_org, _unknown_job])
@pytest.mark.parametrize(("method", "path", "kwargs"), _ROUTES)
def test_job_routes_reject(env, setup, method, path, kwargs):  # noqa: F811
    r = _call(env, method, setup(env), path, kwargs)
    assert r.status_code == 404
    assert r.json() == {"detail": "Job not found"}
    assert not (env.root / "org-a" / "shotA" / "Output").exists()
    assert not (env.root / "org-b" / "shotB" / "Output").exists()


@pytest.mark.parametrize(("method", "path", "kwargs"), _ROUTES)
def test_job_routes_reject_an_unbound_token(env, method, path, kwargs):  # noqa: F811
    env.tokens[TOKEN_A].node_id = None
    assert _call(env, method, env.job_a.id, path, kwargs).status_code == 403


@pytest.mark.parametrize(("method", "path", "kwargs"), _ROUTES)
def test_job_routes_reject_another_nodes_path(env, method, path, kwargs):  # noqa: F811
    assert _call(env, method, env.job_b.id, path, kwargs, node="node-b").status_code == 403


def test_job_routes_alias_input_names(env):  # noqa: F811
    frames = env.root / "org-a" / "shotA" / "Frames"
    for path in sorted(frames.iterdir()):
        path.rename(frames / f"Acme_{path.name}")
    base = f"/api/nodes/node-a/jobs/{env.job_a.id}/files/input"

    files = env.client.get(base, headers=_h(TOKEN_A)).json()["files"]
    assert files == ["000000_00000.png", "000001_00001.png", "000002_00002.png"]
    assert env.client.get(f"{base}/{files[1]}", headers=_h(TOKEN_A)).content == b"x"
    missing = env.client.get(f"{base}/Acme_00001.png", headers=_h(TOKEN_A))
    assert missing.status_code == 404 and "Acme" not in missing.text

    bundle = env.client.get(f"{base}/bundle?start=1&end=2", headers=_h(TOKEN_A))
    assert b"Acme" not in bundle.content
    with tarfile.open(fileobj=io.BytesIO(bundle.content)) as tar:
        assert tar.getnames() == [f"Frames/{f}" for f in files[1:]]


# --- Node agent, end to end -------------------------------------------------------------------

SECRET = "AcmeSecret"


class _State:
    def __init__(self, node):
        self.node = node

    def get_node(self, _node_id):
        return self.node

    def set_busy(self, *_args):
        pass

    def set_idle(self, *_args):
        pass


def _write_frames(directory, names):
    directory.mkdir(parents=True)
    for name in names:
        assert cv2.imwrite(str(directory / name), np.zeros((4, 4, 3), np.uint8))


@pytest.fixture
def farm(tmp_path, monkeypatch):
    """A real server app and a real agent, with every name carrying SECRET."""
    clips_dir = tmp_path / f"{SECRET}Org"
    clip_root = clips_dir / f"{SECRET}Project" / "clips" / f"{SECRET}Shot"
    _write_frames(clip_root / "Frames", [f"{SECRET}_sh010_{n}.png" for n in (1001, 1002, 1003)])
    _write_frames(clip_root / "AlphaHint", ["000000.png"])
    (clip_root / "clip.json").write_text(json.dumps({"display_name": f"{SECRET} Client Spot"}))

    queue = GPUJobQueue()
    job = GPUJob(
        JobType.INFERENCE,
        f"{SECRET} Client Spot",
        params={"output_config": {"comp_enabled": False, "processed_enabled": False, "matte_enabled": True}},
    )
    assert queue.submit(job)
    node = NodeInfo(node_id="node-1", name="n", host="h", visibility="shared", capabilities=[CAPABILITY])

    monkeypatch.setattr(nodes_routes, "_check_node_identity", lambda *_args: None)
    monkeypatch.setattr(nodes_routes, "get_queue", lambda: queue)
    monkeypatch.setattr(nodes_routes, "get_node_state", lambda: _State(node))
    monkeypatch.setattr(nodes_routes, "get_service", lambda: SimpleNamespace(scan_clips=scan_clips_dir))
    monkeypatch.setattr(nodes_routes, "resolve_node_clips_dir", lambda _org: str(clips_dir))
    monkeypatch.setattr("web.api.worker._chain_next_pipeline_step", lambda *_args: None)
    monkeypatch.setattr("web.api.auth.AUTH_ENABLED", False)

    app = FastAPI()
    app.include_router(nodes_routes.router)
    app.dependency_overrides[nodes_routes._check_node_auth] = lambda: None
    client = TestClient(app)
    requests: list[str] = []

    class Proxy:
        def __init__(self, timeout=None, headers=None, auth=None):
            self.headers = headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, url, **kwargs):
            requests.append(url)
            return client.get(url, **kwargs)

        def post(self, url, **kwargs):
            requests.append(url)
            if "params" in kwargs:
                requests.append(json.dumps(kwargs["params"]))
            if "json" in kwargs:
                requests.append(json.dumps(kwargs["json"]))
            return client.post(url, **kwargs)

        def stream(self, method, url, **kwargs):
            requests.append(str(url))
            return client.stream(method, url, **kwargs)

    fake_httpx = SimpleNamespace(Client=Proxy, URL=httpx.URL, HTTPStatusError=httpx.HTTPStatusError)
    monkeypatch.setattr(agent_module, "httpx", fake_httpx)
    monkeypatch.setattr(transfer_module, "httpx", fake_httpx)
    monkeypatch.setattr(agent_module.config, "TEMP_DIR", str(tmp_path / "node-tmp"))
    (tmp_path / "node-tmp").mkdir()
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")

    # Every temp dir the node side creates.
    temp_dirs: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def spy_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        temp_dirs.append(path)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", spy_mkdtemp)

    # The model is the only thing faked: the real service, engine adapter and publish step run.
    from backend import v2_engine
    from backend.service import CorridorKeyService

    seen_inputs: list[str] = []

    def fake_inference(_model, input_path, scratch_dir, **kwargs):
        seen_inputs.extend([input_path, *sorted(os.listdir(input_path))])
        out = scratch_dir / "x_alpha_exr"
        out.mkdir()
        for index in range(3):
            assert cv2.imwrite(str(out / f"x_{index:06d}.exr"), np.zeros((4, 4), np.float32))
        kwargs["on_warning"]("slow frame")
        return [1001, 1002, 1003]

    monkeypatch.setattr(v2_engine, "run_clip_inference", fake_inference)
    monkeypatch.setattr(v2_engine.V2InferenceEngine, "load_model", lambda self, _device: object())
    monkeypatch.setattr(CorridorKeyService, "detect_device", lambda self: "cpu")
    monkeypatch.setattr(CorridorKeyService, "unload_engines", lambda self: None)

    agent = agent_module.NodeAgent.__new__(agent_module.NodeAgent)
    agent.node_id = "node-1"
    agent.main_url = "http://testserver"
    agent.tray = None
    agent._gpu_indices = [0]
    agent._job_runs = {}
    return SimpleNamespace(
        agent=agent,
        client=client,
        job=job,
        node=node,
        clip_root=clip_root,
        requests=requests,
        temp_dirs=temp_dirs,
        seen_inputs=seen_inputs,
    )


class _NodeLogs(logging.Handler):
    """Records logged on the agent's thread; the server's own threads may name clips."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.thread = threading.get_ident()
        self.lines: list[str] = []

    def emit(self, record):
        if record.thread == self.thread:
            self.lines.append(logging.Formatter("%(name)s %(message)s").format(record))


@pytest.fixture
def node_logs():
    handler = _NodeLogs()
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield handler.lines
    root.removeHandler(handler)
    root.setLevel(level)


def _run_job(farm):
    job_data = farm.client.get("/api/nodes/node-1/next-job").json()["job"]
    farm.agent._process_job(job_data)
    return job_data


def _assert_clean(farm, node_logs):
    assert farm.job.status == JobStatus.COMPLETED, farm.job.error_message
    assert sorted(os.listdir(farm.clip_root / "Output" / "Matte")) == ["01001.exr", "01002.exr", "01003.exr"]
    assert any(f"Clip '{farm.job.id}'" in line for line in node_logs), "backend clip logs not captured"
    assert farm.temp_dirs and all(farm.job.id in d or "corridorkey_v2" in d for d in farm.temp_dirs)
    for label, values in [("log", node_logs), ("temp dir", farm.temp_dirs), ("request", farm.requests)]:
        # tmp_path itself is named after the test, never after the clip.
        leaked = [v for v in values if SECRET.lower() in v.lower()]
        assert not leaked, f"clip name in node {label}: {leaked[:3]}"


def test_downloaded_job_never_shows_a_name_to_the_node(farm, node_logs):
    job_data = _run_job(farm)

    assert SECRET not in json.dumps(job_data)
    assert not [v for v in farm.seen_inputs if SECRET in v]
    assert any(f"/jobs/{farm.job.id}/files/input/bundle" in url for url in farm.requests)
    assert any('"phase": "uploading"' in entry for entry in farm.requests)
    _assert_clean(farm, node_logs)


def test_per_file_fallback_never_shows_a_name_to_the_node(farm, node_logs, monkeypatch):
    def no_bundle(*_args, **_kwargs):
        raise RuntimeError("bundle unavailable")

    monkeypatch.setattr(transfer_module.FileTransfer, "_download_bundle", no_bundle)
    monkeypatch.setattr(transfer_module.FileTransfer, "_upload_bundle", no_bundle)
    _run_job(farm)

    assert any(url.endswith("/files/input/000000_1001.png") for url in farm.requests)
    _assert_clean(farm, node_logs)


def test_shared_storage_job_keeps_names_out_of_logs(farm, node_logs):
    farm.node.shared_storage = "/mnt/clips"
    job_data = _run_job(farm)

    # The path is the one thing a shared-storage node has to be told.
    assert job_data["shared_clip_root"] == str(farm.clip_root)
    assert "clip_name" not in job_data
    _assert_clean(farm, node_logs)
    assert (farm.clip_root / "Frames").is_dir(), "cleanup must not follow the link"
    assert not os.path.exists(farm.temp_dirs[0])


def test_agent_downloads_when_shared_storage_is_not_allowed(farm, node_logs):
    farm.node.shared_storage = "/mnt/clips"
    farm.node.org_id = "node-org"
    farm.job.org_id = "job-org"
    job_data = _run_job(farm)

    assert job_data["use_shared_storage"] is False and job_data["shared_clip_root"] is None
    assert any(f"/jobs/{farm.job.id}/files/input/bundle" in url for url in farm.requests)
    assert any(f"/jobs/{farm.job.id}/files/matte/bundle" in url for url in farm.requests)
    _assert_clean(farm, node_logs)


def test_agent_uses_clip_name_routes_with_an_older_server(farm):
    farm.node.capabilities = []  # an older server always sends the name
    _run_job(farm)

    assert farm.job.status == JobStatus.COMPLETED, farm.job.error_message
    assert any("/files/" in url and "/jobs/" not in url for url in farm.requests)


def test_opaque_clip_lookup_ignores_the_display_name(tmp_path):
    root = tmp_path / "ab12cd34"
    _write_frames(root / "Frames", ["000000.png"])
    (root / "clip.json").write_text(json.dumps({"display_name": SECRET}))

    assert find_job_clip(None, str(tmp_path), "ab12cd34", opaque=True).name == "ab12cd34"
    assert find_job_clip(None, str(tmp_path), "missing", opaque=True) is None
