"""Folder deletes and clip moves never delete, overwrite, nest or mix up clips."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import project as project_mod
from backend.clip_state import scan_clips_dir
from web.api import clip_retention, deps
from web.api.routes import clips as clips_routes
from web.api.routes import projects as projects_routes


@pytest.fixture
def root(tmp_path, monkeypatch):
    base = tmp_path / "projects"
    base.mkdir()
    service = SimpleNamespace(scan_clips=lambda d: scan_clips_dir(d, allow_standalone_videos=False))
    monkeypatch.setattr(clips_routes, "get_service", lambda: service)
    monkeypatch.setattr(deps, "get_queue", lambda: SimpleNamespace(running_jobs=[]))
    for module in (clips_routes, projects_routes):
        monkeypatch.setattr(module, "resolve_clips_dir", lambda request: str(base))
    monkeypatch.setattr(clips_routes, "resolve_org_id", lambda request: None)
    return base


def _clip(root, project, name, folder=None, mark="x"):
    """A clip with a source, a result and a marker, all carrying *mark*."""
    base = root / project
    (base / "clips").mkdir(parents=True, exist_ok=True)
    clip = (base / "folders" / folder if folder else base / "clips") / name
    for rel in ("Frames/f_0001.png", "Output/Comp/f_0001.png", ".marker"):
        (clip / rel).parent.mkdir(parents=True, exist_ok=True)
        (clip / rel).write_text(mark)
    return clip


def _tree(root):
    return {
        str(p.relative_to(root)): p.read_text()
        for p in root.rglob("*")
        if p.is_file() and p.suffix != ".json" and p.name != ".ck-retention"
    }


def _refused(status, call, *args, **kwargs):
    with pytest.raises(HTTPException) as caught:
        call(*args, **kwargs)
    assert caught.value.status_code == status, caught.value.detail
    return caught.value.detail


def _delete_folder(project="p", folder="f"):
    return projects_routes.delete_folder(project, folder, None)


def _move(name, target, **kwargs):
    return clips_routes.move_clip(name, target, None, **kwargs)


def test_folder_delete_moves_the_clips_out(root):
    _clip(root, "p", "a", folder="f")
    _delete_folder()
    assert (root / "p/clips/a/Output/Comp/f_0001.png").is_file()
    assert (root / "p/clips/a/.marker").is_file()
    assert not (root / "p/folders/f").exists()


def test_folder_delete_keeps_both_clips_of_one_name(root):
    _clip(root, "p", "a", mark="loose")
    _clip(root, "p", "a", folder="f", mark="foldered")
    _clip(root, "p", "b", folder="f")
    before = _tree(root)
    assert "'a'" in _refused(409, _delete_folder)
    assert _tree(root) == before


@pytest.mark.parametrize("make", ["file", "symlink"])
def test_folder_delete_keeps_what_is_not_a_clip(root, tmp_path, make):
    _clip(root, "p", "a", folder="f")
    extra = root / "p/folders/f/notes.txt"
    if make == "file":
        extra.write_text("mine")
    else:
        extra.symlink_to(tmp_path)
    assert "notes.txt" in _refused(409, _delete_folder)
    assert extra.exists() and (root / "p/folders/f/a/.marker").is_file()


def test_folder_delete_with_only_hidden_junk(root):
    _clip(root, "p", "b")
    (root / "p/folders/f").mkdir(parents=True)
    (root / "p/folders/f/.DS_Store").write_text("junk")
    _delete_folder()
    assert not (root / "p/folders/f").exists()


def test_folder_delete_that_fails_halfway_changes_nothing(root, monkeypatch):
    for name in ("a", "b", "c"):
        _clip(root, "p", name, folder="f", mark=name)
    before = _tree(root)
    real_rename = os.rename
    calls = []

    def rename(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise PermissionError(13, "Permission denied")
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", rename)
    _refused(500, _delete_folder)
    assert _tree(root) == before


@pytest.mark.parametrize("project, folder", [("p", ".."), ("p", "."), ("..", "f"), ("p", "linked")])
def test_folder_delete_refuses_bad_names(root, tmp_path, project, folder):
    _clip(root, "p", "a")
    _clip(root, "p", "b", folder="f")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/keep.txt").write_text("keep")
    (root / "p/folders/linked").symlink_to(tmp_path / "outside")
    before = _tree(root)
    _refused(404, _delete_folder, project, folder)
    assert _tree(root) == before


def test_running_job_blocks_folder_delete_and_move(root, monkeypatch):
    _clip(root, "p", "a", folder="f")
    (root / "p/folders/g").mkdir(parents=True)
    queue = SimpleNamespace(running_jobs=[SimpleNamespace(clip_name="a", org_id=None)])
    monkeypatch.setattr(deps, "get_queue", lambda: queue)
    before = _tree(root)
    assert "processed" in _refused(409, _delete_folder)
    assert "processed" in _refused(409, _move, "a", "p", target_folder="g")
    assert _tree(root) == before


def test_move_into_and_out_of_folders(root):
    _clip(root, "p", "a")
    _clip(root, "p", "b")
    for folder in ("f", "g"):
        (root / "p/folders" / folder).mkdir(parents=True)
    _move("a", "p", target_folder="f")
    assert (root / "p/folders/f/a/.marker").is_file()
    _move("a", "p", target_folder="g")
    assert (root / "p/folders/g/a/.marker").is_file()
    _move("a", "p")
    assert (root / "p/clips/a/.marker").is_file()
    _move("a", "p")  # already there
    assert sorted(p.name for p in (root / "p/clips").iterdir()) == ["a", "b"]


@pytest.mark.parametrize("target, folder", [("q", None), ("q", "f"), ("p", None)])
def test_move_onto_a_taken_name_is_refused(root, target, folder):
    _clip(root, "p", "a", folder="src", mark="mine")
    if target == "p":
        _clip(root, "p", "a", mark="theirs")
    else:
        _clip(root, "q", "a", folder=folder, mark="theirs")
    before = _tree(root)
    _refused(409, _move, "a", target, target_folder=folder, source_project="p", source_folder="src")
    assert _tree(root) == before


def test_move_never_nests_into_a_directory_without_a_clip(root):
    _clip(root, "p", "a")
    _clip(root, "q", "other")
    (root / "q/clips/a").mkdir()
    _refused(409, _move, "a", "q")
    assert (root / "p/clips/a/.marker").is_file()
    assert not list((root / "q/clips/a").iterdir())


def test_move_takes_the_clip_that_was_named(root):
    _clip(root, "p", "a", mark="p-loose")
    _clip(root, "q", "a", folder="f", mark="q-f")
    _clip(root, "q", "a", folder="g", mark="q-g")
    _clip(root, "r", "other")
    before = _tree(root)
    _refused(409, _move, "a", "r")
    _refused(409, _move, "a", "r", source_project="q")
    assert _tree(root) == before
    _move("a", "r", source_project="q", source_folder="g")
    assert (root / "r/clips/a/.marker").read_text() == "q-g"
    assert (root / "p/clips/a/.marker").read_text() == "p-loose"
    assert (root / "q/folders/f/a/.marker").read_text() == "q-f"


def test_delete_takes_the_clip_that_was_named(root):
    _clip(root, "p", "a")
    _clip(root, "q", "a")
    _refused(409, clips_routes.delete_clip, "a", None)
    clips_routes.delete_clip("a", None, source_project="q", source_folder="")
    assert (root / "p/clips/a/.marker").is_file()
    assert not (root / "q").exists()


def _remove_last_loose_clip(how, root):
    if how == "move":
        _move("a", "q")
    elif how == "delete":
        clips_routes.delete_clip("a", None)
    else:
        clip_retention._delete_clip_full(str(root / "p/clips/a"))


@pytest.mark.parametrize("how", ["move", "delete", "cleanup"])
def test_last_loose_clip_leaving_keeps_folder_clips(root, how):
    _clip(root, "p", "a")
    _clip(root, "p", "kept", folder="f")
    _clip(root, "q", "other")
    _remove_last_loose_clip(how, root)
    assert (root / "p/folders/f/kept/.marker").is_file()
    assert not (root / "p/clips/a").exists()


@pytest.mark.parametrize("name", ["..", "x/y"])
def test_move_to_bad_names_is_refused(root, name):
    _clip(root, "p", "a")
    _refused(404, _move, "a", name)
    _refused(404, _move, "a", "p", target_folder=name)
    assert (root / "p/clips/a/.marker").is_file()


def test_backend_move_takes_the_clip_from_the_named_folder(tmp_path):
    _clip(tmp_path, "p", "a", mark="loose")
    _clip(tmp_path, "p", "a", folder="f", mark="f")
    project = str(tmp_path / "p")
    with pytest.raises(project_mod.AmbiguousClipError):
        project_mod.move_clip_to_folder(project, "a", "g")
    project_mod.move_clip_to_folder(project, "a", "g", source_folder="f")
    assert (tmp_path / "p/folders/g/a/.marker").read_text() == "f"
    assert (tmp_path / "p/clips/a/.marker").read_text() == "loose"
