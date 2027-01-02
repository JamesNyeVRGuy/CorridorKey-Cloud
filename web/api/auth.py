"""JWT authentication middleware for the CorridorKey cloud platform.

Validates Supabase-issued JWTs and injects user context into requests.
Disabled by default (CK_AUTH_ENABLED=false) for backward compatibility
with single-user local deployments.

When enabled, every request (except /api/auth/* and static assets)
must carry a valid Authorization: Bearer <JWT> header or the HttpOnly
session cookie (see session_cookies.py).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import jwt
from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from .pii import mask_email
from .session_cookies import bad_origin, has_bearer, session_token, warn_if_domain_does_not_fit

logger = logging.getLogger(__name__)

# JWT decode cache — avoids redundant HMAC verification for the same token
_jwt_cache: dict[str, tuple[float, dict[str, Any]]] = {}  # {token: (timestamp, claims)}
_jwt_cache_lock = threading.Lock()
_JWT_CACHE_TTL = 30  # seconds
_JWT_CACHE_MAX = 1000  # max cached tokens

# Configuration from environment
AUTH_ENABLED = os.environ.get("CK_AUTH_ENABLED", "false").strip().lower() in ("true", "1", "yes")
JWT_SECRET = os.environ.get("CK_JWT_SECRET", "").strip()
JWT_ALGORITHMS = ["HS256"]
MEDIA_COOKIE_NAME = "ck_media"
MEDIA_COOKIE_PATH = "/api/preview"
MEDIA_COOKIE_ISSUER = "corridorkey-media"
try:
    MEDIA_COOKIE_TTL = max(60, min(3600, int(os.environ.get("CK_MEDIA_COOKIE_TTL_SECONDS", "900"))))
except ValueError:
    MEDIA_COOKIE_TTL = 900

# Paths that don't require authentication
PUBLIC_PATHS = {
    "/api/auth/login",
    "/api/auth/signup",
    "/api/auth/register",
    "/api/auth/refresh",
    "/api/auth/logout",  # must work with an expired access token
    "/api/auth/media-cookie/clear",
    "/api/auth/callback",
    "/api/auth/forgot-password",
    "/api/auth/resend-confirmation",
    "/api/auth/reset-password",
    "/api/auth/verify",
    "/api/auth/confirmed",  # bearer token is validated by the route itself
    "/api/auth/status",
    "/api/status",
    "/api/status/badge",
    "/api/banner",
    "/api/health",
    "/api/version",
    # /metrics is public for Prometheus scraping (same Docker network).
    # In production, restrict external access via reverse proxy (Caddy).
    "/metrics",
}

# Paths that bypass auth only for specific HTTP methods
_PUBLIC_GET_ONLY = {"/api/auth/me"}


def _init_docs_paths() -> None:
    """Add docs paths to PUBLIC_PATHS when CK_DOCS_PUBLIC is set (CRKY-32).

    When public, FastAPI serves them directly (no auth needed).
    When protected, docs_routes.py checks auth in the route handler itself.
    """
    from .openapi_config import DOCS_PUBLIC

    if DOCS_PUBLIC:
        PUBLIC_PATHS.update({"/docs", "/redoc", "/openapi.json"})


_init_docs_paths()

# Path prefixes that don't require authentication.
# Only include true prefixes here — exact paths belong in PUBLIC_PATHS.
PUBLIC_PREFIXES = (
    "/_app/",  # SvelteKit static assets
    "/ws",  # WebSocket (has its own auth, CRKY-13)
    "/api/auth/invite/validate",  # Invite validation (pre-signup, unauthenticated)
    "/api/nodes/",  # Nodes use per-node tokens, not JWT
    "/api/system/weights/",  # Weight sync for nodes
)


@dataclass
class UserContext:
    """Authenticated user context injected into request state."""

    user_id: str
    email: str = ""
    tier: str = "pending"  # pending, member, contributor, org_admin, platform_admin
    org_ids: list[str] = field(default_factory=list)
    raw_claims: dict[str, Any] = field(default_factory=dict)

    @property
    def is_admin(self) -> bool:
        return self.tier == "platform_admin"

    @property
    def is_contributor(self) -> bool:
        return self.tier in ("contributor", "org_admin", "platform_admin")

    @property
    def is_member(self) -> bool:
        return self.tier in ("member", "contributor", "org_admin", "platform_admin")


def get_current_user(request: Request) -> UserContext | None:
    """Extract the authenticated user from request state.

    Returns None if auth is disabled or user is not authenticated.
    Use this in route handlers to get user context.
    """
    return getattr(request.state, "user", None)


def require_user(request: Request) -> UserContext:
    """Extract the authenticated user, raising 401 if not present.

    Use this in route handlers that require authentication.
    """
    user = get_current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


TIER_HIERARCHY = ["pending", "member", "contributor", "org_admin", "platform_admin"]


def require_tier(request: Request, min_tier: str) -> UserContext:
    """Require a minimum trust tier. Raises 403 if insufficient.

    Tier hierarchy: pending < member < contributor < org_admin < platform_admin
    """
    user = require_user(request)
    try:
        user_level = TIER_HIERARCHY.index(user.tier)
    except ValueError:
        raise HTTPException(status_code=403, detail="Insufficient permissions.") from None
    try:
        min_level = TIER_HIERARCHY.index(min_tier)
    except ValueError:
        raise HTTPException(status_code=500, detail=f"Invalid tier requirement: {min_tier}") from None
    if user_level < min_level:
        raise HTTPException(
            status_code=403,
            detail=f"Insufficient permissions. Requires {min_tier} tier or higher.",
        )
    return user


class AccountStoreUnavailable(Exception):
    """The user store can't be read, so nobody can be admitted or called banned."""


