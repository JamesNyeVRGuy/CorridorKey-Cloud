"""Untrusted media is validated from its header and decoded in a confined process."""

from __future__ import annotations

import os
import shutil
import signal
import struct
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")

import cv2
import numpy as np
import pytest

from web.api import media_confine, media_ops, media_sandbox, media_validate
from web.api.media_validate import InvalidMedia, Limits

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sandbox needs Linux")
needs_landlock = pytest.mark.skipif(not media_confine.landlock_abi(), reason="kernel has no Landlock")
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")

_SECRETS = (
    "CK_JWT_SECRET",
    "CK_DATABASE_URL",
    "CK_REDIS_URL",
    "CK_SUPABASE_SERVICE_KEY",
    "CK_GOTRUE_INTERNAL_URL",
    "CK_SMTP_PASS",
    "DATABASE_URL",
    "JWT_SECRET",
    "HF_TOKEN",
)


@pytest.fixture(autouse=True)
def _sandbox_on(monkeypatch):
    monkeypatch.delenv("CK_MEDIA_SANDBOX", raising=False)


def _write(path: Path, array: np.ndarray) -> str:
    assert cv2.imwrite(str(path), array)
    return str(path)


def _gradient(dtype, channels: int = 3) -> np.ndarray:
    ramp = np.linspace(0, 1, 640 * 360, dtype=np.float32).reshape(360, 640)
    image = np.dstack([np.roll(ramp, shift * 97, axis=1) for shift in range(channels)])
    if channels == 1:
        image = image[:, :, 0]
    scale = {np.uint8: 255, np.uint16: 65535, np.float32: 1.2}[dtype]
    return (image * scale).astype(dtype)


# --- Header validation ---


@pytest.mark.parametrize("ext", [".png", ".jpg", ".jpeg", ".webp", ".tif", ".exr", ".bmp"])
def test_validator_reads_the_size_from_the_header(tmp_path, ext):
    dtype = np.float32 if ext == ".exr" else np.uint8
    path = _write(tmp_path / f"frame{ext}", np.zeros((31, 47, 3), dtype=dtype))
    assert media_validate.image_size(path, Limits()) == (47, 31)


