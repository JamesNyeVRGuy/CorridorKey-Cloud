"""Tests for split file host site address configuration (CK_FILE_SITE_ADDRESS)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CADDYFILE = REPO_ROOT / "deploy" / "Caddyfile"
CADDY_IMAGE = "caddy:2-alpine"

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None,
    reason="Docker is not installed",
)


def _render_compose(
    compose_files: tuple[Path, ...],
    env_overrides: dict[str, str | None],
    tmp_path: Path,
) -> dict:
    # Copy files with env_file: .env into tmp_path so tests do not require deploy/.env.
    staged_files: list[str] = []
    needs_empty_env = False
    for index, src in enumerate(compose_files):
        text = src.read_text(encoding="utf-8")
        if ".env" in text:
            needs_empty_env = True
            target = tmp_path / f"{index}_{src.name}"
            target.write_text(text, encoding="utf-8")
            staged_files.append(str(target))
        else:
            staged_files.append(str(src))
    if needs_empty_env:
        (tmp_path / ".env").write_text("", encoding="utf-8")

    env = os.environ.copy()
    env.pop("CKWEB_FILE_BASE", None)
    env.pop("CK_FILE_SITE_ADDRESS", None)
    env.pop("CK_SITE_ADDRESS", None)
    env["POSTGRES_PASSWORD"] = "test-password"
    env["JWT_SECRET"] = "test-secret"
    env["CK_DOMAIN"] = "app.example.com"
    for key, value in env_overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value

    cmd = ["docker", "compose"]
    for path in staged_files:
        cmd.extend(["-f", path])
    cmd.extend(["config", "--format", "json"])

    result = subprocess.run(cmd, env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0, f"docker compose config failed:\n{result.stderr}"
    return json.loads(result.stdout)


def _adapt_caddyfile(env_vars: dict[str, str]) -> dict:
    have_image = subprocess.run(["docker", "image", "inspect", CADDY_IMAGE], capture_output=True).returncode == 0
    if not have_image and subprocess.run(["docker", "pull", "-q", CADDY_IMAGE], capture_output=True).returncode:
        pytest.skip("The Caddy image could not be downloaded")
    cmd = ["docker", "run", "--rm"]
    for key, value in env_vars.items():
        cmd.extend(["-e", f"{key}={value}"])
    cmd.extend(
        [
            "-v",
            f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
            CADDY_IMAGE,
            "caddy",
            "adapt",
            "--config",
            "/etc/caddy/Caddyfile",
            "--adapter",
            "caddyfile",
        ]
    )
    result = subprocess.run(cmd, text=True, capture_output=True, check=False)
    assert result.returncode == 0, f"caddy adapt failed:\n{result.stderr}"
    return json.loads(result.stdout)


def _servers_by_port(adapted: dict) -> dict[str, list[dict]]:
    by_port: dict[str, list[dict]] = {}
    for server in adapted["apps"]["http"]["servers"].values():
        for addr in server.get("listen", []):
            by_port.setdefault(addr, []).append(server)
    return by_port


def _host_route(servers: list[dict], host: str) -> dict | None:
    for server in servers:
        for route in server.get("routes", []):
            for matcher in route.get("match", []):
                if host in matcher.get("host", []):
                    return route
    return None


@pytest.mark.parametrize(
    ("name", "files"),
    [
        ("web", (REPO_ROOT / "deploy" / "docker-compose.web.yml",)),
        (
            "web+caddy",
            (
                REPO_ROOT / "deploy" / "docker-compose.web.yml",
                REPO_ROOT / "deploy" / "docker-compose.caddy.yml",
            ),
        ),
        ("dev", (REPO_ROOT / "deploy" / "docker-compose.dev.yml",)),
        ("reload", (REPO_ROOT / "deploy" / "docker-compose.reload.yml",)),
        ("develop", (REPO_ROOT / "develop" / "compose.yaml",)),
    ],
)
@pytest.mark.parametrize(
    ("env_overrides", "expected_edge_addr"),
    [
        ({"CKWEB_FILE_BASE": None, "CK_FILE_SITE_ADDRESS": None}, "http://files.disabled.invalid"),
        ({"CKWEB_FILE_BASE": "", "CK_FILE_SITE_ADDRESS": ""}, "http://files.disabled.invalid"),
        ({"CKWEB_FILE_BASE": "files.example.com", "CK_FILE_SITE_ADDRESS": None}, "files.example.com"),
        ({"CKWEB_FILE_BASE": "http://files.local:8080", "CK_FILE_SITE_ADDRESS": None}, "http://files.local:8080"),
        ({"CKWEB_FILE_BASE": "https://files.example.com", "CK_FILE_SITE_ADDRESS": None}, "https://files.example.com"),
        (
            {"CKWEB_FILE_BASE": "files.example.com", "CK_FILE_SITE_ADDRESS": "http://files.example.com"},
            "http://files.example.com",
        ),
    ],
)
def test_compose_renders_file_site_address(
    tmp_path: Path,
    name: str,
    files: tuple[Path, ...],
    env_overrides: dict[str, str | None],
    expected_edge_addr: str,
) -> None:
    rendered = _render_compose(files, env_overrides, tmp_path)
    edge_env = rendered["services"]["caddy-edge"]["environment"]
    assert edge_env["CK_FILE_SITE_ADDRESS"] == expected_edge_addr
    assert "CKWEB_FILE_BASE" not in edge_env

    if name in ("web", "web+caddy"):
        expected_base = env_overrides["CKWEB_FILE_BASE"] or ""
        api_env = rendered["services"]["corridorkey-api"]["environment"]
        assert api_env["CKWEB_FILE_BASE"] == expected_base
        web_args = rendered["services"]["corridorkey-web"]["build"]["args"]
        assert web_args["NEXT_PUBLIC_CKWEB_FILE_BASE"] == expected_base
        edge_args = rendered["services"]["caddy-edge"]["build"]["args"]
        assert edge_args["NEXT_PUBLIC_CKWEB_FILE_BASE"] == expected_base


def test_caddyfile_adapts_plain_http_for_outer_proxy() -> None:
    adapted = _adapt_caddyfile(
        {
            "CK_SITE_ADDRESS": ":80",
            "CKWEB_FILE_BASE": "files.example.com",
            "CK_FILE_SITE_ADDRESS": "http://files.example.com",
        }
    )
    by_port = _servers_by_port(adapted)
    assert ":443" not in by_port
    assert ":80" in by_port

    route = _host_route(by_port[":80"], "files.example.com")
    assert route is not None
    subroutes = route["handle"][0]["routes"]
    matched_paths = {path for sub in subroutes for matcher in sub.get("match", []) for path in matcher.get("path", [])}
    assert "/api/upload/*" in matched_paths
    assert "/api/preview/*" in matched_paths
    assert "/api/auth/media-cookie" in matched_paths
    assert "/api/auth/media-cookie/clear" in matched_paths
    assert any(
        h.get("handler") == "static_response" and h.get("status_code") == 404
        for sub in subroutes
        for h in sub.get("handle", [])
    )


def test_caddyfile_adapts_https_for_both_hosts() -> None:
    adapted = _adapt_caddyfile(
        {
            "CK_SITE_ADDRESS": "app.example.com",
            "CKWEB_FILE_BASE": "files.example.com",
            "CK_FILE_SITE_ADDRESS": "files.example.com",
        }
    )
    by_port = _servers_by_port(adapted)
    assert ":443" in by_port
    assert _host_route(by_port[":443"], "app.example.com") is not None
    assert _host_route(by_port[":443"], "files.example.com") is not None
    # Automatic HTTPS redirects remain enabled when not explicitly disabled.
    auto_https = adapted["apps"]["http"]["servers"].get("srv0", {}).get("automatic_https", {})
    assert not auto_https.get("disable", False)
    assert not auto_https.get("disable_redirects", False)


@pytest.mark.parametrize(
    ("site_addr", "file_site_addr", "expected_port", "expected_host"),
    [
        (":80", "http://files.disabled.invalid", ":80", "files.disabled.invalid"),
        (":80", "http://files.local:8080", ":8080", "files.local"),
        ("app.example.com", "https://files.example.com", ":443", "files.example.com"),
    ],
)
def test_caddyfile_adapts_disabled_and_explicit_schemes(
    site_addr: str,
    file_site_addr: str,
    expected_port: str,
    expected_host: str,
) -> None:
    adapted = _adapt_caddyfile(
        {
            "CK_SITE_ADDRESS": site_addr,
            "CK_FILE_SITE_ADDRESS": file_site_addr,
        }
    )
    by_port = _servers_by_port(adapted)
    if expected_port != ":443":
        assert ":443" not in by_port
    assert expected_port in by_port
    assert _host_route(by_port[expected_port], expected_host) is not None
