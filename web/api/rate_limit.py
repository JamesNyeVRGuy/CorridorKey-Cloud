"""Per-tier REST rate limits, shared through Redis when configured.

Uses a sliding window keyed by user_id (from JWT) or client IP (for
unauthenticated requests), with limits configurable per trust tier.
When Redis is unconfigured or temporarily unreachable, falls back to
an in-memory sliding window.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections import defaultdict

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

_LUA_CHECK_AND_RECORD = """\
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms - tonumber(ARGV[2]))
local count = redis.call('ZCARD', KEYS[1])
if count >= tonumber(ARGV[1]) then return {0, 0} end
redis.call('ZADD', KEYS[1], now_ms, now_ms .. ':' .. ARGV[3])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return {1, tonumber(ARGV[1]) - count - 1}
"""

_LUA_CHECK_AND_RECORD_ALL = """\
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local window_ms = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
for i = 1, #KEYS do
    redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now_ms - window_ms)
    if redis.call('ZCARD', KEYS[i]) >= limit then return 0 end
end
for i = 1, #KEYS do
    redis.call('ZADD', KEYS[i], now_ms, now_ms .. ':' .. ARGV[3] .. ':' .. i)
    redis.call('PEXPIRE', KEYS[i], window_ms)
end
return 1
"""

# Rate limits per tier: (requests_per_minute, jobs_per_hour)
# Set to (0, 0) for unlimited
# Note: a single page load triggers 5-8 API calls, so limits must
# accommodate normal browsing patterns (page nav, polling, uploads)
TIER_LIMITS: dict[str, tuple[int, int]] = {
    "pending": (30, 0),  # Limited — can check status and auth endpoints
    "member": (300, 30),  # Normal usage (~5 pages/min with full refresh)
    "contributor": (600, 60),  # Higher limits for power users
    "org_admin": (600, 60),  # Same as contributor
    "platform_admin": (0, 0),  # Unlimited
}

# Default for unknown tiers or unauthenticated
DEFAULT_LIMIT = (120, 10)

# Auth-sensitive endpoints get a much tighter per-IP limit to slow
# down enumeration, credential stuffing, and automated signups.
# 10 req/min is enough for a human to make a few typos; not enough
# for bulk probing.
_AUTH_RATE_LIMIT = 10  # requests per minute per IP (override: CK_AUTH_RATE_LIMIT)

# Password changes require re-authentication and get a tighter sliding window
# keyed by both user_id and client IP to slow down password guessing with a
# stolen session token.
PASSWORD_CHANGE_RATE_LIMIT = 5  # override: CK_PASSWORD_CHANGE_RATE_LIMIT
PASSWORD_CHANGE_WINDOW_SECONDS = 900  # 15 minutes


def _auth_rate_limit() -> int:
    try:
        return max(1, int(os.environ.get("CK_AUTH_RATE_LIMIT", "")))
    except ValueError:
        return _AUTH_RATE_LIMIT


def _password_change_rate_limit() -> int:
    try:
        return max(1, int(os.environ.get("CK_PASSWORD_CHANGE_RATE_LIMIT", "")))
    except ValueError:
        return PASSWORD_CHANGE_RATE_LIMIT


_AUTH_RATE_PREFIXES = (
    "/api/auth/signup",
    "/api/auth/register",
    "/api/auth/resend-confirmation",
    "/api/auth/verify",
    "/api/auth/login",
    "/api/auth/invite/consume",
    "/api/auth/invite/validate",
    "/api/auth/reset-password",
    "/api/auth/forgot-password",
    "/api/auth/confirmed",
)


def _client_ip(request: Request) -> str:
    """The client address used as the rate-limit key.

    Forwarded headers are resolved before this runs: ``TrustedEdgeHeadersMiddleware``
    (web/api/proxy_headers.py) rewrites ``request.client`` from X-Forwarded-For only
    on the mTLS listener and strips the header everywhere else. Reading the header
    here again would let a client choose its own rate-limit key.
    """
    return request.client.host if request.client else "unknown"


# Paths that are never rate-limited (high-frequency or critical)
EXEMPT_PREFIXES = (
    "/_app/",
    "/api/health",
    "/api/auth/status",
    "/api/auth/me",
    "/api/nodes/",  # Node agent endpoints (auth via per-node tokens, not JWT)
    "/api/system/vram",  # VRAM polling (every 10s)
    "/api/farm",  # Node list refresh on WS events
    "/api/status",  # Public status page (CRKY-51)
)


_CLEANUP_INTERVAL = 600  # run cleanup every 10 minutes
_STALE_KEY_AGE = 3600  # remove keys with no activity for 1 hour
_REDIS_FAILURE_COOLDOWN = 5.0
_redis_failure_lock = threading.Lock()
_redis_retry_after = 0.0


def _redis_eval(script: str, keys: list[str], args: list[object]):
    """Run a rate limit script, suppressing retries briefly after Redis errors."""
    global _redis_retry_after
    from . import distributed

    with _redis_failure_lock:
        now = time.monotonic()
        if now < _redis_retry_after:
            return None
        try:
            client = distributed.shared_client()
            if client is None:
                return None
            result = client.eval(script, len(keys), *keys, *args)
        except Exception:
            _redis_retry_after = time.monotonic() + _REDIS_FAILURE_COOLDOWN
            logger.warning("Redis rate limit check failed; using in-memory window", exc_info=True)
            return None
        _redis_retry_after = 0.0
        return result


class _SlidingWindow:
    """Thread-safe sliding window counter with automatic stale key cleanup."""

    def __init__(self, namespace: str = "default", stale_after: float = _STALE_KEY_AGE):
        self.namespace = namespace
        self._stale_after = stale_after  # must cover the longest window used
        self._lock = threading.Lock()
        # {key: [timestamp, timestamp, ...]}
        self._windows: dict[str, list[float]] = defaultdict(list)
        self._last_cleanup = time.time()

    def check_and_record(self, key: str, limit: int, window_seconds: float) -> tuple[bool, int]:
        """Check if within limit, record if so.

        Returns (allowed: bool, remaining: int).
        """
        if limit <= 0:
            return True, 999  # Unlimited

        result = _redis_eval(
            _LUA_CHECK_AND_RECORD,
            [f"ck:rl:{self.namespace}:{key}"],
            [limit, int(window_seconds * 1000), uuid.uuid4().hex],
        )
        if result is not None:
            return bool(result[0]), int(result[1])

        now = time.time()
        cutoff = now - window_seconds

        with self._lock:
            # Periodic cleanup of stale keys (every 10 minutes)
            if now - self._last_cleanup > _CLEANUP_INTERVAL:
                self._cleanup_locked(now)

            # Prune old entries for this key
            entries = self._windows[key]
            self._windows[key] = [t for t in entries if t > cutoff]
            entries = self._windows[key]

            if len(entries) >= limit:
                return False, 0

            entries.append(now)
            return True, limit - len(entries)

    def check_and_record_all(self, keys: list[str], limit: int, window_seconds: float) -> bool:
        """Allow only if every key is under the limit, and record on all of them.

        A denial records nothing, so attempts blocked by one key (e.g. the
        user) don't use up another key's quota (e.g. a shared IP).
        """
        if limit <= 0:
            return True

        redis_keys = [f"ck:rl:{self.namespace}:{key}" for key in keys]
        result = _redis_eval(
            _LUA_CHECK_AND_RECORD_ALL,
            redis_keys,
            [int(window_seconds * 1000), limit, uuid.uuid4().hex],
        )
        if result is not None:
            return bool(result)

        now = time.time()
        cutoff = now - window_seconds

        with self._lock:
            if now - self._last_cleanup > _CLEANUP_INTERVAL:
                self._cleanup_locked(now)

            pruned = {}
            for key in keys:
                pruned[key] = [t for t in self._windows[key] if t > cutoff]
                self._windows[key] = pruned[key]
            if any(len(entries) >= limit for entries in pruned.values()):
                return False
            for entries in pruned.values():
                entries.append(now)
            return True

    def _cleanup_locked(self, now: float) -> None:
        """Remove keys with no recent entries. Must be called under self._lock."""
        cutoff = now - self._stale_after
        stale_keys = [k for k, v in self._windows.items() if not v or v[-1] < cutoff]
        if stale_keys:
            for k in stale_keys:
                del self._windows[k]
            logger.debug(f"Rate limiter cleanup: removed {len(stale_keys)} stale keys, {len(self._windows)} remaining")
        self._last_cleanup = now


# Global counters
_request_counter = _SlidingWindow("req")
_job_counter = _SlidingWindow("job")
_auth_counter = _SlidingWindow("auth")
_password_change_counter = _SlidingWindow("pw_change")


def check_password_change_rate_limit(user_id: str, ip: str) -> bool:
    """Enforce the per-user and per-IP password-change sliding window."""
    limit = _password_change_rate_limit()
    window = PASSWORD_CHANGE_WINDOW_SECONDS
    return _password_change_counter.check_and_record_all(
        [f"user:{user_id}:pw_change", f"ip:{ip}:pw_change"], limit, window
    )


def _get_rate_key(request: Request) -> tuple[str, str]:
    """Extract rate limit key and tier from request.

    Returns (key, tier). Key is user_id if authenticated, IP otherwise.
    """
    user = getattr(request.state, "user", None)
    if user and user.user_id:
        return f"user:{user.user_id}", user.tier
    ip = _client_ip(request)
    return f"ip:{ip}", ""


class RateLimitMiddleware(BaseHTTPMiddleware):
    """FastAPI middleware that enforces per-tier rate limits.

    Runs after AuthMiddleware (so request.state.user is populated).
    Returns 429 Too Many Requests with Retry-After header when exceeded.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path

        # Skip exempt paths and non-API GET requests (SPA pages)
        if any(path.startswith(p) for p in EXEMPT_PREFIXES):
            return await call_next(request)
        if not path.startswith("/api/") and request.method == "GET":
            return await call_next(request)

        # Auth-sensitive endpoints get a separate, tighter per-IP limit
        # regardless of tier. This fires BEFORE the general rate check
        # so enumeration bots hit the wall fast.
        if request.method == "POST" and any(path.startswith(p) for p in _AUTH_RATE_PREFIXES):
            ip = _client_ip(request)
            bucket = path.rstrip("/") or "/"
            auth_allowed, _ = _auth_counter.check_and_record(f"ip:{ip}:auth:{bucket}", _auth_rate_limit(), 60.0)
            if not auth_allowed:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many attempts. Try again shortly.", "code": "rate_limited"},
                    headers={"Retry-After": "60", "X-RateLimit-Remaining": "0"},
                )

        key, tier = _get_rate_key(request)
        req_limit, _ = TIER_LIMITS.get(tier, DEFAULT_LIMIT)

        # Check request rate (per minute)
        allowed, remaining = _request_counter.check_and_record(f"{key}:req", req_limit, 60.0)
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Try again shortly."},
                headers={"Retry-After": "60", "X-RateLimit-Remaining": "0"},
            )

        # Check job submission rate (per hour) for job endpoints
        if path.startswith("/api/jobs") and request.method == "POST":
            _, job_limit = TIER_LIMITS.get(tier, DEFAULT_LIMIT)
            job_allowed, job_remaining = _job_counter.check_and_record(f"{key}:job", job_limit, 3600.0)
            if not job_allowed:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Job submission rate limit exceeded. Try again later."},
                    headers={"Retry-After": "3600", "X-RateLimit-Remaining": "0"},
                )

        response = await call_next(request)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response
