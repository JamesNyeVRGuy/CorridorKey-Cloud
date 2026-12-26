"""Tests verifying mutating SharedLock holders abort cleanly when ownership is lost."""

from __future__ import annotations

import io
import json
import logging
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import fakeredis
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.api import distributed
from web.api.distributed import SharedLock
from web.api.routes import clips as clips_routes
from web.api.routes import preview as preview_routes
from web.api.routes import system as system_routes


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _png_bytes(fill: int = 128) -> bytes:
    ok, encoded = cv2.imencode(".png", np.full((8, 8), fill, dtype=np.uint8))
    assert ok
    return encoded.tobytes()


@pytest.fixture
def replicas(monkeypatch: pytest.MonkeyPatch):
    """Two Redis clients backed by one server, representing two API replicas."""
    server = fakeredis.FakeServer()
    mine = fakeredis.FakeRedis(server=server, decode_responses=True)
    other = fakeredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr(distributed, "shared_client", lambda: mine)
    monkeypatch.setattr(preview_routes, "shared_client", lambda: mine)
    return mine, other


def _flush_and_wait_lost(other: fakeredis.FakeRedis, lock: SharedLock, winner_status: dict | None = None) -> SharedLock:
    """Flush Redis as if it restarted, let another replica take the lock, and wait until loss is observed."""
    other.flushall()
    winner = SharedLock(lock.name, ttl=5.0, client=other)
    assert winner.acquire(blocking=False)
    if winner_status is not None:
        other.set(winner_status["key"], json.dumps(winner_status["value"]))
    assert _wait_for(lambda: lock.lost), "expected holder lock to detect lost ownership after Redis flush"
    return winner


def _make_clip_app(router) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


def _disable_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    import web.api.auth as auth_mod
    import web.api.org_isolation as iso_mod
    import web.api.tier_guard as tg_mod

    monkeypatch.setattr(auth_mod, "AUTH_ENABLED", False)
    monkeypatch.setattr(iso_mod, "AUTH_ENABLED", False)
    monkeypatch.setattr(tg_mod, "AUTH_ENABLED", False)


class TestPreviewLockLoss:
    def _setup_preview(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, str]:
        _disable_auth(monkeypatch)
        clips_dir = tmp_path / "clips"
        clip_root = clips_dir / "shot1"
        frames_dir = clip_root / "Frames"
        frames_dir.mkdir(parents=True)
        (frames_dir / "frame_000000.png").write_bytes(_png_bytes(100))

        preview_routes.set_clips_dir(str(clips_dir))
        monkeypatch.setattr(preview_routes, "_ffmpeg_available", lambda: True)
        monkeypatch.setattr(preview_routes, "resolve_clips_dir", lambda _request: str(clips_dir))
        monkeypatch.setattr(
            preview_routes,
            "get_service",
            lambda: SimpleNamespace(scan_clips=lambda _d: [SimpleNamespace(name="shot1", root_path=str(clip_root))]),
        )
        key = preview_routes._cache_key(str(clip_root), "input")
        cache_path = Path(preview_routes._cache_dir) / f"shot1_input_{key}.mp4"
        return clip_root, cache_path, key

    def test_encode_aborts_with_503_and_preserves_winner_state(
        self, tmp_path: Path, replicas, monkeypatch: pytest.MonkeyPatch
    ):
        mine, other = replicas
        _clip_root, cache_path, key = self._setup_preview(tmp_path, monkeypatch)
        held_locks: list[SharedLock] = []
        winner_holder: list[SharedLock] = []
        winner_progress = {"status": "encoding", "current": 1, "total": 1}

        def fast_encode_lock(k: str) -> SharedLock:
            lock = SharedLock(f"encode:{k}", ttl=0.2, client=mine)
            held_locks.append(lock)
            return lock

        def fake_run_ffmpeg(cmd, read, write, timeout=300):
            output_path = Path(cmd[-1])
            output_path.write_bytes(b"stale-replica-mp4")
            winner = _flush_and_wait_lost(
                other,
                held_locks[-1],
                winner_status={"key": preview_routes._progress_key(key), "value": winner_progress},
            )
            winner_holder.append(winner)
            cache_path.write_bytes(b"winner-replica-mp4")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        monkeypatch.setattr(preview_routes, "_encode_lock", fast_encode_lock)
        monkeypatch.setattr(preview_routes.media_sandbox, "run_ffmpeg", fake_run_ffmpeg)

        client = TestClient(_make_clip_app(preview_routes.router))
        resp = client.get("/api/preview/shot1/input/video")

        try:
            assert resp.status_code == 503
            assert resp.headers.get("retry-after") == "5"
            assert cache_path.read_bytes() == b"winner-replica-mp4"
            assert json.loads(other.get(preview_routes._progress_key(key))) == winner_progress
            assert list(Path(preview_routes._cache_dir).glob("*.part.mp4")) == []
            assert winner_holder[0].locked()
        finally:
            for winner in winner_holder:
                winner.release()

    def test_encode_does_not_overwrite_winner_progress_on_failure_after_lock_loss(
        self, tmp_path: Path, replicas, monkeypatch: pytest.MonkeyPatch
    ):
        mine, other = replicas
        _clip_root, cache_path, key = self._setup_preview(tmp_path, monkeypatch)
        held_locks: list[SharedLock] = []
        winner_holder: list[SharedLock] = []
        winner_progress = {"status": "stitching", "current": 1, "total": 1}

        def fast_encode_lock(k: str) -> SharedLock:
            lock = SharedLock(f"encode:{k}", ttl=0.2, client=mine)
            held_locks.append(lock)
            return lock

        def failing_run_ffmpeg(cmd, read, write, timeout=300):
            winner = _flush_and_wait_lost(
                other,
                held_locks[-1],
                winner_status={"key": preview_routes._progress_key(key), "value": winner_progress},
            )
            winner_holder.append(winner)
            return subprocess.CompletedProcess(cmd, 1, b"", b"ffmpeg boom")

        monkeypatch.setattr(preview_routes, "_encode_lock", fast_encode_lock)
        monkeypatch.setattr(preview_routes.media_sandbox, "run_ffmpeg", failing_run_ffmpeg)

        client = TestClient(_make_clip_app(preview_routes.router))
        resp = client.get("/api/preview/shot1/input/video")

        try:
            assert resp.status_code == 500
            assert not cache_path.exists()
            assert json.loads(other.get(preview_routes._progress_key(key))) == winner_progress
            assert winner_holder[0].locked()
        finally:
            for winner in winner_holder:
                winner.release()


