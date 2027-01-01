"""Sentry error monitoring setup.

Initializes Sentry SDK when CK_SENTRY_DSN is set. Captures unhandled
exceptions in FastAPI, background threads, and the node agent.
Environment-aware (dev/staging/prod) via CK_ENVIRONMENT.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

SENTRY_DSN = os.environ.get("CK_SENTRY_DSN", "").strip()
ENVIRONMENT = os.environ.get("CK_ENVIRONMENT", "development").strip()


_SECRET_HEADERS = {"authorization", "cookie", "x-refresh-token"}


def _is_secret_header(name: str) -> bool:
    name = name.lower()
    return name in _SECRET_HEADERS or (name.startswith("x-ck-") and "token" in name)


def _drop_secret_headers(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Remove credentials from the request headers. send_default_pii=False misses custom headers."""
    request = event.get("request")
    headers = request.get("headers") if isinstance(request, dict) else None
    if isinstance(headers, dict):
        request["headers"] = {k: v for k, v in headers.items() if not _is_secret_header(str(k))}
    return event


def init_sentry() -> None:
    """Initialize Sentry if DSN is configured. No-op otherwise."""
    if not SENTRY_DSN:
        return

    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            environment=ENVIRONMENT,
            integrations=[
                StarletteIntegration(transaction_style="endpoint"),
                FastApiIntegration(transaction_style="endpoint"),
            ],
            traces_sample_rate=0.1,
            send_default_pii=False,
            # Local variables and bodies of a failed request include passwords and tokens.
            include_local_variables=False,
            max_request_body_size="never",
            before_send=_drop_secret_headers,
            before_send_transaction=_drop_secret_headers,
        )
        logger.info(f"Sentry initialized (env={ENVIRONMENT})")
    except ImportError:
        logger.warning("sentry-sdk not installed, skipping Sentry init")
    except Exception as e:
        logger.warning(f"Sentry init failed: {e}")
