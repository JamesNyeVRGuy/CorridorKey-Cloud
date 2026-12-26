"""Structural checks for the root docker-compose.yml and setup documentation."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ROOT_COMPOSE = REPO_ROOT / "docker-compose.yml"


@pytest.fixture(scope="module")
def root_compose() -> dict:
    with ROOT_COMPOSE.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_root_compose_has_no_web_service_or_profile(root_compose: dict) -> None:
    services = root_compose.get("services") or {}
    assert "corridorkey-web" not in services
    for name, service in services.items():
        profiles = service.get("profiles") or []
        assert "web" not in profiles, f"service {name!r} still declares legacy 'web' profile"


def test_root_compose_keeps_cli_and_node_profiles(root_compose: dict) -> None:
    services = root_compose.get("services") or {}
    assert services["corridorkey"]["profiles"] == ["gpu"]
    assert services["corridorkey-cpu"]["profiles"] == ["cpu"]
    assert services["corridorkey-node"]["profiles"] == ["node"]


@pytest.mark.parametrize("doc_name", ["README.md", "CONTRIBUTING.md"])
def test_docs_direct_users_to_deploy_compose_files(doc_name: str) -> None:
    text = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
    assert "docker-compose.web.yml" in text
    assert "docker-compose.dev.yml" in text
    assert "deploy/DEPLOY.md" in text