class TokenRevoked(Exception):
    """The token was issued before the user's password last changed."""


SESSION_REVOKED_DETAIL = "Session ended. Please sign in again."


def token_revoked(record: Any, claims: dict) -> bool:
    """True if the user's cut-off covers this token."""
    cutoff = getattr(record, "tokens_valid_after", 0) or 0
    if not cutoff:
        return False
    keep = getattr(record, "kept_session_id", "")
    if keep and claims.get("session_id") == keep:
        return False
    # A media cookie is judged by the token behind it, not by when it was minted.
    # iat has one-second resolution, so the same second counts as older.
    return float(claims.get("token_iat", claims.get("iat")) or 0) <= cutoff


def account_state(user_id: str, claims: dict) -> tuple[str, bool]:
    """Resolve ``(tier, banned)`` with a single local-store lookup.

    The local user store is authoritative. The JWT app_metadata tier only
    bootstraps users with no local record (e.g. created via create-admin.sh).
    If the store raises, fail closed with AccountStoreUnavailable: it cannot
    prove that the account is safe to admit, but that is not a ban either.
    Raises TokenRevoked for a token from before a password change; a ban wins.
    """
    jwt_tier = (claims.get("app_metadata") or {}).get("tier", "pending")
    try:
        from .users import get_user_store

        local_user = get_user_store().get_user(user_id) if user_id else None
    except Exception as e:
        logger.warning("User store unavailable: %s", type(e).__name__)
        raise AccountStoreUnavailable from e
    if local_user is None:
        return jwt_tier, False
    banned = bool(getattr(local_user, "banned_at", 0))
    # Without a sub there is no token to judge (the login tier overlay).
    if not banned and claims.get("sub") and token_revoked(local_user, claims):
        raise TokenRevoked
    return (local_user.tier or jwt_tier), banned


def effective_tier(user_id: str, claims: dict) -> str:
    """Resolve a user's tier. The single source of truth for middleware, /me, WS and docs.

    Bans are separate from tier, see ``is_banned`` / ``account_state``.
    Raises AccountStoreUnavailable when the user store cannot be read: answer
    503, because "pending" would ask a confirmed member to confirm their email.
    """
    return account_state(user_id, claims)[0]


def is_banned(user: Any) -> bool:
    """True if the user carries a ban.

    ``user`` is either a user record (checked directly) or a user id (looked
    up in the local store). Raises AccountStoreUnavailable if the store cannot
    be read: callers must refuse, but that is not a ban.
    """
    if user is None or user == "":
        return False
    if not isinstance(user, str):
        return bool(getattr(user, "banned_at", None))
    try:
        from .users import get_user_store

        record = get_user_store().get_user(user)
    except Exception as e:
        logger.warning("User store unavailable: %s", type(e).__name__)
        raise AccountStoreUnavailable from e
    return bool(record is not None and getattr(record, "banned_at", 0))


def _link_legacy_record(user_id: str, email: str) -> None:
    """Re-key an email-keyed local record to the GoTrue UUID (best effort)."""
    if not user_id or not email or user_id == email:
        return
    try:
        from .users import get_user_store

        store = get_user_store()
        if store.get_user(email) and not store.get_user(user_id):
            store.link_uuid(email, user_id)
    except Exception:
        logger.warning("link_uuid failed for %s", mask_email(email), exc_info=True)


