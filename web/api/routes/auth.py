"""Authentication endpoints — login, signup, invite tokens.

These routes are always public (no JWT required). They handle
the auth flow between the frontend and Supabase GoTrue.

MVP flow: invite-link based signup. Admin generates tokens,
shares via Discord/DM. Users sign up at /signup?invite=TOKEN.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr

from .. import gotrue_admin
from ..auth import AUTH_ENABLED, effective_tier
from ..database import get_storage
from ..gotrue_admin import GoTrueError
from ..tier_guard import require_admin
from ..users import get_user_store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    email: str
    password: str


def _strip_html(value: str) -> str:
    """Strip HTML tags from a user-provided string.

    Defense-in-depth: Svelte auto-escapes on render, but profile
    fields also flow into HTML emails (approval notification) and
    webhook payloads where auto-escaping isn't guaranteed.
    """
    import re

    return re.sub(r"<[^>]*>", "", value).strip() if value else ""


class SignupRequest(BaseModel):
    email: EmailStr
    password: str
    name: str = ""
    invite_token: str = ""
    captcha_token: str = ""

    def sanitized_name(self) -> str:
        return _strip_html(self.name)


class RegisterRequest(BaseModel):
    """Open registration — no invite token required (CRKY-103)."""

    email: EmailStr
    password: str
    name: str = ""
    company: str = ""
    role: str = ""
    use_case: str = ""
    captcha_token: str = ""

    def sanitized_fields(self) -> dict[str, str]:
        return {
            "name": _strip_html(self.name),
            "company": _strip_html(self.company),
            "role": _strip_html(self.role),
            "use_case": _strip_html(self.use_case),
        }


# Cloudflare Turnstile verification. When CK_TURNSTILE_SECRET_KEY is
# set, signup/register endpoints require a valid captcha_token from
# the frontend widget. When unset, captcha is disabled (self-hosted
# deployments that don't need it).
_TURNSTILE_SECRET = os.environ.get("CK_TURNSTILE_SECRET_KEY", "").strip()


def _verify_captcha(token: str, remote_ip: str | None = None) -> None:
    """Verify a Cloudflare Turnstile token. Raises HTTPException on failure.

    No-op when CK_TURNSTILE_SECRET_KEY is not configured, so
    self-hosted deployments work without a Cloudflare account.
    """
    if not _TURNSTILE_SECRET:
        return
    if not token:
        raise HTTPException(status_code=400, detail="CAPTCHA verification required")

    import urllib.request

    try:
        body = json.dumps(
            {
                "secret": _TURNSTILE_SECRET,
                "response": token,
                **({"remoteip": remote_ip} if remote_ip else {}),
            }
        ).encode()
        req = urllib.request.Request(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            result = json.loads(resp.read())
        if not result.get("success"):
            logger.warning("Turnstile verification failed: %s", result.get("error-codes", []))
            raise HTTPException(status_code=400, detail="CAPTCHA verification failed")
    except HTTPException:
        raise
    except Exception as e:
        # Turnstile API unreachable. Fail open so signups don't break
        # if Cloudflare is down, but log it so ops knows.
        logger.warning("Turnstile API error (failing open): %s", e)


class InviteTokenResponse(BaseModel):
    token: str
    created_at: float
    used: bool = False


@router.get("/me")
def get_current_user_info(request: Request):
    """Return the current user's tier from their JWT.

    Used by the /pending page to poll for approval. Decodes the JWT
    from the Authorization header without requiring it to go through
    the full middleware (this path is in PUBLIC_PREFIXES).
    """
    from ..auth import _decode_jwt

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return {"authenticated": False, "tier": None}
    try:
        claims = _decode_jwt(auth_header[7:])
        user_id = claims.get("sub", "")
        # Read tier and name from user store (not JWT) — the user store
        # is updated immediately on approval, while the JWT may be stale
        # until the next token refresh from GoTrue.
        name = ""
        tier = effective_tier(user_id, claims)
        if user_id:
            user_store = get_user_store()
            user_record = user_store.get_user(user_id)
            if user_record:
                name = user_record.name
        result = {
            "authenticated": True,
            "tier": tier,
            "email": claims.get("email", ""),
            "user_id": user_id,
            "name": name,
        }
        # Add queue position for pending users (CRKY-134)
        if tier == "pending" and user_id:
            try:
                pending = user_store.list_users(tier_filter="pending")
                pending.sort(key=lambda u: u.signed_up_at)
                position = next((i + 1 for i, u in enumerate(pending) if u.user_id == user_id), 0)
                result["queue_position"] = position
                result["queue_total"] = len(pending)
            except Exception:
                pass
        return result
    except Exception:
        return {"authenticated": False, "tier": None}


class UpdateProfileRequest(BaseModel):
    name: str


@router.patch("/me")
def update_profile(req: UpdateProfileRequest, request: Request):
    """Update the current user's display name."""
    from ..auth import _decode_jwt

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        claims = _decode_jwt(auth_header[7:])
        user_id = claims.get("sub", "")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token") from None

    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")

    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name cannot be empty")
    if len(name) > 100:
        raise HTTPException(status_code=400, detail="Name too long (max 100 chars)")

    user_store = get_user_store()
    updated = user_store.update_name(user_id, name)
    if not updated:
        raise HTTPException(status_code=404, detail="User not found")

    # Update personal org name to match
    from ..orgs import get_org_store

    org_store = get_org_store()
    personal = org_store.get_personal_org(user_id)
    if personal:
        org_store.rename_org(personal.org_id, f"{name}'s workspace")

    return {"status": "updated", "name": name}


