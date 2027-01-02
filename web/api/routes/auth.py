"""Authentication endpoints: signup, login, email confirmation, password reset,
and the scoped media cookie.

These routes are public (no JWT required, /confirmed validates its own bearer
token). Signup is open and goes through this API (GoTrue's own /signup stays
disabled). With CK_REQUIRE_EMAIL_CONFIRMATION=true accounts start unconfirmed
in tier ``pending`` and become ``member`` once the emailed link is used; with
it off they are members immediately. Invite tokens are optional.

Media-cookie issuance requires a valid session bearer token; clearing it is
safe to call during logout without authentication.

Login, verify, refresh and password change return tokens in the body by default.
With ``X-CK-Session: cookie`` they set HttpOnly cookies instead and leave the
tokens out of the body (see session_cookies.py).
"""

from __future__ import annotations

import functools
import json
import logging
import os
import secrets
import threading
import time
import uuid
from urllib.parse import quote

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr

from .. import auth as auth_core
from .. import gotrue_admin
from ..auth import (
    AUTH_ENABLED,
    JWT_ALGORITHMS,
    MEDIA_COOKIE_NAME,
    MEDIA_COOKIE_PATH,
    MEDIA_COOKIE_TTL,
    SESSION_REVOKED_DETAIL,
    AccountStoreUnavailable,
    UserContext,
    _encode_media_token,
    effective_tier,
    is_banned,
    require_user,
    token_revoked,
)
from ..database import get_storage
from ..email import email_confirmation_required, is_smtp_configured, site_url
from ..gotrue_admin import GoTrueError
from ..pii import mask_email
from ..session_cookies import (
    clear_session_cookies,
    cookie_body,
    refresh_cookie_name,
    session_token,
    set_session_cookies,
    wants_cookies,
)
from ..session_cookies import cookie_secure as _media_cookie_secure
from ..tier_guard import require_admin
from ..users import activate_user, get_user_store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])


MIN_PASSWORD_LENGTH = 8
_resend_lock = threading.Lock()
# This bounded cooldown is process-local; multi-worker deployments need a
# shared atomic TTL store to enforce it across workers.
_resend_cooldowns: dict[str, float] = {}


class AuthError(Exception):
    """Error rendered as ``{"detail", "code", **extra}`` with the given status."""

    def __init__(self, status: int, detail: str, code: str, **extra):
        super().__init__(detail)
        self.status, self.detail, self.code, self.extra = status, detail, code, extra


