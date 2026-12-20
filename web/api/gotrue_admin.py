"""Thin GoTrue client (urllib) used by the auth and admin routes.

The internal GoTrue URL and the service-role key are resolved in one place.
Tests monkeypatch ``_urlopen`` (or the public functions) to avoid network I/O.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

_urlopen = urllib.request.urlopen
_TIMEOUT = 10


class GoTrueError(Exception):
    """GoTrue returned an error (or was unreachable: status 0)."""

    def __init__(self, status: int, body: str = ""):
        super().__init__(f"GoTrue error {status}: {body[:200]}")
        self.status = status
        self.body = body

    @property
    def description(self) -> str:
        """Lower-cased error text from the JSON body, if any."""
        try:
            data = json.loads(self.body)
        except Exception:
            return self.body.lower()
        if not isinstance(data, dict):
            return self.body.lower()
        return str(data.get("error_description") or data.get("msg") or data.get("message") or "").lower()


def gotrue_url() -> str:
    return os.environ.get("CK_GOTRUE_INTERNAL_URL", os.environ.get("CK_GOTRUE_URL", "http://localhost:54324")).strip()


def service_key() -> str:
    return os.environ.get("CK_SUPABASE_SERVICE_KEY", "").strip()


def _request(method: str, path: str, payload: dict | None = None, *, admin: bool = False) -> Any:
    headers = {"Content-Type": "application/json"}
    if admin:
        key = service_key()
        headers["Authorization"] = f"Bearer {key}"
        headers["apikey"] = key
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"{gotrue_url()}{path}", data=data, headers=headers, method=method)
    try:
        with _urlopen(req, timeout=_TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        raise GoTrueError(e.code, body) from e
    except GoTrueError:
        raise
    except Exception as e:
        raise GoTrueError(0, str(e)) from e
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def create_user(
    email: str,
    password: str,
    *,
    confirmed: bool,
    app_metadata: dict | None = None,
    user_metadata: dict | None = None,
) -> dict:
    payload = {
        "email": email,
        "password": password,
        "email_confirm": confirmed,
        "app_metadata": app_metadata or {},
        "user_metadata": user_metadata or {},
    }
    return _request("POST", "/admin/users", payload, admin=True)


def update_user(uid: str, **fields: Any) -> dict:
    return _request("PUT", f"/admin/users/{uid}", fields, admin=True)


def confirm_email(uid: str) -> None:
    update_user(uid, email_confirm=True)


def delete_user(uid: str) -> None:
    _request("DELETE", f"/admin/users/{uid}", admin=True)


def password_grant(email: str, password: str) -> dict:
    return _request("POST", "/token?grant_type=password", {"email": email, "password": password})


def set_password(access_token: str, new_password: str) -> None:
    """PUT /user with the user's own (recovery) access token."""
    req = urllib.request.Request(
        f"{gotrue_url()}/user",
        data=json.dumps({"password": new_password}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {access_token}"},
        method="PUT",
    )
    try:
        with _urlopen(req, timeout=_TIMEOUT) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        raise GoTrueError(e.code, body) from e
    except Exception as e:
        raise GoTrueError(0, str(e)) from e


def get_user(uid: str) -> dict:
    return _request("GET", f"/admin/users/{uid}", admin=True)


def email_confirmed(uid: str) -> bool:
    """True when GoTrue reports the user's email as confirmed."""
    data = get_user(uid)
    return bool(isinstance(data, dict) and (data.get("email_confirmed_at") or data.get("confirmed_at")))


def generate_link(link_type: str, email: str, *, redirect_to: str = "") -> str:
    """Ask GoTrue for an action link without letting it send any mail.

    ``POST /admin/generate_link`` (GoTrue v2.143.0, internal/api/mail.go) takes
    ``{type, email, password, data, redirect_to}``. ``type: "signup"`` needs no
    password when the user already exists unconfirmed (it only reads a password
    to create a missing user); a confirmed user gets 422, an unknown user for
    ``recovery`` gets 404. The API creates users itself first, so no password
    is sent. ``redirect_to`` is honoured only if it matches GoTrue's site URL or
    URI allow list. Returns the ``action_link`` from the response.
    """
    payload: dict[str, Any] = {"type": link_type, "email": email}
    if redirect_to:
        payload["redirect_to"] = redirect_to
    data = _request("POST", "/admin/generate_link", payload, admin=True)
    link = data.get("action_link") if isinstance(data, dict) else None
    if not link or not isinstance(link, str):
        raise GoTrueError(502, "GoTrue generate_link response had no action_link")
    return link


_LIST_EMAIL_PER_PAGE = 100
_MAX_LIST_PAGES = 50


def find_user_id_by_email(email: str) -> str | None:
    """Resolve a GoTrue user id by email (case-insensitive) via the admin list API.

    Legacy local records can be keyed by the email address instead of the
    GoTrue UUID; the admin endpoints reject non-UUID ids, so the real UUID
    must be looked up before confirming the email or updating tier metadata.
    """
    needle = (email or "").strip().lower()
    if not needle:
        return None
    for page in range(1, _MAX_LIST_PAGES + 1):
        data = _request("GET", f"/admin/users?page={page}&per_page={_LIST_EMAIL_PER_PAGE}", admin=True)
        users = data.get("users") if isinstance(data, dict) else None
        if not isinstance(users, list) or not users:
            return None
        for u in users:
            if not isinstance(u, dict):
                continue
            if str(u.get("email") or "").strip().lower() == needle and u.get("id"):
                return str(u["id"])
        if len(users) < _LIST_EMAIL_PER_PAGE:
            return None  # short page: last page, no more users to scan
    return None