_SAFE_TOKEN_KEYS = {
    "access_token",
    "refresh_token",
    "token_type",
    "expires_in",
    "expires_at",
    "user",
}


def _login_response(data: dict) -> dict:
    """Whitelist GoTrue fields and overlay the real (local-store) tier."""
    out = {k: v for k, v in data.items() if k in _SAFE_TOKEN_KEYS}
    try:
        user = out.get("user")
        if isinstance(user, dict) and user.get("id"):
            app_md = dict(user.get("app_metadata") or {})
            app_md["tier"] = effective_tier(user["id"], {"app_metadata": app_md})
            out["user"] = {**user, "app_metadata": app_md}
    except Exception:
        logger.warning("login: tier overlay failed", exc_info=True)
    return out


def heal_legacy_user_id(user_id: str, email: str) -> str | None:
    """Return the GoTrue UUID for a local record, healing email-keyed ids.

    Legacy invite signups stored the local record under user_id = the email
    address. GoTrue admin endpoints reject that, so confirm/tier operations
    fail. When user_id is not UUID-shaped, resolve the real UUID via the
    GoTrue admin list API and re-key the local record with link_uuid().
    Returns the usable UUID, or None when it cannot be resolved.
    """
    try:
        uuid.UUID(user_id)
        return user_id
    except (ValueError, TypeError):
        pass
    try:
        real = gotrue_admin.find_user_id_by_email(email)
    except Exception:
        logger.exception("legacy id heal: GoTrue lookup failed for %s", email)
        return None
    if not real:
        logger.warning("legacy id heal: no GoTrue user found for %s", email)
        return None
    try:
        # The legacy record is keyed by user_id (the stored email), which may
        # differ in case from the address typed at login.
        get_user_store().link_uuid(user_id, real)
    except Exception:
        logger.exception("legacy id heal: link_uuid(%s, %s) failed", user_id, real)
    return real