class TestClipsAlphaHintLockLoss:
    def _setup_clip(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, bytes]:
        _disable_auth(monkeypatch)
        clip_root = tmp_path / "shot1"
        hint_dir = clip_root / "AlphaHint"
        hint_dir.mkdir(parents=True)
        existing_bytes = _png_bytes(42)
        (hint_dir / "000000.png").write_bytes(existing_bytes)
        (hint_dir / ".alpha_hint.json").write_text(json.dumps({"kind": "image"}), encoding="utf-8")

        clip = SimpleNamespace(name="shot1", root_path=str(clip_root))
        monkeypatch.setattr(clips_routes, "resolve_clips_dir", lambda _request: str(tmp_path))
        monkeypatch.setattr(clips_routes, "get_service", lambda: SimpleNamespace(scan_clips=lambda _d: [clip]))
        return clip_root, existing_bytes

    def _losing_clip_lock(self, mine: fakeredis.FakeRedis, other: fakeredis.FakeRedis, winners: list[SharedLock]):
        class _LosingLock(SharedLock):
            def __enter__(self):
                super().__enter__()
                winners.append(_flush_and_wait_lost(other, self))
                return self

        def factory(root: str) -> SharedLock:
            base = SharedLock(f"clip:{root}", ttl=0.2, client=mine)
            return _LosingLock(base.name, ttl=0.2, client=mine)

        return factory

    def test_upload_alpha_hint_aborts_with_503_when_lock_lost(
        self, tmp_path: Path, replicas, monkeypatch: pytest.MonkeyPatch
    ):
        mine, other = replicas
        clip_root, existing_bytes = self._setup_clip(tmp_path, monkeypatch)
        winners: list[SharedLock] = []
        monkeypatch.setattr(clips_routes, "_clip_lock", self._losing_clip_lock(mine, other, winners))

        client = TestClient(_make_clip_app(clips_routes.router))
        resp = client.post(
            "/api/clips/shot1/alpha-hint",
            files={"file": ("hint.png", io.BytesIO(_png_bytes(220)), "image/png")},
        )

        try:
            assert resp.status_code == 503
            assert resp.headers.get("retry-after") == "5"
            assert (clip_root / "AlphaHint" / "000000.png").read_bytes() == existing_bytes
            assert winners[0].locked()
        finally:
            for winner in winners:
                winner.release()

    def test_delete_alpha_hint_aborts_with_503_when_lock_lost(
        self, tmp_path: Path, replicas, monkeypatch: pytest.MonkeyPatch
    ):
        mine, other = replicas
        clip_root, existing_bytes = self._setup_clip(tmp_path, monkeypatch)
        winners: list[SharedLock] = []
        monkeypatch.setattr(clips_routes, "_clip_lock", self._losing_clip_lock(mine, other, winners))

        client = TestClient(_make_clip_app(clips_routes.router))
        resp = client.delete("/api/clips/shot1/alpha-hint")

        try:
            assert resp.status_code == 503
            assert resp.headers.get("retry-after") == "5"
            assert (clip_root / "AlphaHint" / "000000.png").read_bytes() == existing_bytes
            assert winners[0].locked()
        finally:
            for winner in winners:
                winner.release()


class TestSystemDownloadLockLoss:
    @pytest.mark.parametrize(
        "outcome",
        [
            subprocess.CompletedProcess(["dl"], 0, "", ""),
            subprocess.CompletedProcess(["dl"], 1, "", "network error"),
            subprocess.TimeoutExpired(["dl"], 3600),
        ],
        ids=["complete", "failed", "timeout"],
    )
    def test_run_download_skips_status_write_when_lock_lost(
        self, tmp_path: Path, replicas, monkeypatch: pytest.MonkeyPatch, caplog, outcome
    ):
        mine, other = replicas
        held_locks: list[SharedLock] = []
        winners: list[SharedLock] = []
        orig_lock = distributed.SharedLock
        winner_status = {"status": "downloading", "error": None}
        name = "moge"

        def fast_download_lock(lock_name: str, **kwargs) -> SharedLock:
            lock = orig_lock(lock_name, ttl=0.2, client=mine)
            held_locks.append(lock)
            return lock

        def fake_subprocess_run(*args, **kwargs):
            winners.append(
                _flush_and_wait_lost(
                    other,
                    held_locks[-1],
                    winner_status={"key": system_routes._download_key(name), "value": winner_status},
                )
            )
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        monkeypatch.setattr(distributed, "SharedLock", fast_download_lock)
        monkeypatch.setattr(system_routes.subprocess, "run", fake_subprocess_run)

        with caplog.at_level(logging.WARNING, logger=system_routes.logger.name):
            system_routes._run_download(name, ["dl"], str(tmp_path / "weights"))

        try:
            assert json.loads(other.get(system_routes._download_key(name))) == winner_status
            assert any("lock lost" in record.message.lower() for record in caplog.records)
            assert winners[0].locked()
        finally:
            for winner in winners:
                winner.release()