@pytest.fixture
def no_decoder(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("a decoder was called")

    monkeypatch.setattr(cv2, "imread", fail)
    monkeypatch.setattr(cv2, "VideoCapture", fail)
    monkeypatch.setattr(media_sandbox, "_call", fail)


def _huge_png_header() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", 50000, 50000) + b"\x08\x02\0\0\0\0\0\0\0"


@pytest.mark.parametrize(
    ("name", "content", "status"),
    [
        ("mismatch.png", b"\xff\xd8\xff\xe0" + b"\0" * 64, 422),
        ("playlist.jpg", b"#EXTM3U\nhttp://example.invalid/x\n", 422),
        ("huge.png", _huge_png_header(), 413),
        ("short.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00", 422),
        ("short.jpg", b"\xff\xd8\xff\xe0\x00\x10JF", 422),
        ("short.exr", b"\x76\x2f\x31\x01\x02\0\0\0channels\0chlist\0", 422),
        ("short.tif", b"II*\x00\xff\xff\x00\x00", 422),
        ("short.webp", b"RIFF\0\0\0\0WEBPVP8 ", 422),
        ("notes.txt", b"hello", 422),
    ],
)
def test_validator_rejects_without_calling_a_decoder(tmp_path, no_decoder, name, content, status):
    path = tmp_path / name
    path.write_bytes(content)
    with pytest.raises(media_sandbox.MediaError) as error:
        media_sandbox.render_preview(str(path), matte=False, max_edge=512, fmt="webp")
    assert error.value.status_code == status


def test_validator_limits_are_configurable(tmp_path, monkeypatch):
    path = _write(tmp_path / "frame.png", np.zeros((64, 64), dtype=np.uint8))
    for name, value in (("CK_MEDIA_MAX_DIMENSION", "32"), ("CK_MEDIA_MAX_PIXELS", "1000")):
        with monkeypatch.context() as patch:
            patch.setenv(name, value)
            with pytest.raises(media_sandbox.MediaError):
                media_sandbox.image_size(path)
    with pytest.raises(InvalidMedia):
        media_validate.image_size(path, Limits(max_file_bytes=10))


def test_video_magic_must_match_the_extension(tmp_path):
    good = tmp_path / "clip.mp4"
    good.write_bytes(b"\0\0\0\x18ftypisom" + b"\0" * 32)
    assert media_validate.video_format(str(good)) == "mov"
    for name, content in (("clip.mp4", b"#EXTM3U\n"), ("clip.mkv", b"RIFF\0\0\0\0AVI "), ("clip.r3d", b"RED2")):
        (tmp_path / name).write_bytes(content)
        with pytest.raises(InvalidMedia):
            media_validate.video_format(str(tmp_path / name))


# --- Confinement, asserted from inside the child ---


def _request(op: str, paths=(), **args) -> dict:
    return {
        "op": op,
        "args": args,
        "paths": list(paths),
        "media_limits": Limits().__dict__,
        "limits": {"timeout": 10, "cpu_seconds": 10, "memory_bytes": 4 << 30, "file_bytes": 1 << 28},
    }


@pytest.fixture
def hooked_pool():
    pool = media_sandbox._Pool(1, test_hooks=True)
    yield pool
    pool.close()


def _value(pool, op: str, **args):
    header, payload = pool.run(_request(op, **args))
    return media_sandbox._decode_reply(header, payload, "test")


def _worker_pid(pool) -> int:
    worker = pool.slots.get()
    pool.slots.put(worker)
    return worker.proc.pid


@linux_only
def test_child_has_no_secrets_network_or_new_processes(hooked_pool, monkeypatch):
    for name in _SECRETS:
        monkeypatch.setenv(name, "secret-value")
    found = _value(hooked_pool, "_probe")
    assert not set(_SECRETS) & set(found["env"])
    assert not [key for key, value in found["env"].items() if value == "secret-value"]
    assert not [
        key for key in found["env"] if key.startswith(("CK_", "SUPABASE", "GOTRUE")) and key != "CK_TEST_API_PID"
    ]
    for action in ("socket", "fork", "exec", "signal_parent"):
        assert found[action] == "PermissionError", action
    assert found["fds"] == 1  # only the pipe its answer goes to


@linux_only
@needs_landlock
def test_child_reads_only_the_requested_file(hooked_pool, tmp_path):
    wanted, other = tmp_path / "wanted.bin", tmp_path / "other.bin"
    wanted.write_bytes(b"abc")
    other.write_bytes(b"secret")
    found = _value(hooked_pool, "_probe")
    for action in ("read_api_environ", "read_passwd", "write_tmp"):
        assert found[action] == "PermissionError", action
    header, payload = hooked_pool.run({**_request("_read", [str(wanted)]), "args": {"path": str(wanted)}})
    assert media_sandbox._decode_reply(header, payload, "test") == 3
    header, payload = hooked_pool.run({**_request("_read", [str(wanted)]), "args": {"path": str(other)}})
    assert not header["ok"] and "PermissionError" in header["message"]


@linux_only
def test_hanging_child_is_killed_at_the_timeout(hooked_pool):
    request = _request("_sleep", seconds=60)
    request["limits"]["timeout"] = 1
    header, _ = hooked_pool.run(request)
    assert not header["ok"] and "timed out" in header["message"]
    assert _value(hooked_pool, "_probe")["socket"] == "PermissionError"


@linux_only
def test_child_that_allocates_too_much_fails_cleanly(hooked_pool):
    with pytest.raises(media_sandbox.MediaError, match="out of memory"):
        _value(hooked_pool, "_alloc", bytes=16 << 30)
    assert _value(hooked_pool, "_alloc", bytes=1024) == 1024


@linux_only
@pytest.mark.parametrize("hook", ["_exit", "_kill"])
def test_pool_recovers_after_a_child_crash(hooked_pool, hook):
    with pytest.raises(media_sandbox.MediaError, match="crashed"):
        _value(hooked_pool, hook)
    assert _value(hooked_pool, "_alloc", bytes=8) == 8


@linux_only
def test_pool_recovers_after_the_worker_itself_dies(hooked_pool):
    assert _value(hooked_pool, "_alloc", bytes=8) == 8
    first = _worker_pid(hooked_pool)
    os.kill(first, signal.SIGKILL)
    os.waitid(os.P_PID, first, os.WEXITED | os.WNOWAIT)
    assert _value(hooked_pool, "_alloc", bytes=8) == 8
    assert _worker_pid(hooked_pool) != first


def test_a_child_cannot_append_a_second_reply():
    from web.api.media_worker import encode_message, is_single_message

    reply = encode_message({"ok": True, "kind": "bytes"}, b"abc")
    assert is_single_message(reply)
    for bad in (reply + reply, reply[:-1], b"", b"\x04\x00\x00\x00null"):
        assert not is_single_message(bad)


@linux_only
def test_test_hooks_are_off_in_normal_workers():
    pool = media_sandbox._Pool(1)
    try:
        header, _ = pool.run(_request("_probe"))
        assert not header["ok"]
    finally:
        pool.close()


# --- Same output as decoding in-process ---


def _both(monkeypatch, action):
    sandboxed = action()
    with monkeypatch.context() as patch:
        patch.setenv("CK_MEDIA_SANDBOX", "off")
        direct = action()
    return sandboxed, direct


_FRAMES = [("u8.png", np.uint8, 3), ("u8a.png", np.uint8, 4), ("u16.png", np.uint16, 3), ("rgb.exr", np.float32, 3)]


@linux_only
@pytest.mark.parametrize(("name", "dtype", "channels"), _FRAMES)
@pytest.mark.parametrize(("max_edge", "fmt"), [(None, "png"), (512, "webp"), (512, "jpg")])
def test_preview_output_is_unchanged(tmp_path, monkeypatch, name, dtype, channels, max_edge, fmt):
    path = _write(tmp_path / name, _gradient(dtype, channels))
    for matte in (False, True):
        sandboxed, direct = _both(
            monkeypatch,
            lambda matte=matte: media_sandbox.render_preview(path, matte=matte, max_edge=max_edge, fmt=fmt),
        )
        assert sandboxed == direct


@linux_only
@pytest.mark.parametrize(("name", "dtype"), [("a.png", np.uint8), ("b.png", np.uint16), ("c.exr", np.float32)])
def test_thumbnail_alpha_verification_and_dimensions_are_unchanged(tmp_path, monkeypatch, name, dtype):
    from web.api.result_verification import compare_frames
    from web.api.routes import preview

    clip = tmp_path / "clip"
    (clip / "Frames").mkdir(parents=True)
    path = _write(clip / "Frames" / name, _gradient(dtype))
    other = _write(tmp_path / f"other_{name}", _gradient(dtype)[::-1].copy())

    def thumbnail() -> bytes:
        shutil.rmtree(clip / ".preview_cache", ignore_errors=True)
        return Path(preview.generate_clip_thumbnail(str(clip))).read_bytes()

    sandboxed, direct = _both(monkeypatch, thumbnail)
    assert sandboxed == direct

    ext = os.path.splitext(name)[1]
    sandboxed, direct = _both(monkeypatch, lambda: media_sandbox.alpha_frame(path, ext, 10**8))
    assert sandboxed.dtype == direct.dtype == np.uint8 and np.array_equal(sandboxed, direct)

    for second in (path, other):
        sandboxed, direct = _both(monkeypatch, lambda second=second: compare_frames(path, second))
        assert sandboxed == direct
    assert compare_frames(path, path) == (True, float("inf"))

    decoded = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    assert media_sandbox.image_size(path) == (decoded.shape[1], decoded.shape[0])


@linux_only
def test_symlinked_frame_is_readable(tmp_path):
    target = _write(tmp_path / "target.png", _gradient(np.uint8))
    link = tmp_path / "link.png"
    link.symlink_to(target)
    assert media_sandbox.render_preview(str(link), matte=False, max_edge=512, fmt="webp").startswith(b"RIFF")


@linux_only
def test_corrupt_body_is_a_clean_error(tmp_path):
    path = tmp_path / "corrupt.png"
    path.write_bytes(_huge_png_header().replace(struct.pack(">II", 50000, 50000), struct.pack(">II", 64, 64)))
    with pytest.raises(media_sandbox.MediaError) as error:
        media_sandbox.render_preview(str(path), matte=False, max_edge=None, fmt="png")
    assert error.value.status_code == 500


# --- Video ---

_WS_CALLS = ("send_job_progress", "send_clip_state_changed")


@pytest.fixture
def installed():
    media_sandbox.install()
    yield
    media_sandbox.uninstall()


@pytest.fixture
def video(tmp_path) -> str:
    path = str(tmp_path / "clip.mp4")
    source = "testsrc=size=160x120:rate=10:duration=1"
    command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-pix_fmt", "yuv420p", path]
    subprocess.run(command, check=True)
    return path


@linux_only
@needs_ffmpeg
def test_video_probe_extract_and_frame_count_run_sandboxed(video, tmp_path, installed, monkeypatch):
    from backend.clip_state import ClipAsset
    from backend.ffmpeg_tools import extract_frames

    with monkeypatch.context() as patch:
        patch.setattr(cv2, "VideoCapture", lambda *_: pytest.fail("video opened in the API process"))
        assert ClipAsset(video, "video").frame_count == 10
        info = media_sandbox.probe_video(video)
        assert (info["width"], info["height"], info["frame_count"]) == (160, 120, 10)
        out = tmp_path / "frames"
        assert extract_frames(video, str(out), input_format="mov", total_frames=10) == 10

    monkeypatch.setenv("CK_MEDIA_MAX_DIMENSION", "100")
    with pytest.raises(media_sandbox.MediaError) as error:
        media_sandbox.probe_video(video)
    assert error.value.status_code == 413


@linux_only
@needs_ffmpeg
def test_ffmpeg_has_no_network_secrets_or_other_files(video, tmp_path, monkeypatch):
    def run(source: str, read: list[str]):
        command = ["ffmpeg", "-v", "error", "-i", source, "-f", "null", "-"]
        return media_sandbox.run_ffmpeg(command, read=read, write=[], timeout=20)

    assert run(video, [video]).returncode == 0
    network = run("http://127.0.0.1:9/x.mp4", [])
    assert network.returncode != 0 and b"Operation not permitted" in network.stderr
    if media_confine.landlock_abi():
        unlisted = run(video, [])
        assert unlisted.returncode != 0 and b"Permission denied" in unlisted.stderr
    for name in _SECRETS:
        monkeypatch.setenv(name, "secret-value")
    _, env = media_sandbox.confine_command(["ffmpeg"], [], [])
    assert not set(_SECRETS) & set(env)


@linux_only
@needs_ffmpeg
@pytest.mark.parametrize(("name", "dtype"), [("png", np.uint8), ("exr", np.float32)])
def test_preview_video_encodes_in_the_sandbox(tmp_path, monkeypatch, name, dtype):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from web.api.routes import preview

    clip = tmp_path / "shot"
    (clip / "Frames").mkdir(parents=True)
    for index in range(3):
        _write(clip / "Frames" / f"{index:04d}.{name}", _gradient(dtype))
    preview.set_clips_dir(str(tmp_path))
    monkeypatch.setattr(preview, "_find_clip_root", lambda *_: str(clip))
    monkeypatch.setattr(preview, "resolve_clips_dir", lambda _request: str(tmp_path))
    app = FastAPI()
    app.include_router(preview.router)
    response = TestClient(app).get("/api/preview/shot/input/video")
    assert response.status_code == 200, response.text
    assert response.content[4:8] == b"ftyp"


@linux_only
@needs_ffmpeg
def test_worker_extraction_runs_sandboxed_and_rejects_a_disguised_video(video, tmp_path, installed, monkeypatch):
    from types import SimpleNamespace

    from web.api import worker

    monkeypatch.setattr(worker, "manager", SimpleNamespace(**{n: lambda *a, **k: None for n in _WS_CALLS}))

    def clip(source: str, root: Path):
        root.mkdir()
        asset = SimpleNamespace(asset_type="video", path=source)
        return SimpleNamespace(name="shot", root_path=str(root), input_asset=asset, transition_to=lambda _s: None)

    job = SimpleNamespace(id="job", org_id=None, is_cancelled=False, check_cancelled=lambda: None)
    worker._execute_extraction(job, clip(video, tmp_path / "good"), str(tmp_path))
    assert len(os.listdir(tmp_path / "good" / "Frames")) == 10

    playlist = tmp_path / "evil.mp4"
    playlist.write_text("#EXTM3U\n#EXTINF:1,\nhttp://example.invalid/a.ts\n")
    with pytest.raises(media_sandbox.MediaError):
        worker._execute_extraction(job, clip(str(playlist), tmp_path / "bad"), str(tmp_path))
    assert not (tmp_path / "bad" / "Frames").exists()


def test_disabled_sandbox_still_validates(tmp_path, monkeypatch):
    monkeypatch.setenv("CK_MEDIA_SANDBOX", "off")
    path = tmp_path / "bad.png"
    path.write_bytes(b"not an image")
    with pytest.raises(media_sandbox.MediaError):
        media_sandbox.render_preview(str(path), matte=False, max_edge=None, fmt="png")
    assert media_sandbox.confine_command(["ffmpeg"], [], []) == (["ffmpeg"], None)
    assert media_ops.OPS