@router.post("/login")
def login_proxy(req: LoginRequest):
    """Proxy login through the server so external users don't need direct GoTrue access.

    Wrong-email vs wrong-password both map to the same generic 401 to avoid
    email enumeration. If GoTrue reports "email not confirmed" for an account
    that exists locally and is not rejected (legacy accounts created before
    registration confirmed emails), the record is healed to the real GoTrue
    UUID, the email is confirmed via the admin API, and the password grant is
    retried once. Store/lookup failures also map to the generic 401.
    """
    generic = HTTPException(status_code=401, detail="Invalid email or password.")
    try:
        try:
            return _login_response(gotrue_admin.password_grant(req.email, req.password))
        except GoTrueError as e:
            if "email not confirmed" not in e.description:
                raise generic from e
            try:
                record = get_user_store().get_user_by_email(req.email)
                if record is None or record.tier == "rejected":
                    raise generic from e
                healed_id = heal_legacy_user_id(record.user_id, req.email)
                if healed_id is None:
                    raise generic from e
                gotrue_admin.confirm_email(healed_id)
                return _login_response(gotrue_admin.password_grant(req.email, req.password))
            except GoTrueError as e2:
                logger.warning("login self-heal failed for %s: %s", req.email, e2)
                raise generic from e2
            except HTTPException:
                raise
            except Exception as e2:
                logger.warning("login self-heal failed for %s: %s", req.email, e2)
                raise generic from e2
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"GoTrue login proxy error: {e}")
        raise HTTPException(status_code=401, detail="Login failed") from e


@router.post("/refresh")
def refresh_proxy(request: Request):
    """Proxy token refresh through the server."""
    import urllib.request

    gotrue_url = os.environ.get(
        "CK_GOTRUE_INTERNAL_URL", os.environ.get("CK_GOTRUE_URL", "http://localhost:54324")
    ).strip()
    try:
        refresh_token = request.headers.get("X-Refresh-Token", "")
        if not refresh_token:
            raise HTTPException(status_code=400, detail="X-Refresh-Token header required")
        body = json.dumps({"refresh_token": refresh_token}).encode()
        gotrue_req = urllib.request.Request(
            f"{gotrue_url}/token?grant_type=refresh_token",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(gotrue_req, timeout=10) as resp:
            data = json.loads(resp.read())
        safe_keys = {
            "access_token",
            "refresh_token",
            "token_type",
            "expires_in",
            "expires_at",
            "user",
        }
        return {k: v for k, v in data.items() if k in safe_keys}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"GoTrue refresh proxy error: {e}")
        raise HTTPException(status_code=401, detail="Token refresh failed") from e


class ChangePasswordRequest(BaseModel):
    password: str


@router.put("/password")
def change_password(req: ChangePasswordRequest, request: Request):
    """Proxy password change to GoTrue. Requires valid JWT.

    Only forwards the password field — GoTrue's PUT /user also accepts
    email/phone/metadata, which we don't allow changing through this endpoint.
    """
    import urllib.request

    from ..auth import _decode_jwt

    gotrue_url = os.environ.get(
        "CK_GOTRUE_INTERNAL_URL", os.environ.get("CK_GOTRUE_URL", "http://localhost:54324")
    ).strip()
    auth_header = request.headers.get("Authorization", "")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authorization required")

    # Validate the JWT before forwarding to GoTrue
    _decode_jwt(auth_header[7:])

    # Only forward the password field — prevent email/metadata injection
    safe_body = json.dumps({"password": req.password}).encode()

    try:
        gotrue_req = urllib.request.Request(
            f"{gotrue_url}/user",
            data=safe_body,
            headers={"Content-Type": "application/json", "Authorization": auth_header},
            method="PUT",
        )
        with urllib.request.urlopen(gotrue_req, timeout=10) as resp:
            resp.read()  # consume response but don't return GoTrue internals
        return {"status": "updated"}
    except Exception as e:
        logger.error(f"GoTrue password change error: {e}")
        raise HTTPException(status_code=400, detail="Password change failed") from e


class ForgotPasswordRequest(BaseModel):
    email: str


