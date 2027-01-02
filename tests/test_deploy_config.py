"""The production compose file passes documented settings on."""

from __future__ import annotations

from pathlib import Path

import yaml

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"

SETTINGS = {
    "CK_STARTER_CREDITS": "7200",
    "CK_MONTHLY_CREDITS": "7200",
    "CK_CREDIT_RATIO": "2.0",
    "CK_CREDIT_GRACE": "3600",
    "CK_CREDIT_SECONDS_PER_FRAME_INFERENCE": "1.5",
    "CK_QUOTA_PERSONAL_GB": "50",
    "CK_QUOTA_TEAM_GB": "200",
    "CK_ORG_DELETE_GRACE_DAYS": "7",
    "CK_MIN_NODE_VRAM_GB": "4",
    "CK_TURNSTILE_SITE_KEY": "",
    "CK_TURNSTILE_SECRET_KEY": "",
    "CK_PREVIEW_CACHE_TTL_DAYS": "7",
    "CK_PREVIEW_CACHE_MAX_GB": "20",
}


def test_api_gets_settings_from_env_with_code_defaults() -> None:
    compose = yaml.safe_load((DEPLOY / "docker-compose.web.yml").read_text(encoding="utf-8"))
    env = compose["services"]["corridorkey-api"]["environment"]
    for name, default in SETTINGS.items():
        assert f"{name}=${{{name}:-{default}}}" in env
