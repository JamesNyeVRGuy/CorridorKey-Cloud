"""Keep self-hosted ports local and require explicit admin credentials."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_supabase_published_ports_default_to_loopback() -> None:
    compose = (REPO_ROOT / "deploy/docker-compose.supabase.yml").read_text(encoding="utf-8")
    assert compose.count('${SUPABASE_BIND_ADDR:-127.0.0.1}:') == 4


def test_monitoring_ports_default_to_loopback_and_require_password() -> None:
    compose = (REPO_ROOT / "deploy/docker-compose.monitoring.yml").read_text(encoding="utf-8")
    assert compose.count('${MONITORING_BIND_ADDR:-127.0.0.1}:') == 3
    assert '${GF_ADMIN_PASSWORD:?' in compose
    assert 'GF_ADMIN_PASSWORD:-admin' not in compose


def test_admin_bootstrap_has_no_default_password_and_does_not_print_it() -> None:
    script = (REPO_ROOT / "deploy/create-admin.sh").read_text(encoding="utf-8")
    assert "changeme123" not in script
    assert 'echo "  Password:' not in script
    assert "read -r -s" in script