@router.post("/forgot-password")
def forgot_password(req: ForgotPasswordRequest):
    """Proxy password recovery to GoTrue. Sends a reset email.

    Needs SMTP: 503 if none is configured, 502 if GoTrue itself fails.
    Unknown emails get the same generic 200 (anti-enumeration).
    """
    from ..email import smtp_host_configured

    if not req.email:
        raise HTTPException(status_code=400, detail="Email required")
    if not smtp_host_configured():
        raise HTTPException(
            status_code=503,
            detail="Password reset email is not configured on this server. Ask an administrator.",
        )
    try:
        gotrue_admin.recover(req.email)
    except GoTrueError as e:
        if e.status == 0 or e.status >= 500:
            logger.error(f"GoTrue password recovery error: {e}")
            raise HTTPException(status_code=502, detail="Could not send the reset email. Try again later.") from e
        logger.info("GoTrue password recovery rejected (%s); returning generic 200", e.status)
    return {"status": "sent"}


@router.get("/status")
def auth_status():
    """Check if auth is enabled and return configuration hints.

    The turnstile_site_key is included so the frontend can render
    the Turnstile widget without hardcoding the key. When empty,
    the frontend skips the widget entirely.
    """
    return {
        "auth_enabled": AUTH_ENABLED,
        "turnstile_site_key": os.environ.get("CK_TURNSTILE_SITE_KEY", "").strip(),
    }


@router.post("/invite/generate", dependencies=[Depends(require_admin)])
def generate_invite_token():
    """Generate an invite token for sharing. Admin only."""
    if not AUTH_ENABLED:
        raise HTTPException(status_code=400, detail="Auth is not enabled")

    token = secrets.token_urlsafe(32)
    storage = get_storage()
    invites = storage.get_invite_tokens()
    invites[token] = {
        "created_at": time.time(),
        "used": False,
        "used_by": None,
    }
    storage.save_invite_token(token, invites[token])
    return {"token": token, "signup_url": f"/signup?invite={token}"}


@router.post("/invite/validate")
def validate_invite_token(token: str):
    """Check if an invite token is valid and unused."""
    storage = get_storage()
    invites = storage.get_invite_tokens()
    invite = invites.get(token)
    if not invite or invite.get("used"):
        raise HTTPException(status_code=400, detail="Invalid or expired invite token")
    return {"valid": True}


@router.post("/invite/consume", deprecated=True)
def consume_invite_token(token: str = "", email: str = ""):
    """Deprecated: invites are consumed server-side by /signup."""
    raise HTTPException(status_code=410, detail="Deprecated: invites are consumed by /api/auth/signup")


def _create_gotrue_user(email: str, password: str, user_metadata: dict) -> str:
    """Create a confirmed GoTrue user (admin approval is the gate). Returns its UUID."""
    data = gotrue_admin.create_user(
        email,
        password,
        confirmed=True,
        app_metadata={"tier": "pending"},
        user_metadata=user_metadata,
    )
    uid = data.get("id") if isinstance(data, dict) else None
    if not uid or not isinstance(uid, str):
        raise GoTrueError(502, "GoTrue create_user response had no id")
    return uid


def _rollback_gotrue_user(uid: str | None) -> None:
    if not uid:
        return
    try:
        gotrue_admin.delete_user(uid)
    except Exception:
        logger.exception("rollback: failed to delete GoTrue user %s", uid)


def _require_service_key() -> None:
    if not gotrue_admin.service_key():
        raise HTTPException(
            status_code=500,
            detail="Server is not configured for registration — set CK_SUPABASE_SERVICE_KEY",
        )


