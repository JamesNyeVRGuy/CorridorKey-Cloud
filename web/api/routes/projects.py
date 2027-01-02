"""Project listing, creation, and management endpoints."""

from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from backend.clip_state import scan_project_clips
from backend.project import (
    _dedupe_path,
    get_display_name,
    has_visible_entries,
    is_v2_project,
    loose_clip_project,
    move_clip_dir,
    move_clip_to_folder,
    projects_root,
    read_project_json,
    set_display_name,
    write_project_json,
)

from ..clip_retention import hold_retention_for_move, load_retention_context
from ..org_isolation import resolve_clips_dir, resolve_org_id
from ..path_security import child_dir
from ..tier_guard import require_member
from .clips import _clip_to_schema, is_processing

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/projects", tags=["projects"], dependencies=[Depends(require_member)])


class FolderSchema(BaseModel):
    name: str
    display_name: str
    clips: list[dict] = []


class ProjectSchema(BaseModel):
    name: str
    display_name: str
    path: str
    clip_count: int
    created: str | None = None
    clips: list[dict] = []  # loose clips (no folder)
    folders: list[FolderSchema] = []


class CreateProjectRequest(BaseModel):
    name: str


class RenameProjectRequest(BaseModel):
    display_name: str


def _serialize_clip(clip, retention_ctx, project_dir: str, project_data: dict) -> dict:
    if retention_ctx is None:
        retention = None
    elif loose_clip_project(clip.root_path):
        retention = retention_ctx.for_clip(clip.root_path, project_dir=project_dir, project_data=project_data)
    else:
        retention = retention_ctx.for_clip(clip.root_path)
    return _clip_to_schema(clip, retention=retention).model_dump()


def _scan_projects(root: str | None = None, *, retention_ctx=None) -> list[ProjectSchema]:
    """Scan the projects directory and return project info."""
    root = root or projects_root()
    if not os.path.isdir(root):
        return []

    projects = []
    for item in sorted(os.listdir(root)):
        item_path = os.path.join(root, item)
        if not os.path.isdir(item_path) or item.startswith(".") or item.startswith("_"):
            continue

        # Only include v2 projects (have clips/ subdir)
        if not is_v2_project(item_path):
            continue

        data = read_project_json(item_path) or {}
        display = data.get("display_name", item)
        created = data.get("created")

        # Scan clips inside the project
        try:
            clips = scan_project_clips(item_path)
        except Exception:
            clips = []

        # Group clips: loose (no folder) vs foldered
        loose = [c for c in clips if not c.folder_name]
        folder_map: dict[str, list] = {}
        for c in clips:
            if c.folder_name:
                folder_map.setdefault(c.folder_name, []).append(c)

        folders = [
            FolderSchema(
                name=fn,
                display_name=fn.replace("_", " "),
                clips=[_serialize_clip(c, retention_ctx, item_path, data) for c in fc],
            )
            for fn, fc in sorted(folder_map.items())
        ]

        projects.append(
            ProjectSchema(
                name=item,
                display_name=display,
                path=item_path,
                clip_count=len(clips),
                created=created,
                clips=[_serialize_clip(c, retention_ctx, item_path, data) for c in loose],
                folders=folders,
            )
        )

    return projects


@router.get("", response_model=list[ProjectSchema])
def list_projects(request: Request):
    clips_dir = resolve_clips_dir(request)
    retention_ctx = load_retention_context(resolve_org_id(request))
    return _scan_projects(clips_dir, retention_ctx=retention_ctx)


@router.post("", response_model=ProjectSchema)
def create_project_endpoint(req: CreateProjectRequest, request: Request):
    """Create a new empty project."""
    root = resolve_clips_dir(request)
    timestamp = datetime.now().strftime("%y%m%d_%H%M%S")

    import re

    name_stem = re.sub(r"[^\w\-]", "_", req.name.strip())
    name_stem = re.sub(r"_+", "_", name_stem).strip("_")[:60]
    folder_name = f"{timestamp}_{name_stem}"

    project_dir, _ = _dedupe_path(root, folder_name)
    clips_dir = os.path.join(project_dir, "clips")
    os.makedirs(clips_dir, exist_ok=True)

    write_project_json(
        project_dir,
        {
            "version": 2,
            "created": datetime.now().isoformat(),
            "display_name": req.name.strip(),
            "clips": [],
        },
    )

    return ProjectSchema(
        name=os.path.basename(project_dir),
        display_name=req.name.strip(),
        path=project_dir,
        clip_count=0,
        created=datetime.now().isoformat(),
    )


@router.patch("/{name}")
def rename_project(name: str, req: RenameProjectRequest, request: Request):
    """Rename a project's display name."""
    root = resolve_clips_dir(request)
    project_dir = child_dir(root, name, "Project")
    if not os.path.isdir(project_dir):
        raise HTTPException(status_code=404, detail=f"Project '{name}' not found")

    set_display_name(project_dir, req.display_name.strip())
    return {"status": "ok", "display_name": req.display_name.strip()}


