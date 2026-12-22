"""v2 loads weights from the same location the node weight sync writes to."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from backend import v2_engine
from web.node import weight_sync


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("CK_WEIGHTS_DIR", raising=False)
    monkeypatch.delenv("CK_VMS_DIR", raising=False)


def test_default_is_repo_root():
    paths = v2_engine.build_runtime_paths()
    root = Path(v2_engine.BASE_DIR).resolve()
    assert paths.foundation_stats.parent == root / "weights"
    assert paths.cradio_dir == root / "vfms" / "cradio" / "C-RADIOv4-SO400M"


def test_weights_dir_env_is_honoured(tmp_path, monkeypatch):
    monkeypatch.setenv("CK_WEIGHTS_DIR", str(tmp_path))
    paths = v2_engine.build_runtime_paths()
    root = tmp_path.resolve()
    assert paths.package_root == Path(v2_engine.BASE_DIR).resolve()
    assert paths.weights.parent == root / "weights"
    assert paths.foundation_stats.parent == root / "weights"
    assert paths.rvm_ckpt.parent == root / "vfms" / "rvm"
    assert paths.moge_checkpoint.parent == root / "vfms" / "moge"
    assert paths.cradio_dir == root / "vfms" / "cradio" / "C-RADIOv4-SO400M"


def test_vms_dir_env_is_honoured(tmp_path, monkeypatch):
    monkeypatch.setenv("CK_VMS_DIR", str(tmp_path))
    paths = v2_engine.build_runtime_paths()
    root = tmp_path.resolve()
    assert paths.rvm_ckpt.parent == root / "rvm"
    assert paths.moge_checkpoint.parent == root / "moge"
    assert paths.cradio_dir == root / "cradio" / "C-RADIOv4-SO400M"


def _sync_sets(monkeypatch, tmp_path, with_vms):
    import importlib

    monkeypatch.setenv("CK_WEIGHTS_DIR", str(tmp_path / "w"))
    if with_vms:
        monkeypatch.setenv("CK_VMS_DIR", str(tmp_path / "v"))
    try:
        importlib.reload(weight_sync)
        return dict(weight_sync.WEIGHT_SETS_V2)
    finally:
        monkeypatch.undo()
        importlib.reload(weight_sync)


@pytest.mark.parametrize("with_vms", [False, True])
def test_sync_targets_match_runtime_paths(tmp_path, monkeypatch, with_vms):
    sets = _sync_sets(monkeypatch, tmp_path, with_vms)
    monkeypatch.setenv("CK_WEIGHTS_DIR", str(tmp_path / "w"))
    if with_vms:
        monkeypatch.setenv("CK_VMS_DIR", str(tmp_path / "v"))
    paths = v2_engine.build_runtime_paths()
    norm = lambda p: os.path.realpath(str(p))  # noqa: E731
    assert norm(sets["corridorkey2"]) == norm(paths.foundation_stats.parent)
    assert norm(sets["cradio"]) == norm(paths.cradio_dir)
    assert norm(sets["moge"]) == norm(paths.moge_checkpoint.parent)
    assert norm(sets["rvm"]) == norm(paths.rvm_ckpt.parent)