@router.post("/signup")
def signup_with_invite(req: SignupRequest, request: Request):
    """Server-side signup: validate invite, create GoTrue user, consume invite.

    The user is created confirmed but stays tier=pending until an admin approves.
    """
    if not AUTH_ENABLED:
        raise HTTPException(status_code=400, detail="Auth is not enabled")
    if not req.email or not req.password:
        raise HTTPException(status_code=400, detail="Email and password required")
    if not req.invite_token:
        raise HTTPException(status_code=400, detail="Invite token required")

    _verify_captcha(req.captcha_token, request.client.host if request.client else None)
    _require_service_key()

    # Validate and consume invite atomically BEFORE calling GoTrue.
    storage = get_storage()
    invites = storage.get_invite_tokens()
    invite = invites.get(req.invite_token)
    if not invite or invite.get("used"):
        raise HTTPException(status_code=400, detail="Invalid or expired invite token")

    # Mark consumed before GoTrue call — revert on failure
    invite["used"] = True
    invite["used_by"] = req.email
    invite["used_at"] = time.time()
    storage.save_invite_token(req.invite_token, invite)

    user_id: str | None = None
    try:
        user_id = _create_gotrue_user(req.email, req.password, {"name": req.sanitized_name()})
        get_user_store().record_signup(user_id=user_id, email=req.email, name=req.sanitized_name())
    except Exception as e:
        _rollback_gotrue_user(user_id)
        try:
            invite["used"] = False
            invite.pop("used_by", None)
            invite.pop("used_at", None)
            storage.save_invite_token(req.invite_token, invite)
        except Exception:
            logger.exception("signup rollback: failed to revert invite %s", req.invite_token)
        logger.error(f"Signup error: {e}")
        raise HTTPException(status_code=502, detail="Failed to create user account") from e

    return {"status": "created", "user_id": user_id}


@router.post("/register")
def open_register(req: RegisterRequest, request: Request):
    """Open registration — no invite token required (CRKY-103).

    Creates a confirmed GoTrue user with tier=pending. Users must wait for
    admin approval before accessing the platform. Optional profile fields
    (company, role, use_case) are stored for admin review.
    """
    if not AUTH_ENABLED:
        raise HTTPException(status_code=400, detail="Auth is not enabled")
    if not req.email or not req.password:
        raise HTTPException(status_code=400, detail="Email and password required")

    _verify_captcha(req.captcha_token, request.client.host if request.client else None)

    # Anti-enumeration: same 200 response whether or not the email exists.
    _generic_response = {"status": "created", "message": "Account created; you can sign in and wait for approval"}

    user_store = get_user_store()
    if user_store.get_user_by_email(req.email):
        logger.debug("Registration attempt for existing email (anti-enum: returning generic 200)")
        return _generic_response

    _require_service_key()

    safe = req.sanitized_fields()
    user_id: str | None = None
    try:
        user_id = _create_gotrue_user(req.email, req.password, safe)
    except GoTrueError as e:
        if "already been registered" in e.body.lower() or "duplicate" in e.body.lower():
            logger.debug("GoTrue rejected duplicate email (anti-enum: returning generic 200)")
            return _generic_response
        logger.error(f"GoTrue registration error: {e}")
        raise HTTPException(status_code=502, detail="Failed to create user account") from e
    except Exception as e:
        logger.error(f"GoTrue registration error: {e}")
        raise HTTPException(status_code=502, detail="Failed to create user account") from e

    try:
        user_store.record_signup(
            user_id=user_id,
            email=req.email,
            name=safe["name"],
            company=safe["company"],
            role=safe["role"],
            use_case=safe["use_case"],
        )
    except Exception as e:
        _rollback_gotrue_user(user_id)
        logger.error(f"Registration record_signup failed: {e}")
        raise HTTPException(status_code=502, detail="Failed to create user account") from e
    logger.info(f"Open registration: {req.email} → pending (company={safe['company']!r})")

    return _generic_response


@router.get("/invites", dependencies=[Depends(require_admin)])
def list_invites():
    """List all invite tokens. Admin only."""
    storage = get_storage()
    invites = storage.get_invite_tokens()
    return {
        "invites": [
            {
                "token": t[:8] + "...",
                "created_at": v["created_at"],
                "used": v.get("used", False),
                "used_by": v.get("used_by"),
            }
            for t, v in invites.items()
        ]
    }