@router.delete("/{name}")
def delete_project(name: str, request: Request):
    """Delete a project and all its clips."""
    root = resolve_clips_dir(request)
    project_dir = child_dir(root, name, "Project")

    if not os.path.isdir(project_dir):
        raise HTTPException(status_code=404, detail=f"Project '{name}' not found")

    # Safety check
    abs_root = os.path.abspath(root)
    abs_proj = os.path.abspath(project_dir)
    if not abs_proj.startswith(abs_root + os.sep):
        raise HTTPException(status_code=403, detail="Project path outside projects directory")

    try:
        shutil.rmtree(project_dir)
        logger.info(f"Deleted project: {project_dir}")
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to delete") from e

    return {"status": "deleted", "name": name}


# --- Folders ---


class CreateFolderRequest(BaseModel):
    name: str


@router.post("/{project_name}/folders")
def create_folder_endpoint(project_name: str, req: CreateFolderRequest, request: Request):
    """Create a folder inside a project."""
    from backend.project import create_folder

    root = resolve_clips_dir(request)
    project_dir = child_dir(root, project_name, "Project")
    if not os.path.isdir(project_dir):
        raise HTTPException(status_code=404, detail=f"Project '{project_name}' not found")
    folder_path = create_folder(project_dir, req.name.strip())
    folder_name = os.path.basename(folder_path)
    return {"name": folder_name, "display_name": folder_name.replace("_", " "), "clips": []}


def _check_folder_can_be_emptied(request: Request, project_dir: str, folder_path: str) -> None:
    """Refuse before anything moves, so a folder delete is all or nothing."""
    with os.scandir(folder_path) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            if entry.name.startswith("."):
                continue
            if entry.is_symlink() or not entry.is_dir():
                problem = f"'{entry.name}' in this folder is not a clip."
            elif os.path.lexists(os.path.join(project_dir, "clips", entry.name)):
                problem = f"A clip named '{entry.name}' is already outside this folder. Move or delete one first."
            elif is_processing(request, entry.name) or is_processing(request, get_display_name(entry.path)):
                problem = f"'{entry.name}' is being processed. Try again when the job is done."
            else:
                continue
            raise HTTPException(status_code=409, detail=f"{problem} The folder was not deleted.")


def _folder_emptier(folder_name: str):
    """Like move_clip_to_folder for clips of this folder. A failure puts the moved clips back."""
    moved: list[tuple[str, str]] = []

    def move(project_dir: str, clip_name: str, target_folder: str | None) -> None:
        old_path = os.path.join(project_dir, "folders", folder_name, clip_name)
        try:
            new_path = move_clip_to_folder(project_dir, clip_name, target_folder, source_folder=folder_name)
        except (OSError, ValueError) as e:
            logger.error(f"Could not move '{clip_name}' out of folder '{folder_name}': {e}")
            for path, back_to in reversed(moved):
                try:
                    os.makedirs(os.path.dirname(back_to), exist_ok=True)
                    move_clip_dir(path, back_to)
                except OSError:
                    logger.error(f"Could not move {path} back to {back_to}", exc_info=True)
            raise HTTPException(
                status_code=500, detail=f"Could not move '{clip_name}'. The folder was not deleted."
            ) from e
        moved.append((new_path, old_path))

    return move


@router.delete("/{project_name}/folders/{folder_name}")
def delete_folder(project_name: str, folder_name: str, request: Request):
    """Delete a folder. Clips inside are moved to loose clips/."""
    root = resolve_clips_dir(request)
    project_dir = child_dir(root, project_name, "Project")
    folder_path = child_dir(os.path.join(project_dir, "folders"), folder_name, "Folder")
    if not os.path.isdir(folder_path) or os.path.islink(folder_path):
        raise HTTPException(status_code=404, detail=f"Folder '{folder_name}' not found")
    _check_folder_can_be_emptied(request, project_dir, folder_path)
    # In this function the move takes the clip from this folder and can be undone.
    move_clip_to_folder = _folder_emptier(folder_name)
    # Move all clips inside to loose clips/ first
    for item in os.listdir(folder_path):
        item_path = os.path.join(folder_path, item)
        if os.path.isdir(item_path) and not item.startswith("."):
            hold_retention_for_move(item_path)
            move_clip_to_folder(project_dir, item, None)
    # Remove the now-empty folder
    if os.path.isdir(folder_path):
        if has_visible_entries(folder_path):
            raise HTTPException(status_code=409, detail="The folder is not empty, so it was not deleted.")
        shutil.rmtree(folder_path)
    return {"status": "deleted"}