def _decode_jwt(token: str) -> dict[str, Any]:
    """Decode and validate a Supabase JWT. Cached for 30s per token."""
    now = time.time()

    # Check cache first (avoids HMAC verification on every request)
    with _jwt_cache_lock:
        cached = _jwt_cache.get(token)
        if cached and now - cached[0] < _JWT_CACHE_TTL and now < cached[1].get("exp", float("inf")):
            return cached[1]

    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=JWT_ALGORITHMS, audience="authenticated")
    except jwt.ExpiredSignatureError as e:
        raise HTTPException(status_code=401, detail="Token expired") from e
    except jwt.InvalidTokenError as e:
        logger.debug(f"JWT validation failed: {e}")
        raise HTTPException(status_code=401, detail="Invalid token") from e

    with _jwt_cache_lock:
        # Evict stale entries if cache is full
        if len(_jwt_cache) >= _JWT_CACHE_MAX:
            cutoff = now - _JWT_CACHE_TTL
            stale = [k for k, (ts, _) in _jwt_cache.items() if ts < cutoff]
            for k in stale:
                del _jwt_cache[k]
            # If still full after eviction, clear oldest half
            if len(_jwt_cache) >= _JWT_CACHE_MAX:
                sorted_keys = sorted(_jwt_cache, key=lambda k: _jwt_cache[k][0])
                for k in sorted_keys[: len(sorted_keys) // 2]:
                    del _jwt_cache[k]
        _jwt_cache[token] = (now, payload)

    return payload


def _encode_media_token(user: UserContext, now: int | None = None) -> str:
    """Create a short-lived token containing only the claims media access needs."""
    issued_at = int(time.time()) if now is None else now
    session_id = user.raw_claims.get("session_id")
    return jwt.encode(
        {
            **({"session_id": session_id} if session_id else {}),
            "sub": user.user_id,
            "email": user.email,
            "app_metadata": {"tier": user.tier, "org_ids": list(user.org_ids)},
            "scope": "media",
            "aud": "ck_media",
            "iss": MEDIA_COOKIE_ISSUER,
            "iat": issued_at,
            "token_iat": user.raw_claims.get("iat", issued_at),
            "exp": issued_at + MEDIA_COOKIE_TTL,
        },
        JWT_SECRET,
        algorithm="HS256",
    )


def _decode_media_token(token: str) -> dict[str, Any]:
    """Validate the distinct, media-only cookie token."""
    try:
        claims = jwt.decode(
            token,
            JWT_SECRET,
            algorithms=JWT_ALGORITHMS,
            audience="ck_media",
            issuer=MEDIA_COOKIE_ISSUER,
        )
    except jwt.ExpiredSignatureError as e:
        raise HTTPException(status_code=401, detail="Media session expired") from e
    except jwt.InvalidTokenError as e:
        raise HTTPException(status_code=401, detail="Invalid media session") from e
    if claims.get("scope") != "media" or not claims.get("sub"):
        raise HTTPException(status_code=401, detail="Invalid media session")
    return claims


def _resolve_user(claims: dict[str, Any]) -> tuple[UserContext, bool]:
    """Build ``(user, banned)`` from verified claims.

    Supabase JWTs contain: sub (user_id), email, role, app_metadata, user_metadata.
    Raises HTTPException, TokenRevoked or AccountStoreUnavailable.
    """
    user_id = claims.get("sub", "")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: missing subject")
    email = claims.get("email", "")

    # Re-key a legacy email-keyed signup record to the real UUID (CRKY-61)
    # BEFORE resolving the tier, so the first request already sees the
    # local tier instead of the JWT one.
    _link_legacy_record(user_id, email)

    tier, banned = account_state(user_id, claims)
    org_ids = claims.get("app_metadata", {}).get("org_ids", [])
    return UserContext(user_id=user_id, email=email, tier=tier, org_ids=org_ids, raw_claims=claims), banned


class AuthMiddleware(BaseHTTPMiddleware):
    """FastAPI middleware that validates JWTs and injects user context.

    When CK_AUTH_ENABLED=false (default), all requests pass through
    with request.state.user = None. Existing endpoints work unchanged.

    When CK_AUTH_ENABLED=true, requests without a valid JWT get a 401,
    except for public paths (auth endpoints, static assets, health).
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)
        if AUTH_ENABLED:
            warn_if_domain_does_not_fit()

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.user = None

        if not AUTH_ENABLED:
            return await call_next(request)

        path = request.url.path

        # Before the public paths, so it covers login, refresh and sign-out too.
        if bad_origin(request):
            return JSONResponse(
                status_code=403, content={"detail": "This request came from another site.", "code": "bad_origin"}
            )

        # Skip auth for public paths
        if path in PUBLIC_PATHS or any(path.startswith(p) for p in PUBLIC_PREFIXES):
            # Weight sync endpoints are public for GET (nodes) but not POST (admin)
            if path.startswith("/api/system/weights/") and request.method == "POST":
                pass  # fall through to JWT validation below
            else:
                return await call_next(request)

        # Paths that bypass auth for GET only (e.g., /api/auth/me for pending page polling)
        if path in _PUBLIC_GET_ONLY and request.method == "GET":
            return await call_next(request)

        # Protected docs routes handle their own auth checks (CRKY-32).
        # Let the request through so the route handler can inspect request.state.user.
        _DOCS_PATHS = {"/docs", "/redoc", "/openapi.json"}
        if path in _DOCS_PATHS:
            # Try to populate user context (best-effort) but don't block
            token, _ = session_token(request)
            if token:
                try:
                    claims = _decode_jwt(token)
                    app_metadata = claims.get("app_metadata", {})
                    tier, banned = account_state(claims.get("sub", ""), claims)
                    if not banned:
                        request.state.user = UserContext(
                            user_id=claims.get("sub", ""),
                            email=claims.get("email", ""),
                            tier=tier,
                            org_ids=app_metadata.get("org_ids", []),
                            raw_claims=claims,
                        )
                except Exception:
                    pass
            return await call_next(request)

        # Skip auth for SPA fallback (non-API, non-WS GET requests serve index.html)
        if not path.startswith("/api/") and request.method == "GET":
            return await call_next(request)

        # Browser media elements cannot set Authorization headers, so GETs
        # under /api/preview also accept the narrowly scoped HttpOnly media cookie.
        # Other routes and methods require the session itself.
        token, _ = session_token(request)
        credentials = [(_decode_jwt, token)] if token else []
        if request.method == "GET" and path.startswith("/api/preview/") and not has_bearer(request):
            # Also tried when the session cookie turns out to be unusable.
            media_token = request.cookies.get(MEDIA_COOKIE_NAME, "")
            if media_token:
                credentials.append((_decode_media_token, media_token))

        refused = None
        for decode, credential in credentials:
            try:
                user, banned = _resolve_user(decode(credential))
                break
            except HTTPException as e:
                response = JSONResponse(status_code=e.status_code, content={"detail": e.detail})
            except TokenRevoked:
                response = JSONResponse(
                    status_code=401, content={"detail": SESSION_REVOKED_DETAIL, "code": "session_revoked"}
                )
            except AccountStoreUnavailable:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Service temporarily unavailable. Please try again."},
                    headers={"Retry-After": "2"},
                )
            refused = refused or response
        else:
            return refused or JSONResponse(status_code=401, content={"detail": "Missing Authorization header"})

        request.state.user = user
        user_id, email, tier = user.user_id, user.email, user.tier

        # Block banned users at the middleware level (tier is untouched)
        if banned:
            return JSONResponse(status_code=403, content={"detail": "Account suspended", "code": "banned"})

        # Auto-register user in local store on first auth.
        # Handles users created via create-admin.sh or GoTrue admin API
        # who don't have a local record yet.
        if user_id and email:
            try:
                from .users import get_user_store

                store = get_user_store()
                # Auto-register if not in local store at all
                if not store.get_user(user_id):
                    store.record_signup(user_id=user_id, email=email)
                    if tier != "pending":
                        store.set_tier(user_id, tier)

                # Ensure personal org exists (may be missing if approved via tier dropdown)
                from .orgs import get_org_store

                org_store = get_org_store()
                if not org_store.get_personal_org(user_id):
                    if tier != "pending":
                        # Use display name from user store if available
                        user_record = store.get_user(user_id)
                        display_name = user_record.name if user_record else ""
                        personal_org = org_store.ensure_personal_org(user_id, email, display_name=display_name)
                        from .gpu_credits import STARTER_CREDITS, add_contributed

                        if STARTER_CREDITS > 0:
                            add_contributed(personal_org.org_id, STARTER_CREDITS, kind="starter")
                    logger.info("Auto-created personal org for user_id=%s", user_id)
            except Exception:
                logger.warning("Auto-registration failed for user_id=%s", user_id, exc_info=True)

        return await call_next(request)
