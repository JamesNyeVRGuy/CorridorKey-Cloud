"""Tests for preview cache retention, LRU size cap, thumbnails, and quota exclusion."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from unittest.mock import ANY, patch

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import clip_retention, preview_cache, storage_quota
from web.api.auth import UserContext
from web.api.distributed import SharedLock
from web.api.org_isolation import set_base_clips_dir
from web.api.routes import preview


def _write_png(path: Path, value: int = 128) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.full((64, 64, 3), value, dtype=np.uint8)
    ok, buf = cv2.imencode(".png", arr)
    assert ok
    path.write_bytes(buf.tobytes())


def _write_file(path: Path, size: int, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))
    return path


def _make_clip(base: Path, org: str, name: str, *, with_output: bool = False) -> Path:
    clip_root = base / org / "proj" / "clips" / name
    _write_png(clip_root / "Frames" / "frame_000000.png")
    _write_png(clip_root / "Frames" / "frame_000001.png")
    if with_output:
        _write_png(clip_root / "Output" / "Comp" / "frame_000000.png")
        _write_png(clip_root / "Output" / "FG" / "frame_000000.png")
    return clip_root


@pytest.fixture
def preview_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import web.api.org_isolation as iso_mod
    import web.api.orgs as orgs_mod
    import web.api.tier_guard as tg_mod
    from web.api import auth as auth_mod

    orgs_mod._org_store = None
    set_base_clips_dir(str(tmp_path))
    preview.set_clips_dir(str(tmp_path))
    monkeypatch.setattr(iso_mod, "AUTH_ENABLED", True)
    monkeypatch.setattr(tg_mod, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth_mod, "AUTH_ENABLED", False)

    app = FastAPI()
    app.include_router(preview.router)
    yield tmp_path, TestClient(app)

    orgs_mod._org_store = None


def _fake_scan(clips_dir: str):
    class _Clip:
        def __init__(self, name: str, root_path: str):
            self.name = name
            self.root_path = root_path

    return [_Clip(p.name, str(p)) for p in Path(clips_dir).glob("*/clips/*") if p.is_dir()]


def test_thumbnail_stored_separately_and_survives_sweep(preview_app: tuple[Path, TestClient]):
    base, client = preview_app
    clip_root = _make_clip(base, "org_a", "shot1", with_output=True)
    user = UserContext(user_id="u1", email="u1@example.test", tier="member", org_ids=["org_a"])

    class _Svc:
        def scan_clips(self, d):
            return _fake_scan(d)

    with (
        patch("web.api.routes.preview.get_service", return_value=_Svc()),
        patch("web.api.org_isolation.get_current_user", return_value=user),
        patch("web.api.org_isolation.get_org_store") as mock_store,
    ):
        mock_store.return_value.is_member.return_value = True
        r_thumb = client.get("/api/preview/shot1/comp/0?max=512&fmt=jpg", headers={"X-Org-Id": "org_a"})
        r_frame = client.get("/api/preview/shot1/input/1?max=512", headers={"X-Org-Id": "org_a"})
    assert r_thumb.status_code == 200
    assert r_frame.status_code == 200

    thumbs = list((clip_root / ".preview_cache" / "_thumbs" / "comp").glob("*.jpg"))
    non_thumbs = list((clip_root / ".preview_cache" / "input").glob("*/*/*.webp"))
    assert len(thumbs) == 1
    assert len(non_thumbs) == 1

    # Age both well past TTL and enforce a tiny cap.
    old = time.time() - 30 * 86400
    os.utime(thumbs[0], (old, old))
    os.utime(non_thumbs[0], (old, old))

    res = preview_cache.sweep_preview_cache(str(base), now=time.time(), ttl_seconds=60, max_bytes=1)
    assert res.expired_removed == 1
    assert thumbs[0].is_file()
    assert not non_thumbs[0].exists()
    # Empty rev/tier/pass dirs collapsed while _thumbs stays intact.
    assert not (clip_root / ".preview_cache" / "input").exists()


def test_ttl_expires_old_and_keeps_recent(tmp_path: Path):
    clip = _make_clip(tmp_path, "org_a", "shot_ttl")
    now = 1_700_000_000.0
    ttl = 7 * 86400.0
    old_f = _write_file(clip / ".preview_cache" / "input" / "r1" / "720" / "000001.webp", 100, now - ttl - 10)
    new_f = _write_file(clip / ".preview_cache" / "input" / "r1" / "720" / "000002.webp", 100, now - 60)

    res = preview_cache.sweep_preview_cache(str(tmp_path), now=now, ttl_seconds=ttl, max_bytes=None)
    assert res.expired_removed == 1
    assert res.bytes_freed == 100
    assert not old_f.exists()
    assert new_f.is_file()


def test_lru_cap_evicts_oldest_until_under_90_percent(tmp_path: Path):
    clip = _make_clip(tmp_path, "org_a", "shot_cap")
    now = 1_700_000_000.0
    f1 = _write_file(clip / ".preview_cache" / "input" / "r1" / "720" / "000001.webp", 40, now - 500)
    f2 = _write_file(clip / ".preview_cache" / "input" / "r1" / "720" / "000002.webp", 40, now - 400)
    f3 = _write_file(clip / ".preview_cache" / "input" / "r1" / "720" / "000003.webp", 40, now - 300)
    mp4 = _write_file(tmp_path / ".cache" / "preview_videos" / "shot_cap_input_0123456789ab.mp4", 40, now - 200)
    thumb = _write_file(clip / ".preview_cache" / "_thumbs" / "input" / "r1.webp", 500, now - 9999)

    # Total non-thumb = 160, cap = 100, 90% target = 90 -> evict oldest two (80 left).
    res = preview_cache.sweep_preview_cache(str(tmp_path), now=now, ttl_seconds=None, max_bytes=100)
    assert res.lru_removed == 2
    assert res.remaining_bytes == 80
    assert not f1.exists()
    assert not f2.exists()
    assert f3.is_file()
    assert mp4.is_file()
    assert thumb.is_file()


def test_cache_hit_bumps_mtime_rate_limited(preview_app: tuple[Path, TestClient]):
    base, client = preview_app
    clip_root = _make_clip(base, "org_a", "shot_touch")
    user = UserContext(user_id="u1", email="u1@example.test", tier="member", org_ids=["org_a"])

    class _Svc:
        def scan_clips(self, d):
            return _fake_scan(d)

    with (
        patch("web.api.routes.preview.get_service", return_value=_Svc()),
        patch("web.api.org_isolation.get_current_user", return_value=user),
        patch("web.api.org_isolation.get_org_store") as mock_store,
    ):
        mock_store.return_value.is_member.return_value = True
        r1 = client.get("/api/preview/shot_touch/input/1?max=720", headers={"X-Org-Id": "org_a"})
        assert r1.status_code == 200
        cached = next((clip_root / ".preview_cache" / "input").glob("*/720/000001.webp"))

        # Backdate beyond 1h -> hit bumps mtime.
        stale = time.time() - 7200
        os.utime(cached, (stale, stale))
        r2 = client.get("/api/preview/shot_touch/input/1?max=720", headers={"X-Org-Id": "org_a"})
        assert r2.status_code == 200
        bumped = cached.stat().st_mtime
        assert bumped > stale + 3600

        # Immediate second hit does not touch again.
        with patch("web.api.preview_cache.os.utime") as mock_utime:
            r3 = client.get("/api/preview/shot_touch/input/1?max=720", headers={"X-Org-Id": "org_a"})
        assert r3.status_code == 200
        mock_utime.assert_not_called()

    # Concurrent removal between read attempt and open falls back to regenerating.
    orig_open = open

    def _vanish_once(path, mode="r", *args, **kwargs):
        if str(path) == str(cached) and mode == "rb":
            raise FileNotFoundError("evicted")
        return orig_open(path, mode, *args, **kwargs)

    with (
        patch("web.api.routes.preview.get_service", return_value=_Svc()),
        patch("web.api.org_isolation.get_current_user", return_value=user),
        patch("web.api.org_isolation.get_org_store") as mock_store,
        patch("builtins.open", side_effect=_vanish_once),
    ):
        mock_store.return_value.is_member.return_value = True
        r4 = client.get("/api/preview/shot_touch/input/1?max=720", headers={"X-Org-Id": "org_a"})
    assert r4.status_code == 200


def test_orphan_mp4_removed_and_live_kept(tmp_path: Path):
    _make_clip(tmp_path, "org_a", "live_clip")
    now = 1_700_000_000.0
    vdir = tmp_path / ".cache" / "preview_videos"
    live_mp4 = _write_file(vdir / "live_clip_input_aaaaaaaaaaaa.mp4", 50, now - 60)
    young_unknown = _write_file(vdir / "new_gone_comp_cccccccccccc.mp4", 50, now - 3600)
    orphan_mp4 = _write_file(vdir / "gone_clip_comp_bbbbbbbbbbbb.mp4", 50, now - 86400 - 10)
    dl_zip = _write_file(vdir / "downloads" / "orgkey" / "dl_123.zip", 50, now - 99999)

    res = preview_cache.sweep_preview_cache(str(tmp_path), now=now, ttl_seconds=7 * 86400, max_bytes=None)
    assert res.orphan_videos_removed == 1
    assert not orphan_mp4.exists()
    assert young_unknown.is_file()
    assert live_mp4.is_file()
    assert dl_zip.is_file()


def test_mp4_underscore_pass_tokens_and_shared_clip_names(tmp_path: Path):
    import shutil

    _make_clip(tmp_path, "org_a", "foo_comp_x")
    clip_p1 = tmp_path / "org_a" / "proj1" / "clips" / "shared"
    clip_p2 = tmp_path / "org_a" / "proj2" / "clips" / "shared"
    _write_png(clip_p1 / "Frames" / "frame_000000.png")
    _write_png(clip_p2 / "Frames" / "frame_000000.png")

    now = 1_700_000_000.0
    old = now - 86400 * 2
    vdir = tmp_path / ".cache" / "preview_videos"
    tricky = _write_file(vdir / "foo_comp_x_comp_0123456789ab.mp4", 50, old)
    shared = _write_file(vdir / "shared_input_fedcba987654.mp4", 50, old)

    res1 = preview_cache.sweep_preview_cache(str(tmp_path), now=now, ttl_seconds=None, max_bytes=None)
    assert res1.orphan_videos_removed == 0
    assert tricky.is_file()
    assert shared.is_file()

    # Removing one project keeps the shared MP4 while the other exists.
    shutil.rmtree(clip_p1)
    res2 = preview_cache.sweep_preview_cache(str(tmp_path), now=now, ttl_seconds=None, max_bytes=None)
    assert res2.orphan_videos_removed == 0
    assert shared.is_file()

    # Once both are gone and past grace, it is removed as an orphan.
    shutil.rmtree(clip_p2)
    res3 = preview_cache.sweep_preview_cache(str(tmp_path), now=now, ttl_seconds=None, max_bytes=None)
    assert res3.orphan_videos_removed == 1
    assert not shared.exists()
    assert tricky.is_file()


def test_remove_output_preview_caches_rejects_symlinks_and_outside_base(tmp_path: Path):
    base = tmp_path / "clips_base"
    outside = tmp_path / "outside"
    victim = _write_file(outside / "comp" / "r1" / "720" / "000001.webp", 25, time.time())

    # Symlinked clip root pointing outside base.
    sym_clip = base / "org_a" / "proj" / "clips" / "sym_clip"
    sym_clip.parent.mkdir(parents=True, exist_ok=True)
    outside_clip = outside / "real_clip"
    outside_victim = _write_file(
        outside_clip / ".preview_cache" / "comp" / "r1" / "720" / "000001.webp", 25, time.time()
    )
    sym_clip.symlink_to(outside_clip)
    assert preview_cache.remove_output_preview_caches(str(sym_clip), base_clips_dir=str(base)) == 0
    assert outside_victim.is_file()

    # Real clip root with symlinked .preview_cache pointing outside.
    real_clip = _make_clip(base, "org_a", "real_with_sym_cache", with_output=True)
    (real_clip / ".preview_cache").symlink_to(outside)
    assert preview_cache.remove_output_preview_caches(str(real_clip), base_clips_dir=str(base)) == 0
    assert victim.is_file()

    # Real clip root outside base_clips_dir is refused.
    assert preview_cache.remove_output_preview_caches(str(outside_clip), base_clips_dir=str(base)) == 0
    assert outside_victim.is_file()


def test_outputs_retention_removes_output_caches_keeps_input_thumb(tmp_path: Path):
    clip = _make_clip(tmp_path, "org_a", "shot_ret", with_output=True)
    comp_cache = _write_file(clip / ".preview_cache" / "comp" / "r1" / "720" / "000001.webp", 10, time.time())
    fg_thumb = _write_file(clip / ".preview_cache" / "_thumbs" / "fg" / "r1.webp", 10, time.time())
    input_cache = _write_file(clip / ".preview_cache" / "input" / "r1" / "720" / "000001.webp", 10, time.time())
    input_thumb = _write_file(clip / ".preview_cache" / "_thumbs" / "input" / "r1.webp", 10, time.time())

    freed = clip_retention._delete_clip_outputs(str(clip))
    assert freed > 0
    assert not (clip / "Output").exists()
    assert not comp_cache.exists()
    assert not fg_thumb.exists()
    assert input_cache.is_file()
    assert input_thumb.is_file()


def test_storage_quota_skips_cache_dirs(tmp_path: Path):
    clip = _make_clip(tmp_path, "org_q", "shot_q")
    _write_file(clip / ".preview_cache" / "input" / "r1" / "720" / "000001.webp", 10_000, time.time())
    _write_file(tmp_path / "org_q" / ".cache" / "preview_videos" / "shot_q_input_aaaaaaaaaaaa.mp4", 20_000, time.time())
    expected = sum(p.stat().st_size for p in (clip / "Frames").iterdir())

    set_base_clips_dir(str(tmp_path))
    storage_quota.invalidate_usage_cache("org_q")
    assert storage_quota.get_org_disk_usage("org_q") == expected


def test_env_parsing_defaults_and_disable(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    monkeypatch.delenv("CK_PREVIEW_CACHE_TTL_DAYS", raising=False)
    monkeypatch.delenv("CK_PREVIEW_CACHE_MAX_GB", raising=False)
    assert preview_cache.get_preview_cache_ttl_seconds() == 7 * 86400.0
    assert preview_cache.get_preview_cache_max_bytes() == 20 * 1024**3

    monkeypatch.setenv("CK_PREVIEW_CACHE_TTL_DAYS", "0")
    monkeypatch.setenv("CK_PREVIEW_CACHE_MAX_GB", "-5")
    assert preview_cache.get_preview_cache_ttl_seconds() is None
    assert preview_cache.get_preview_cache_max_bytes() is None

    monkeypatch.setenv("CK_PREVIEW_CACHE_TTL_DAYS", "nope")
    monkeypatch.setenv("CK_PREVIEW_CACHE_MAX_GB", "nan")
    with caplog.at_level("WARNING"):
        assert preview_cache.get_preview_cache_ttl_seconds() == 7 * 86400.0
        assert preview_cache.get_preview_cache_max_bytes() == 20 * 1024**3
    assert "CK_PREVIEW_CACHE_TTL_DAYS" in caplog.text
    assert "CK_PREVIEW_CACHE_MAX_GB" in caplog.text


def test_cleanup_loop_sweeps_even_when_retention_disabled(tmp_path: Path):
    stop_event = threading.Event()
    disabled = clip_retention.RetentionPolicy(enabled=False, check_interval=0)

    def _stop_after_sweep(_base: str, **_kwargs):
        stop_event.set()
        return preview_cache.SweepResult()

    with (
        patch.object(clip_retention, "get_retention_policy", return_value=disabled),
        patch.object(clip_retention, "_acquire_lock", return_value="tok"),
        patch.object(clip_retention, "_release_lock") as mock_release,
        patch("web.api.preview_cache.sweep_preview_cache_configured", side_effect=_stop_after_sweep) as mock_sweep,
    ):
        clip_retention.cleanup_loop(str(tmp_path), stop_event)

    mock_sweep.assert_called_once_with(str(tmp_path), should_stop=ANY)
    mock_release.assert_called_once_with("tok")


def _held_elsewhere(key: str):
    """Hold the encode lock from another thread, as an encoding request would."""
    taken, done = threading.Event(), threading.Event()

    def _hold():
        with SharedLock(f"encode:{key}"):
            taken.set()
            done.wait(10)

    thread = threading.Thread(target=_hold)
    thread.start()
    assert taken.wait(5)

    def _release():
        done.set()
        thread.join()

    return _release


@pytest.mark.parametrize("action", ["clear", "sweep"])
def test_videos_being_encoded_are_kept(tmp_path: Path, action: str):
    vdir = tmp_path / ".cache" / "preview_videos"
    old = time.time() - 30 * 86400
    held = [
        _write_file(vdir / "shot_input_0123456789ab.mp4", 10, old),
        _write_file(vdir / f"shot_input_0123456789ab.{'c' * 32}.part.mp4", 20, old),
    ]
    free = _write_file(vdir / "shot_input_ba9876543210.mp4", 40, old)

    release = _held_elsewhere("0123456789ab")
    try:
        if action == "clear":
            res = preview_cache.clear_preview_cache(str(tmp_path))
        else:
            res = preview_cache.sweep_preview_cache(str(tmp_path), ttl_seconds=60, max_bytes=1)
    finally:
        release()

    assert all(p.is_file() for p in held) and not free.exists()
    assert (res.video_files, res.video_bytes, res.remaining_bytes, res.failed_removals) == (2, 30, 30, 0)


def test_fresh_part_files_are_left_alone(tmp_path: Path):
    vdir = tmp_path / ".cache" / "preview_videos"
    fresh = _write_file(vdir / f"shot_input_0123456789ab.{'c' * 32}.part.mp4", 10, time.time())
    stale = _write_file(vdir / f"shot_input_ba9876543210.{'d' * 32}.part.mp4", 10, time.time() - 7200)

    preview_cache.clear_preview_cache(str(tmp_path))

    assert fresh.is_file() and not stale.exists()