def _auth_errors(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except AuthError as e:
            return JSONResponse(status_code=e.status, content={"detail": e.detail, "code": e.code, **e.extra})

    return wrapper


def _user_dict(rec) -> dict:
    return {**rec.to_dict(), "banned": is_banned(rec)}


@router.post("/media-cookie")
def issue_media_cookie(request: Request):
    """Mint a short-lived HttpOnly token for browser-only media requests."""
    if not AUTH_ENABLED:
        return {"enabled": False}
    user = require_user(request)
    token = _encode_media_token(
        UserContext(
            user_id=user.user_id,
            email=user.email,
            tier=user.tier,
            org_ids=list(user.org_ids),
            raw_claims=user.raw_claims,
        )
    )
    response = Response(status_code=204, headers={"Cache-Control": "private, no-store"})
    response.set_cookie(
        key=MEDIA_COOKIE_NAME,
        value=token,
        max_age=MEDIA_COOKIE_TTL,
        path=MEDIA_COOKIE_PATH,
        secure=_media_cookie_secure(request),
        httponly=True,
        samesite="lax",
    )
    return response


@router.post("/media-cookie/clear")
def clear_media_cookie(request: Request):
    """Clear the media cookie on logout; it carries no session authority."""
    response = Response(status_code=204, headers={"Cache-Control": "private, no-store"})
    response.delete_cookie(
        key=MEDIA_COOKIE_NAME,
        path=MEDIA_COOKIE_PATH,
        secure=_media_cookie_secure(request),
        httponly=True,
        samesite="lax",
    )
    return response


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
    company: str = ""
    role: str = ""
    use_case: str = ""

    def sanitized_fields(self) -> dict[str, str]:
        return {
            "name": _strip_html(self.name),
            "company": _strip_html(self.company),
            "role": _strip_html(self.role),
            "use_case": _strip_html(self.use_case),
        }


class RegisterRequest(SignupRequest):
    """Deprecated /register payload: same as SignupRequest."""


# Cloudflare Turnstile verification. When CK_TURNSTILE_SECRET_KEY is
# set, signup/register endpoints require a valid captcha_token from
# the frontend widget. When unset, captcha is disabled (self-hosted
# deployments that don't need it).
_TURNSTILE_SECRET = os.environ.get("CK_TURNSTILE_SECRET_KEY", "").strip()


def _verify_captcha(token: str, remote_ip: str | None = None) -> None:
    """Verify a Cloudflare Turnstile token. Raises AuthError on failure.

    No-op when CK_TURNSTILE_SECRET_KEY is not configured, so
    self-hosted deployments work without a Cloudflare account.
    """
    if not _TURNSTILE_SECRET:
        return
    if not token:
        raise AuthError(400, "CAPTCHA verification required", "captcha_failed")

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
            raise AuthError(400, "CAPTCHA verification failed", "captcha_failed")
    except AuthError:
        raise
    except Exception as e:
        # Turnstile API unreachable. Fail open so signups don't break
        # if Cloudflare is down, but log it so ops knows.
        logger.warning("Turnstile API error (failing open): %s", e)


class InviteTokenResponse(BaseModel):
    token: str
    created_at: float
    used: bool = False


def _gotrue_confirmed(user_id: str) -> bool | None:
    try:
        return gotrue_admin.email_confirmed(user_id)
    except Exception as e:
        logger.warning("GoTrue confirmation lookup failed for user_id=%s error_type=%s", user_id, type(e).__name__)
        return None


def _bearer_claims(request: Request) -> dict:
    from ..auth import _decode_jwt

    token, _ = session_token(request)
    if not token:
        raise AuthError(401, "Authentication required", "unauthenticated")
    try:
        claims = _decode_jwt(token)
    except Exception:
        raise AuthError(401, "Invalid token", "unauthenticated") from None
    # These routes skip the middleware's check. A banned user still gets "banned".
    rec = get_user_store().get_user(claims.get("sub", ""))
    if not is_banned(rec) and token_revoked(rec, claims):
        raise AuthError(401, SESSION_REVOKED_DETAIL, "session_revoked")
    return claims


def _session_id(token: str) -> str:
    """Read session_id from a token GoTrue has just handed us."""
    try:
        return jwt.decode(token, options={"verify_signature": False}).get("session_id", "")
    except jwt.InvalidTokenError:
        return ""


def _revoke_older_tokens(user_id: str, keep_session: str = "") -> bool:
    """Cut off issued access tokens and close their sockets. False if the cut-off was not saved."""
    from ..ws import manager

    saved = False
    for attempt in (1, 2):
        try:
            # No record means the API never admitted this user, so there is nothing to cut off.
            get_user_store().revoke_tokens(user_id, keep_session)
            saved = True
            break
        except Exception as e:
            logger.error(
                "Saving the token cut-off failed for user_id=%s attempt=%d: %s", user_id, attempt, type(e).__name__
            )
    manager.close_user_sync(user_id, 4001, keep_session=keep_session)
    return saved


@router.get("/me")
def get_current_user_info(request: Request):
    """Return the current user's tier (local store first, JWT as fallback).

    Pending users whose email GoTrue reports as confirmed are activated here
    (covers users who were waiting in the old approval queue).
    """
    try:
        claims = _bearer_claims(request)
        user_id = claims.get("sub", "")
        name = ""
        user_store = get_user_store()
        user_record = user_store.get_user(user_id) if user_id else None
        if is_banned(user_record):
            return JSONResponse(
                status_code=403, content={"detail": "This account has been suspended.", "code": "banned"}
            )
        if user_record is not None and user_record.tier == "pending":
            if (not email_confirmation_required() or _gotrue_confirmed(user_id)) and activate_user(user_id):
                user_record = user_store.get_user(user_id)
        if user_record is not None:
            name = user_record.name
        return {
            "authenticated": True,
            "tier": effective_tier(user_id, claims),
            "email": claims.get("email", ""),
            "user_id": user_id,
            "name": name,
            "banned": False,
        }
    except AccountStoreUnavailable as e:
        raise HTTPException(status_code=503, detail="Service temporarily unavailable. Please try again.") from e
    except Exception:
        return {"authenticated": False, "tier": None}


@router.post("/confirmed")
@_auth_errors
def email_confirmed(request: Request):
    """Called by the /auth/confirm page after GoTrue's verify redirect.

    Activates the user if GoTrue reports the email as confirmed.
    """
    claims = _bearer_claims(request)
    user_id = claims.get("sub", "")
    store = get_user_store()
    rec = store.get_user(user_id) if user_id else None
    if rec is None:
        raise AuthError(404, "User not found", "user_not_found")
    if is_banned(rec):
        raise AuthError(403, "This account has been suspended.", "banned")
    try:
        confirmed = gotrue_admin.email_confirmed(user_id)
    except Exception as e:
        logger.error(
            "confirmed: GoTrue lookup failed for user_id=%s error_type=%s status=%s",
            user_id,
            type(e).__name__,
            getattr(e, "status", None),
        )
        raise AuthError(502, "Could not verify email status. Try again later.", "gotrue_unavailable") from e
    if not confirmed:
        raise AuthError(409, "Email address is not confirmed yet.", "email_not_confirmed")
    activate_user(user_id)
    return {"user": _user_dict(store.get_user(user_id) or rec)}


class UpdateProfileRequest(BaseModel):
    name: str


@router.patch("/me")
def update_profile(req: UpdateProfileRequest, request: Request):
    """Update the current user's display name."""
    from ..auth import _decode_jwt

    token, _ = session_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        claims = _decode_jwt(token)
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
    except AccountStoreUnavailable:
        raise
    except Exception:
        logger.warning("login: tier overlay failed", exc_info=True)
    return out


def _session_body(request: Request, response: Response, body: dict) -> dict:
    """Hand over a new session the way the client asked for: cookies or tokens in the body."""
    if not wants_cookies(request):
        return body
    set_session_cookies(response, request, body)
    return cookie_body(body)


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
        logger.exception("legacy id heal: GoTrue lookup failed for %s", mask_email(email))
        return None
    if not real:
        logger.warning("legacy id heal: no GoTrue user found for %s", mask_email(email))
        return None
    try:
        # The legacy record is keyed by user_id (the stored email), which may
        # differ in case from the address typed at login.
        get_user_store().link_uuid(user_id, real)
    except Exception:
        logger.exception("legacy id heal: link_uuid(%s, %s) failed", user_id, real)
    return real


def _login_refused(rec) -> None:
    if rec is not None and is_banned(rec):
        raise AuthError(403, "This account has been suspended.", "banned")


@router.post("/login")
@_auth_errors
def login_proxy(req: LoginRequest, request: Request, response: Response):
    """Proxy login through the server so external users don't need direct GoTrue access.

    Wrong email and wrong password give the same generic 401. GoTrue only
    reports "email not confirmed" after the password checked out, so the 403
    below does not enumerate accounts. With CK_REQUIRE_EMAIL_CONFIRMATION off
    legacy unconfirmed accounts are healed (confirmed and retried once); with
    it on, they must confirm through the emailed link.
    """
    req.email = req.email.strip().lower()
    generic = HTTPException(status_code=401, detail="Invalid email or password.")
    store = get_user_store()
    try:
        try:
            data = gotrue_admin.password_grant(req.email, req.password)
        except GoTrueError as e:
            if "email not confirmed" not in e.description:
                raise generic from e
            try:
                record = store.get_user_by_email(req.email)
            except Exception as e2:
                logger.warning("login: user lookup failed for %s: %s", mask_email(req.email), e2)
                raise generic from e2
            _login_refused(record)
            if email_confirmation_required():
                raise AuthError(
                    403, "Please confirm your email address.", "email_not_confirmed", email=req.email
                ) from e
            try:
                if record is None:
                    raise generic from e
                healed_id = heal_legacy_user_id(record.user_id, req.email)
                if healed_id is None:
                    raise generic from e
                gotrue_admin.confirm_email(healed_id)
                data = gotrue_admin.password_grant(req.email, req.password)
            except HTTPException:
                raise
            except Exception as e2:
                logger.warning("login self-heal failed for %s: %s", mask_email(req.email), e2)
                raise generic from e2

        user = data.get("user") if isinstance(data, dict) else None
        uid = user.get("id") if isinstance(user, dict) else None
        record = (store.get_user(uid) if uid else None) or store.get_user_by_email(req.email)
        _login_refused(record)
        if record is not None and record.tier == "pending":
            # GoTrue issued a token, so the email is confirmed (or confirmation is off).
            try:
                activate_user(record.user_id)
            except Exception:
                logger.exception("login: activation failed for %s", record.user_id)
        return _session_body(request, response, _login_response(data))
    except (HTTPException, AuthError):
        raise
    except AccountStoreUnavailable as e:
        raise HTTPException(status_code=503, detail="Service temporarily unavailable. Please try again.") from e
    except Exception as e:
        logger.error(f"GoTrue login proxy error: {e}")
        raise HTTPException(status_code=401, detail="Login failed") from e


def _refresh_grant(refresh_token: str) -> dict:
    """Trade a refresh token for a new session. Raises GoTrueError."""
    import urllib.error
    import urllib.request

    gotrue_req = urllib.request.Request(
        f"{gotrue_admin.gotrue_url()}/token?grant_type=refresh_token",
        data=json.dumps({"refresh_token": refresh_token}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(gotrue_req, timeout=10) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise GoTrueError(e.code) from e
    except Exception as e:
        raise GoTrueError(0, str(e)) from e
    if not isinstance(data, dict) or not data.get("access_token"):
        raise GoTrueError(502, "GoTrue refresh response had no access_token")
    return data


@router.post("/refresh")
def refresh_proxy(request: Request, response: Response):
    """Trade a refresh token for a new session.

    The token comes from ``X-Refresh-Token`` or the refresh cookie. With the
    cookie the answer never contains tokens, or any script in the page could ask
    for them. ``X-Refresh-Token`` plus ``X-CK-Session: cookie`` moves an older
    session into cookies.

    401 means the session is over. 502 and 503 mean "try again", and the client
    keeps its session.
    """
    refresh_token = request.headers.get("X-Refresh-Token", "")
    use_cookies = not refresh_token or wants_cookies(request)
    if not refresh_token:
        refresh_token = request.cookies.get(refresh_cookie_name(), "")
    if not refresh_token:
        if wants_cookies(request):
            raise HTTPException(status_code=401, detail=SESSION_REVOKED_DETAIL)
        raise HTTPException(status_code=400, detail="X-Refresh-Token header required")
    try:
        data = _refresh_grant(refresh_token)
    except GoTrueError as e:
        # 429 says nothing about the token, so it must not end the session either.
        if 400 <= e.status < 500 and e.status != 429:
            # Cookies stay: another tab may have just stored newer ones.
            raise HTTPException(status_code=401, detail="Token refresh failed") from e
        logger.error("GoTrue refresh error: %s", e)
        raise HTTPException(status_code=502, detail="Could not refresh the session. Try again later.") from e
    user_id = (data.get("user") or {}).get("id")
    if user_id:
        try:
            banned = is_banned(get_user_store().get_user(user_id))
        except Exception as e:
            logger.error("refresh: user lookup failed for user_id=%s: %s", user_id, type(e).__name__)
            raise HTTPException(status_code=503, detail="Service temporarily unavailable. Please try again.") from e
        if banned:
            return JSONResponse(status_code=403, content={"code": "banned"})
    body = {k: v for k, v in data.items() if k in _SAFE_TOKEN_KEYS}
    if not use_cookies:
        return body
    set_session_cookies(response, request, body)
    return cookie_body(body)


@router.post("/logout", status_code=204)
def logout(request: Request):
    """End this browser's session and clear its cookies.

    Other sessions of the user stay signed in. Always succeeds for the caller:
    if GoTrue cannot be reached, the cookies are cleared anyway.
    """
    token, _ = session_token(request)
    refresh_token = request.headers.get("X-Refresh-Token", "") or request.cookies.get(refresh_cookie_name(), "")
    try:
        try:
            if not token:
                raise GoTrueError(401, "No access token")
            gotrue_admin.logout(token, scope="local")
        except GoTrueError as e:
            # GoTrue only ends a session for a valid access token, so get a new one if this expired.
            if e.status not in (401, 403) or not refresh_token:
                raise
            gotrue_admin.logout(_refresh_grant(refresh_token)["access_token"], scope="local")
    except Exception as e:
        logger.warning("logout: could not end the GoTrue session: %s", e)
    response = Response(status_code=204)
    clear_session_cookies(response, request)
    return response


class ChangePasswordRequest(BaseModel):
    current_password: str
    password: str


def _resolve_account_email(user_id: str, rec) -> str:
    """Look up the authoritative account email from the local store or GoTrue."""
    if rec is not None and getattr(rec, "email", ""):
        return rec.email.strip().lower()
    try:
        gt_user = gotrue_admin.get_user(user_id)
    except GoTrueError as e:
        logger.error("change_password: GoTrue user lookup failed for user_id=%s status=%s", user_id, e.status)
        raise AuthError(502, "Could not verify account details. Try again later.", "gotrue_unavailable") from e
    email = str(gt_user.get("email") or "").strip().lower() if isinstance(gt_user, dict) else ""
    if not email:
        raise AuthError(400, "Account email not found.", "email_not_found")
    return email


def _safe_audit(action: str, *, user_id: str, ip: str, details: dict) -> None:
    try:
        from ..audit import audit_log

        audit_log(action, actor=user_id, target_type="user", target_id=user_id, details=details, ip_address=ip)
    except Exception:
        logger.warning("change_password: audit log failed for action=%s user_id=%s", action, user_id, exc_info=True)


def _revoke_temp_session(temp_token: str, current_token: str) -> None:
    if not temp_token or temp_token == current_token:
        return
    try:
        gotrue_admin.logout(temp_token, scope="local")
    except Exception:
        logger.debug("change_password: failed to revoke temporary verification session", exc_info=True)


@router.put("/password")
@_auth_errors
def change_password(req: ChangePasswordRequest, request: Request, response: Response):
    """Change the caller's password after re-authenticating with the current password.

    Only forwards the password field to GoTrue's PUT /user — never email/metadata.
    Revokes other sessions on success and sends a best-effort notification email.
    """
    from ..rate_limit import PASSWORD_CHANGE_WINDOW_SECONDS, _client_ip, check_password_change_rate_limit

    claims = _bearer_claims(request)
    user_id = claims.get("sub", "")
    if not user_id:
        raise AuthError(401, "Invalid token", "unauthenticated")
    access_token, from_cookie = session_token(request)
    client_ip = _client_ip(request)

    rec = get_user_store().get_user(user_id)
    if is_banned(rec):
        raise AuthError(403, "This account has been suspended.", "banned")
    if rec is not None and rec.tier == "pending" and email_confirmation_required():
        raise AuthError(403, "Please confirm your email address.", "email_not_confirmed")

    if not req.current_password:
        raise AuthError(400, "Current password is required.", "missing_current_password")
    if len(req.password) < MIN_PASSWORD_LENGTH:
        raise AuthError(400, f"Password must be at least {MIN_PASSWORD_LENGTH} characters.", "weak_password")
    if req.password == req.current_password:
        raise AuthError(400, "New password must be different from your current password.", "same_password")

    if not check_password_change_rate_limit(user_id, client_ip):
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many password change attempts. Try again later.", "code": "rate_limited"},
            headers={"Retry-After": str(PASSWORD_CHANGE_WINDOW_SECONDS), "X-RateLimit-Remaining": "0"},
        )

    email = _resolve_account_email(user_id, rec)

    try:
        verify_data = gotrue_admin.password_grant(email, req.current_password)
    except GoTrueError as e:
        if "email not confirmed" in e.description:
            raise AuthError(403, "Please confirm your email address.", "email_not_confirmed") from e
        if e.status == 0 or e.status >= 500:
            logger.error("change_password: GoTrue verify error for user_id=%s status=%s", user_id, e.status)
            raise AuthError(502, "Could not verify current password. Try again later.", "gotrue_unavailable") from e
        _safe_audit(
            "user.password_change_failed",
            user_id=user_id,
            ip=client_ip,
            details={"reason": "invalid_current_password"},
        )
        raise AuthError(403, "Current password is incorrect.", "invalid_current_password") from e

    temp_token = verify_data.get("access_token", "") if isinstance(verify_data, dict) else ""

    # Only forward the password field — prevent email/metadata injection
    try:
        gotrue_admin.set_password(access_token, req.password)
    except GoTrueError as e:
        _revoke_temp_session(temp_token, access_token)
        if e.status in (401, 403):
            raise AuthError(401, "Session is invalid or has expired.", "unauthenticated") from e
        if _is_weak_password(e):
            raise AuthError(400, "Password is too weak.", "weak_password") from e
        if e.status == 0 or e.status >= 500:
            logger.error("change_password: GoTrue update error for user_id=%s status=%s", user_id, e.status)
            raise AuthError(502, "Could not update password. Try again later.", "gotrue_unavailable") from e
        logger.error("change_password: GoTrue update rejected for user_id=%s status=%s", user_id, e.status)
        raise AuthError(400, "Password change failed.", "password_change_failed") from e
    except Exception as e:
        _revoke_temp_session(temp_token, access_token)
        logger.error("change_password: unexpected update error for user_id=%s: %s", user_id, type(e).__name__)
        raise AuthError(502, "Could not update password. Try again later.", "gotrue_unavailable") from e

    # After GoTrue's update, so a token refreshed just before it is cut off too.
    cutoff_saved = _revoke_older_tokens(user_id, claims.get("session_id", ""))

    # Revoke all other sessions (including the temporary verification session above).
    # One retry on transient failures; the response says whether it worked so the
    # user can be warned that other devices may still be signed in.
    other_sessions_revoked = False
    session_invalidated = False
    fresh_tokens: dict | None = None
    for attempt in (1, 2):
        try:
            gotrue_admin.logout(access_token, scope="others")
            other_sessions_revoked = True
            break
        except GoTrueError as e:
            if e.status in (401, 403):
                session_invalidated = True
                break
            logger.warning(
                "change_password: revoking other sessions failed for user_id=%s attempt=%d status=%s",
                user_id,
                attempt,
                e.status,
            )
        except Exception as e:
            logger.warning(
                "change_password: revoking other sessions failed for user_id=%s attempt=%d: %s",
                user_id,
                attempt,
                type(e).__name__,
            )

    if session_invalidated:
        # GoTrue invalidated the caller's session on password change; obtain a fresh
        # session and revoke everything else so the caller stays signed in.
        try:
            fresh = gotrue_admin.password_grant(email, req.password)
            fresh_at = fresh.get("access_token", "") if isinstance(fresh, dict) else ""
            if fresh_at:
                # Move the exemption to the session the caller now holds.
                cutoff_saved = _revoke_older_tokens(user_id, _session_id(fresh_at))
                gotrue_admin.logout(fresh_at, scope="others")
                other_sessions_revoked = True
            # Last: it can fail on the user lookup, and the other sessions must end anyway.
            fresh_tokens = _login_response(fresh)
        except Exception as e2:
            logger.warning(
                "change_password: session rotation/revocation failed for user_id=%s: %s",
                user_id,
                type(e2).__name__,
            )

    other_sessions_revoked = other_sessions_revoked and cutoff_saved

    if is_smtp_configured():
        try:
            from ..email import send_password_changed_email

            if not send_password_changed_email(email, sessions_revoked=other_sessions_revoked):
                logger.warning("change_password: notification email failed for user_id=%s", user_id)
        except Exception:
            logger.warning("change_password: notification email error for user_id=%s", user_id, exc_info=True)

    _safe_audit(
        "user.password_changed",
        user_id=user_id,
        ip=client_ip,
        details={"other_sessions_revoked": other_sessions_revoked},
    )

    result = {"status": "updated", "other_sessions_revoked": other_sessions_revoked}
    if fresh_tokens:
        if fresh_tokens.get("access_token") and (from_cookie or wants_cookies(request)):
            set_session_cookies(response, request, fresh_tokens)
            fresh_tokens = cookie_body(fresh_tokens)
        result.update(fresh_tokens)
    return result


class ForgotPasswordRequest(BaseModel):
    email: str


class ResendRequest(BaseModel):
    email: str
    captcha_token: str = ""


def _smtp_required() -> None:
    if not is_smtp_configured():
        raise AuthError(503, "Email is not configured on this server. Ask an administrator.", "smtp_not_configured")


def _mail_link(link_type: str, email: str) -> str | None:
    """Build a CorridorKey site link carrying a GoTrue token hash.

    None when GoTrue says no (unknown/confirmed user). The link never points at GoTrue.

    Raises AuthError 502 when GoTrue is down or errors.
    """
    try:
        token_hash = gotrue_admin.generate_token_hash(link_type, email)
        return f"{site_url()}/auth/confirm?token_hash={quote(token_hash, safe='')}&type={link_type}"
    except GoTrueError as e:
        if e.status == 0 or e.status >= 500:
            logger.error("GoTrue generate_link(%s) error: %s", link_type, e)
            raise AuthError(502, "Could not send the email. Try again later.", "mail_failed") from e
        logger.info("GoTrue generate_link(%s) rejected (%s); returning generic 200", link_type, e.status)
        return None


@router.post("/forgot-password")
@_auth_errors
def forgot_password(req: ForgotPasswordRequest):
    """Email a password-reset link (generated by GoTrue, sent by this API).

    503 without SMTP, 502 when GoTrue or SMTP fails, generic 200 otherwise
    (unknown emails look the same).
    """
    from ..email import send_password_reset_email

    req.email = req.email.strip().lower()
    if not req.email:
        raise HTTPException(status_code=400, detail="Email required")
    _smtp_required()
    link = _mail_link("recovery", req.email)
    if link and not send_password_reset_email(req.email, link):
        raise AuthError(502, "Could not send the reset email. Try again later.", "mail_failed")
    return {"status": "sent"}


@router.post("/resend-confirmation")
@_auth_errors
def resend_confirmation(req: ResendRequest, request: Request):
    """Re-send the confirmation mail. Same 200 for unknown or already confirmed emails."""
    from ..email import send_confirmation_email

    req.email = req.email.strip().lower()
    if not req.email:
        raise HTTPException(status_code=400, detail="Email required")
    _smtp_required()
    if req.captcha_token:
        _verify_captcha(req.captcha_token, request.client.host if request.client else None)
    rec = get_user_store().get_user_by_email(req.email)
    if rec is not None and not is_banned(rec):
        now = time.monotonic()
        with _resend_lock:
            for address, sent_at in list(_resend_cooldowns.items()):
                if now - sent_at >= 60:
                    _resend_cooldowns.pop(address, None)
            if req.email in _resend_cooldowns:
                return {"status": "sent"}
            if len(_resend_cooldowns) >= 10_000:
                oldest = min(_resend_cooldowns, key=_resend_cooldowns.get)
                _resend_cooldowns.pop(oldest, None)
            _resend_cooldowns[req.email] = now
        confirmed = _gotrue_confirmed(rec.user_id)
        if confirmed is not False:
            return {"status": "sent"}
        try:
            link = _mail_link("signup", req.email)
        except Exception:
            raise
        if link and not send_confirmation_email(req.email, link):
            with _resend_lock:
                _resend_cooldowns.pop(req.email, None)
            raise AuthError(502, "Could not send the confirmation email. Try again later.", "mail_failed")
    return {"status": "sent"}


@router.get("/status")
def auth_status():
    """Auth configuration hints for the frontend.

    The turnstile_site_key lets the frontend render the Turnstile widget
    without hardcoding the key. When empty, the frontend skips the widget.
    """
    return {
        "auth_enabled": AUTH_ENABLED,
        "turnstile_site_key": os.environ.get("CK_TURNSTILE_SITE_KEY", "").strip(),
        "email_confirmation_required": email_confirmation_required(),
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


def _create_gotrue_user(email: str, password: str, user_metadata: dict, *, confirmed: bool) -> str:
    """Create the GoTrue user (confirmed only when email confirmation is off). Returns its UUID."""
    data = gotrue_admin.create_user(
        email,
        password,
        confirmed=confirmed,
        app_metadata={"tier": "pending", "auth_v2_signup": True},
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


def _is_duplicate(e: GoTrueError) -> bool:
    text = f"{e.body} {e.description}".lower()
    return "already been registered" in text or "email_exists" in text or "duplicate" in text


def _is_weak_password(e: GoTrueError) -> bool:
    return "weak_password" in e.body.lower() or "password" in e.description and e.status == 422


def _do_signup(
    request: Request,
    *,
    email: str,
    password: str,
    name: str,
    captcha_token: str,
    invite_token: str = "",
    profile: dict | None = None,
):
    email = email.strip().lower()
    if not AUTH_ENABLED:
        raise HTTPException(status_code=400, detail="Auth is not enabled")
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password required")
    _verify_captcha(captcha_token, request.client.host if request.client else None)
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(400, f"Password must be at least {MIN_PASSWORD_LENGTH} characters.", "weak_password")
    _require_service_key()

    user_store = get_user_store()
    if user_store.get_user_by_email(email):
        raise AuthError(409, "An account with this email already exists.", "email_taken")
    confirmation = email_confirmation_required()
    if confirmation:
        _smtp_required()

    # Optional invite: validate and consume before GoTrue, revert on failure.
    storage = invite = None
    if invite_token:
        storage = get_storage()
        invite = storage.get_invite_tokens().get(invite_token)
        if not invite or invite.get("used"):
            raise AuthError(400, "Invalid or expired invite token", "invalid_invite")
        invite.update(used=True, used_by=email, used_at=time.time())
        storage.save_invite_token(invite_token, invite)

    profile = profile or {}
    user_id: str | None = None
    try:
        user_id = _create_gotrue_user(email, password, {"name": name, **profile}, confirmed=not confirmation)
        user_store.record_signup(user_id=user_id, email=email, name=name, **profile)
        if not confirmation:
            activate_user(user_id)
    except Exception as e:
        _rollback_gotrue_user(user_id)
        if user_id is not None:
            try:
                user_store.delete_user(user_id)
            except Exception:
                logger.warning("signup rollback: could not remove local row user_id=%s", user_id, exc_info=True)
        if invite is not None:
            try:
                for k in ("used_by", "used_at"):
                    invite.pop(k, None)
                invite["used"] = False
                storage.save_invite_token(invite_token, invite)
            except Exception:
                logger.exception("signup rollback: failed to revert invite %s", invite_token)
        if isinstance(e, GoTrueError):
            if _is_duplicate(e):
                raise AuthError(409, "An account with this email already exists.", "email_taken") from e
            if _is_weak_password(e):
                raise AuthError(400, "Password is too weak.", "weak_password") from e
        logger.error("Signup failed for user_id=%s", user_id)
        raise HTTPException(status_code=502, detail="Failed to create user account") from e

    if not confirmation:
        return JSONResponse(status_code=201, content={"status": "active"})

    from ..email import send_confirmation_email

    try:
        link = _mail_link("signup", email)
        sent = bool(link) and send_confirmation_email(email, link)
    except Exception:
        logger.exception("signup: could not build/send confirmation mail for %s", mask_email(email))
        sent = False
    if not sent:
        logger.warning("signup: confirmation mail not sent for user_id=%s", user_id)
    return JSONResponse(status_code=201, content={"status": "confirmation_required", "email": email})


@router.post("/signup", status_code=201)
@_auth_errors
def signup(req: SignupRequest, request: Request):
    """Open signup. ``invite_token`` is optional (validated and consumed if present)."""
    return _signup_from_request(req, request)


@router.post("/register", status_code=201, deprecated=True)
@_auth_errors
def open_register(req: RegisterRequest, request: Request):
    """Deprecated alias of /signup."""
    return _signup_from_request(req, request)


def _signup_from_request(req: SignupRequest, request: Request):
    fields = req.sanitized_fields()
    name = fields.pop("name")
    return _do_signup(
        request,
        email=req.email,
        password=req.password,
        name=name,
        captcha_token=req.captcha_token,
        invite_token=req.invite_token,
        profile=fields,
    )


class VerifyRequest(BaseModel):
    token_hash: str
    type: str


_VERIFY_TYPES = ("signup", "recovery")


@router.post("/verify")
@_auth_errors
def verify_link(req: VerifyRequest, request: Request, response: Response):
    """Redeem the token hash from a mailed link (the /auth/confirm page calls this).

    Calls GoTrue POST /verify over the internal network, activates the user
    for ``signup`` and returns the session. For ``recovery`` it returns a
    short-lived, single-use ``reset_token`` for /reset-password and no session.
    """
    invalid = AuthError(401, "This link is invalid or has expired.", "invalid_or_expired_link")
    if req.type not in _VERIFY_TYPES or not req.token_hash:
        raise invalid
    try:
        data = gotrue_admin.verify_token_hash(req.type, req.token_hash)
    except GoTrueError as e:
        if e.status == 0 or e.status >= 500:
            logger.error("GoTrue verify error: %s", e)
            raise AuthError(502, "Could not verify the link. Try again later.", "gotrue_unavailable") from e
        raise invalid from e
    user = data.get("user") if isinstance(data, dict) else None
    uid = user.get("id") if isinstance(user, dict) else None
    if not data.get("access_token") or not uid:
        raise invalid
    store = get_user_store()
    rec = store.get_user(uid)
    if rec is None:
        email = user.get("email")
        if not email:
            raise invalid
        rec = store.record_signup(uid, email, name=(user.get("user_metadata") or {}).get("name", ""))
    if is_banned(rec):
        raise AuthError(403, "This account has been suspended.", "banned")
    if req.type == "recovery":
        # The mailed link only proves control of the inbox for one reset.
        # Hand back a single-use ticket instead of a full GoTrue session, so
        # the link can't be used to sign in, and an ordinary session can't
        # be used to change the password without the current one.
        _end_recovery_session(data["access_token"])
        return {
            "reset_token": _issue_reset_ticket(uid),
            "expires_in": RESET_TICKET_TTL,
            "type": req.type,
        }
    if req.type == "signup":
        activate_user(uid)
        rec = store.get_user(uid) or rec
    return _session_body(
        request,
        response,
        {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token", ""),
            "expires_in": data.get("expires_in"),
            "user": _user_dict(rec),
            "type": req.type,
        },
    )


RESET_TICKET_TTL = 15 * 60
_RESET_TICKET_AUD = "ck_password_reset"
_RESET_TICKET_ISS = "corridorkey-auth"
_used_reset_tickets: dict[str, float] = {}
_used_reset_lock = threading.Lock()


def _issue_reset_ticket(uid: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": uid,
            "aud": _RESET_TICKET_AUD,
            "iss": _RESET_TICKET_ISS,
            "scope": "password_reset",
            "jti": uuid.uuid4().hex,
            "iat": now,
            "exp": now + RESET_TICKET_TTL,
        },
        auth_core.JWT_SECRET,
        algorithm="HS256",
    )


def _end_recovery_session(access_token: str) -> None:
    """Best effort: revoke the GoTrue session that /verify created."""
    try:
        gotrue_admin.logout(access_token, scope="local")
    except Exception as e:  # noqa: BLE001 - the ticket flow works without it
        logger.warning("Could not end recovery session: %s", e)


def _claim_reset_ticket(jti: str, exp: float) -> bool:
    """Mark a ticket as used. False if it was already used."""
    ttl = max(1, int(exp - time.time()) + 1)
    try:
        from ..redis_client import get_redis

        r = get_redis()
    except Exception as e:  # noqa: BLE001
        logger.error("Redis unavailable for reset ticket check: %s", e)
        raise AuthError(502, "Could not reset the password. Try again later.", "gotrue_unavailable") from e
    if r is not None:
        return bool(r.set(f"ck:pwreset:used:{jti}", "1", nx=True, ex=ttl))
    now = time.time()
    with _used_reset_lock:
        for k, v in list(_used_reset_tickets.items()):
            if v < now:
                del _used_reset_tickets[k]
        if jti in _used_reset_tickets:
            return False
        _used_reset_tickets[jti] = now + ttl
        return True


def _release_reset_ticket(jti: str) -> None:
    """Undo a claim when the reset failed for a reason the user can fix."""
    try:
        from ..redis_client import get_redis

        r = get_redis()
        if r is not None:
            r.delete(f"ck:pwreset:used:{jti}")
            return
    except Exception:  # noqa: BLE001
        return
    with _used_reset_lock:
        _used_reset_tickets.pop(jti, None)


def _decode_reset_ticket(token: str) -> dict:
    invalid = AuthError(401, "Reset link is invalid or has expired.", "invalid_or_expired_link")
    if not token or not auth_core.JWT_SECRET:
        raise invalid
    try:
        claims = jwt.decode(
            token,
            auth_core.JWT_SECRET,
            algorithms=JWT_ALGORITHMS,
            audience=_RESET_TICKET_AUD,
            issuer=_RESET_TICKET_ISS,
            options={"require": ["exp", "sub", "jti"]},
        )
    except jwt.InvalidTokenError as e:
        raise invalid from e
    if claims.get("scope") != "password_reset":
        raise invalid
    return claims


class ResetPasswordRequest(BaseModel):
    reset_token: str
    new_password: str


@router.post("/reset-password")
@_auth_errors
def reset_password(req: ResetPasswordRequest):
    """Set a new password with the single-use ticket from /verify (type=recovery).

    A normal session token is not accepted here: changing the password while
    signed in goes through /change-password, which checks the current one.
    """
    if len(req.new_password) < MIN_PASSWORD_LENGTH:
        raise AuthError(400, f"Password must be at least {MIN_PASSWORD_LENGTH} characters.", "weak_password")
    claims = _decode_reset_ticket(req.reset_token)
    uid = claims["sub"]
    rec = get_user_store().get_user(uid)
    if rec is not None and is_banned(rec):
        raise AuthError(403, "This account has been suspended.", "banned")
    if not _claim_reset_ticket(claims["jti"], claims["exp"]):
        raise AuthError(401, "Reset link is invalid or has expired.", "invalid_or_expired_link")
    try:
        gotrue_admin.update_user(uid, password=req.new_password)
    except GoTrueError as e:
        if e.status in (400, 422) and (_is_weak_password(e) or "password" in e.description):
            _release_reset_ticket(claims["jti"])
            raise AuthError(400, "Password is too weak.", "weak_password") from e
        if e.status == 404:
            raise AuthError(401, "Reset link is invalid or has expired.", "invalid_or_expired_link") from e
        logger.error("GoTrue reset-password error: %s", e)
        raise AuthError(502, "Could not reset the password. Try again later.", "gotrue_unavailable") from e
    return {"status": "ok", "other_sessions_revoked": _revoke_older_tokens(uid)}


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
