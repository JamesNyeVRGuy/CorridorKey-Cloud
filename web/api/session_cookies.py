"""Browser sessions in HttpOnly cookies.

``ck_access_<id>`` holds the access token and ``ck_refresh_<id>`` the refresh
token. A client asks for them with ``X-CK-Session: cookie``; without that header
the API returns tokens in the body, which is what scripts use.

Browsers attach cookies to requests other sites start, so a state-changing
request that relies on one must pass ``origin_allowed``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from typing import Any
from urllib.parse import urlsplit

import jwt
from fastapi import HTTPException, Request, Response
from starlette.requests import HTTPConnection

logger = logging.getLogger(__name__)

ACCESS_COOKIE_PATH = "/"
REFRESH_COOKIE_PATH = "/api/auth"
REFRESH_COOKIE_TTL = 30 * 24 * 3600  # idle limit: every refresh renews it
SESSION_HEADER = "X-CK-Session"

_DEFAULT_PORTS = {"http": 80, "https": 443}


def cookie_secure(request: Request) -> bool:
    """Use HTTPS automatically, with an override for local/proxy setups."""
    setting = (os.environ.get("CK_COOKIE_SECURE", "").strip() or os.environ.get("CK_MEDIA_COOKIE_SECURE", "")).strip()
    if setting.lower() in {"1", "true", "yes", "on"}:
        return True
    if setting.lower() in {"0", "false", "no", "off"}:
        return False
    return request.url.scheme == "https"


def _host_of(value: str) -> str:
    """Host name of a URL or a bare host. Empty if there is none."""
    value = value.strip()
    try:
        return urlsplit(value if "://" in value else f"//{value}").hostname or ""
    except ValueError:
        return ""


def _covers(domain: str, host: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def _site_host() -> str:
    from .email import site_url

    return _host_of(site_url())


def _file_host() -> str:
    return _host_of(os.environ.get("CKWEB_FILE_BASE", ""))


def _cookie_name(kind: str) -> str:
    """Cookie name of this deployment.

    A cookie with a Domain also reaches deployments on subdomains, such as
    beta.example.com, so each one needs its own name. It comes from the
    settings, not the request: all replicas agree, and a LAN address works.
    """
    return f"{kind}_{hashlib.sha256(_site_host().encode()).hexdigest()[:8]}"


def access_cookie_name() -> str:
    return _cookie_name("ck_access")


def refresh_cookie_name() -> str:
    return _cookie_name("ck_refresh")


def _configured_domain() -> str:
    setting = os.environ.get("CK_COOKIE_DOMAIN", "").strip()
    if setting:
        return _host_of(setting).strip(".")
    site, files = _site_host(), _file_host()
    return site if site and files != site and _covers(site, files) else ""


def cookie_domain(request: Request) -> str | None:
    """Domain for the access cookie, or None for a host-only cookie.

    None as well when the request came in on another host, such as a LAN
    address: browsers reject a cookie for a domain they are not on.
    """
    domain = _configured_domain()
    return domain if domain and _covers(domain, (request.url.hostname or "").lower()) else None


def warn_if_domain_does_not_fit() -> None:
    """Log at startup when the cookie domain misses the site or the separate file host."""
    site, files, domain = _site_host(), _file_host(), _configured_domain()
    setting = os.environ.get("CK_COOKIE_DOMAIN", "").strip()
    if setting and not (domain and _covers(domain, site)):
        logger.warning(
            "CK_COOKIE_DOMAIN (%s) does not contain the site (%s), so it is ignored. Use a domain such as example.com.",
            setting,
            site,
        )
    if files and files != site and not (domain and _covers(domain, files) and _covers(domain, site)):
        logger.warning(
            "No cookie domain covers both the site (%s) and the file host (%s), so cookie sessions will not work "
            "for uploads, previews and downloads. Set CK_COOKIE_DOMAIN to a domain that contains both.",
            site,
            files,
        )


def slim_access_token(token: str) -> str:
    """Re-sign a GoTrue access token without ``user_metadata``.

    That claim holds free-text signup fields, which can push the token over the
    4 KB a browser accepts in a cookie. Everything else stays: GoTrue and the
    password cut-off need it.
    """
    from . import auth

    try:
        # Only the signature matters here. Each later request checks the rest.
        claims = jwt.decode(
            token,
            auth.JWT_SECRET,
            algorithms=auth.JWT_ALGORITHMS,
            options={"verify_exp": False, "verify_iat": False, "verify_nbf": False, "verify_aud": False},
        )
    except jwt.InvalidTokenError as e:
        logger.error("GoTrue's access token does not match CK_JWT_SECRET: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Sign-in is not configured correctly on this server.") from e
    claims.pop("user_metadata", None)
    return jwt.encode(claims, auth.JWT_SECRET, algorithm="HS256")


def _delete(response: Response, request: Request, name: str, path: str, domain: str | None = None) -> None:
    response.delete_cookie(name, path=path, domain=domain, secure=cookie_secure(request), httponly=True, samesite="lax")


def set_session_cookies(response: Response, request: Request, data: dict[str, Any]) -> None:
    """Store the session GoTrue returned in ``data``."""
    domain = cookie_domain(request)
    if domain:
        # Two cookies of the same name could otherwise coexist.
        _delete(response, request, access_cookie_name(), ACCESS_COOKIE_PATH)
    flags = {"secure": cookie_secure(request), "httponly": True, "samesite": "lax"}
    response.set_cookie(
        access_cookie_name(),
        slim_access_token(data["access_token"]),
        max_age=int(data.get("expires_in") or 3600),
        path=ACCESS_COOKIE_PATH,
        domain=domain,
        **flags,
    )
    if data.get("refresh_token"):
        response.set_cookie(
            refresh_cookie_name(),
            data["refresh_token"],
            max_age=REFRESH_COOKIE_TTL,
            path=REFRESH_COOKIE_PATH,
            **flags,
        )


def clear_session_cookies(response: Response, request: Request) -> None:
    from .auth import MEDIA_COOKIE_NAME, MEDIA_COOKIE_PATH

    _delete(response, request, access_cookie_name(), ACCESS_COOKIE_PATH)
    domain = cookie_domain(request)
    if domain:
        _delete(response, request, access_cookie_name(), ACCESS_COOKIE_PATH, domain)
    _delete(response, request, refresh_cookie_name(), REFRESH_COOKIE_PATH)
    _delete(response, request, MEDIA_COOKIE_NAME, MEDIA_COOKIE_PATH)


def cookie_body(body: dict[str, Any]) -> dict[str, Any]:
    """The same response body without tokens. ``expires_at`` tells the page when to refresh."""
    out = {k: v for k, v in body.items() if k not in ("access_token", "refresh_token")}
    if not out.get("expires_at"):
        out["expires_at"] = int(time.time()) + int(out.get("expires_in") or 3600)
    return out


def has_bearer(conn: HTTPConnection) -> bool:
    return conn.headers.get("Authorization", "").startswith("Bearer ")


def session_token(conn: HTTPConnection) -> tuple[str, bool]:
    """Return ``(token, from_cookie)``. A Bearer header always wins over the cookie."""
    if has_bearer(conn):
        return conn.headers["Authorization"][7:], False
    token = conn.cookies.get(access_cookie_name(), "")
    return token, bool(token)


def wants_cookies(request: Request) -> bool:
    return request.headers.get(SESSION_HEADER, "").strip().lower() == "cookie"


def origin_allowed(conn: HTTPConnection) -> bool:
    """True if the page that sent this request is ours.

    Checks host and port, and requires https when the request itself arrived
    over https (or wss). On plain http the API cannot tell whether a TLS proxy
    without CK_EDGE_TRUSTED_PROXIES sits in front, so an https origin is kept.
    """
    origin = conn.headers.get("Origin", "").strip().lower()
    try:
        source = urlsplit(origin)
        default_port = _DEFAULT_PORTS.get(source.scheme)
        if default_port is None or not source.hostname:  # missing, "null" or not a web page
            return False
        target = urlsplit(f"//{conn.headers.get('Host', '').strip().lower()}")
        if (source.hostname, source.port or default_port) == (target.hostname, target.port or default_port):
            url = getattr(conn, "url", None)
            request_scheme = (getattr(url, "scheme", "") or "").lower()
            if request_scheme not in ("https", "wss") or source.scheme == "https":
                return True
    except ValueError:
        return False

    from .app import _resolve_cors_origins

    return origin in {o.rstrip("/").lower() for o in _resolve_cors_origins() if o != "*"}


def bad_origin(request: Request) -> bool:
    """True if this request could be forged by another site and must be refused."""
    if request.method in ("GET", "HEAD", "OPTIONS") or has_bearer(request):
        return False
    uses_cookies = (
        access_cookie_name() in request.cookies
        or refresh_cookie_name() in request.cookies
        or SESSION_HEADER in request.headers
    )
    # Browsers hold back Lax cookies on a cross-site POST, but would still obey
    # the response that clears them, so sign-out also checks a bare Origin.
    forced_sign_out = request.url.path == "/api/auth/logout" and "Origin" in request.headers
    return (uses_cookies or forced_sign_out) and not origin_allowed(request)
