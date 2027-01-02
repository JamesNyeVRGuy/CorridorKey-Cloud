"""The setup docs point to the compose files in deploy/."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("doc_name", ["README.md", "CONTRIBUTING.md"])
def test_docs_direct_users_to_deploy_compose_files(doc_name: str) -> None:
    text = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
    assert "docker-compose.web.yml" in text
    assert "docker-compose.dev.yml" in text
    assert "deploy/DEPLOY.md" in text
