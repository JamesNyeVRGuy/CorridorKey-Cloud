"""Per-org file isolation (CRKY-10).

Resolves the clips directory based on the authenticated user's org context.
When auth is disabled, returns the base clips dir (backward compatible).
When auth is enabled, scopes to Projects/{org_id}/ for the user's active org.

Usage in routes:
    from ..org_isolation import resolve_clips_dir
    clips_dir = resolve_clips_dir(request)
    clips = service.scan_clips(clips_dir)
"""

from __future__ import annotations

import logging
import os
import re

from fastapi import HTTPException, Request

from .auth import AUTH_ENABLED, get_current_user
from .orgs import get_org_store

logger = logging.getLogger(__name__)

_ORG_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _validate_org_id(org_id: str) -> None:
    if not isinstance(org_id, str) or not org_id:
        raise ValueError("Invalid org id")
    if (
        org_id in (".", "..")
        or os.sep in org_id
        or (os.altsep and os.altsep in org_id)
        or not _ORG_ID_RE.fullmatch(org_id)
    ):
        raise ValueError(f"Unsafe org id: {org_id!r}")


def org_clips_dir(base_clips_dir: str, org_id: str) -> str:
    """Return the direct-child folder for *org_id* under *base_clips_dir*.

    For normal requests: validates the id format and ensures the joined path
    stays a direct child textually, without rejecting symlinked roots or org
    folders.
    """
    if not base_clips_dir:
        raise ValueError("Invalid base directory")
    _validate_org_id(org_id)
    norm_base = os.path.normpath(base_clips_dir)
    candidate = os.path.join(norm_base, org_id)
    if os.path.dirname(candidate) != norm_base or os.path.basename(candidate) != org_id:
        raise ValueError(f"Resolved path escapes base directory for org {org_id!r}")
    return candidate


def org_clips_dir_strict(base_clips_dir: str, org_id: str) -> str:
    """Purge-only folder lookup: resolves *base_clips_dir*, refuses symlinked org folders.

    A symlinked clips root is allowed once resolved, but the org folder itself
    must be a real direct child of the resolved root.
    """
    if not base_clips_dir:
        raise ValueError("Invalid base directory")
    _validate_org_id(org_id)
    real_base = os.path.realpath(base_clips_dir)
    candidate = os.path.join(real_base, org_id)
    if os.path.islink(candidate):
        raise ValueError(f"Refusing symlinked org directory: {org_id!r}")
    real_candidate = os.path.realpath(candidate)
    if os.path.dirname(real_candidate) != real_base or os.path.basename(real_candidate) != org_id:
        raise ValueError(f"Resolved path escapes base directory for org {org_id!r}")
    return real_candidate


# Base clips dir — set at startup from app.py
_base_clips_dir: str = ""


def set_base_clips_dir(path: str) -> None:
    global _base_clips_dir
    _base_clips_dir = path


def get_base_clips_dir() -> str:
    return _base_clips_dir


def _active_org_for(request: Request, user, org_id: str | None, create_personal: bool) -> str | None:
    """Pick the request's active org for *user*.

    Order: explicit *org_id* > X-Org-Id header > ?org query param > personal org
    > first org. A requested org the user isn't a member of (usually a stale
    X-Org-Id in localStorage after a membership change, CRKY-196) falls back to
    the personal org instead of a hard 403. With *create_personal*, a user with
    no orgs gets a personal org created; otherwise None is returned.
    """
    store = get_org_store()

    if not org_id:
        org_id = request.headers.get("X-Org-Id", "").strip() or None
    if not org_id:
        org_id = request.query_params.get("org", "").strip() or None

    if org_id:
        if user.is_admin:
            if store.get_org(org_id) is None:
                logger.warning(
                    "Admin %s sent X-Org-Id=%s but org does not exist; falling back to personal org",
                    user.user_id,
                    org_id,
                )
                org_id = None
        elif not store.is_member(org_id, user.user_id):
            logger.warning(
                "User %s sent X-Org-Id=%s but is not a member; falling back to personal org",
                user.user_id,
                org_id,
            )
            org_id = None
    if org_id:
        return org_id

    user_orgs = store.list_user_orgs(user.user_id)
    if not user_orgs:
        if not create_personal:
            return None
        return store.ensure_personal_org(user.user_id, user.email).org_id
    personal = store.get_personal_org(user.user_id)
    return personal.org_id if personal else user_orgs[0].org_id


def resolve_clips_dir(request: Request, org_id: str | None = None) -> str:
    """Resolve the clips directory for the current request.

    When auth is disabled: returns the base clips dir.
    When auth is enabled: returns base/{org_id}/ scoped to the user's org.

    If org_id is provided, uses that org (after validating membership).
    Otherwise, uses the user's first org (personal org fallback).
    """
    if not AUTH_ENABLED or not _base_clips_dir:
        return _base_clips_dir

    user = get_current_user(request)
    if user is None:
        return _base_clips_dir

    org_id = _active_org_for(request, user, org_id, create_personal=True)
    org_dir = org_clips_dir(_base_clips_dir, org_id)
    os.makedirs(org_dir, exist_ok=True)
    return org_dir


def resolve_node_clips_dir(node_org_id: str | None) -> str:
    """Resolve the clips directory for a node based on its org_id.

    When auth is disabled or node has no org: returns the base clips dir.
    When auth is enabled and node has an org: returns base/{org_id}/, refusing
    to create a folder for an org that does not exist or is deleted.
    """
    if not AUTH_ENABLED or not _base_clips_dir or not node_org_id:
        return _base_clips_dir
    if get_org_store().get_org(node_org_id) is None:
        raise ValueError(f"Organization {node_org_id!r} does not exist")
    org_dir = org_clips_dir(_base_clips_dir, node_org_id)
    os.makedirs(org_dir, exist_ok=True)
    return org_dir


def resolve_org_id(request: Request) -> str | None:
    """Resolve the active org ID for the current request.

    Uses the same rules as resolve_clips_dir, so anything stamped with this org
    (jobs, presets) lands in the org whose clips folder the request reads from.
    Returns None when there is no user or the user has no orgs.
    """
    user = get_current_user(request)
    if not user:
        return None
    return _active_org_for(request, user, None, create_personal=False)


def validate_clip_access(request: Request, clip_root_path: str) -> bool:
    """Check that a clip's path is within the user's accessible org directories.

    Returns True if access is allowed, raises 403 if not.
    When auth is disabled, always returns True.
    """
    if not AUTH_ENABLED:
        return True

    user = get_current_user(request)
    if user is None:
        return True

    # Platform admins can access everything
    if user.is_admin:
        return True

    store = get_org_store()
    user_orgs = store.list_user_orgs(user.user_id)
    abs_clip = os.path.abspath(clip_root_path)
    abs_base = os.path.abspath(_base_clips_dir)

    for org in user_orgs:
        org_dir = os.path.join(abs_base, org.org_id)
        # Use os.sep suffix to prevent prefix collision (e.g., org_id "abc" matching "abcdef/")
        if abs_clip == org_dir or abs_clip.startswith(org_dir + os.sep):
            return True

    raise HTTPException(status_code=403, detail="You don't have access to this clip's organization")
