"""Tests for web/edge-entrypoint.sh and edge static-retention config."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "web" / "edge-entrypoint.sh"
HOUR = 3600


def _write_file(path: Path, content: str, age_hours: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if age_hours is not None:
        mtime = time.time() - age_hours * HOUR
        os.utime(path, (mtime, mtime))
    return path


def _run_entrypoint(
    src: Path,
    dest: Path,
    extra_env: dict[str, str] | None = None,
    cmd: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("CK_EDGE_STATIC", None)
    env.pop("CK_EDGE_STATIC_KEEP_HOURS", None)
    env["CK_EDGE_STATIC_SRC"] = str(src)
    env["CK_EDGE_STATIC_DEST"] = str(dest)
    if extra_env:
        env.update(extra_env)
    command = cmd if cmd is not None else ["sh", "-c", "printf 'RAN:%s\\n' \"$*\"", "_", "ok"]
    return subprocess.run(
        ["sh", str(SCRIPT), *command],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "http://files.disabled.invalid"),
        ({"CKWEB_FILE_BASE": "files.example.com"}, "files.example.com"),
        ({"CKWEB_FILE_BASE": "files.example.com", "CK_FILE_SITE_ADDRESS": ""}, "files.example.com"),
        (
            {"CKWEB_FILE_BASE": "files.example.com", "CK_FILE_SITE_ADDRESS": "http://files.example.com"},
            "http://files.example.com",
        ),
    ],
)
@pytest.mark.parametrize("static", ["true", "false"])
def test_file_host_address_falls_back_to_the_old_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str, static: str
) -> None:
    monkeypatch.delenv("CKWEB_FILE_BASE", raising=False)
    monkeypatch.delenv("CK_FILE_SITE_ADDRESS", raising=False)
    result = _run_entrypoint(
        tmp_path / "src",
        tmp_path / "dest",
        {**env, "CK_EDGE_STATIC": static},
        cmd=["sh", "-c", 'printf "%s" "$CK_FILE_SITE_ADDRESS"'],
    )
    assert result.returncode == 0
    assert result.stdout == expected


def test_copies_assets_refreshes_mtime_and_execs_command(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    _write_file(src / "chunks" / "new.js", "new", age_hours=120)
    _write_file(src / "chunks" / "shared.js", "same", age_hours=120)
    _write_file(src / "css" / "app.css", "body{}", age_hours=120)
    shared_dest = _write_file(dest / "chunks" / "shared.js", "same", age_hours=120)
    old_inode = shared_dest.stat().st_ino

    started = time.time()
    result = _run_entrypoint(
        src,
        dest,
        cmd=["sh", "-c", "printf '%s\\n' \"$@\"", "_", "caddy", "run", "--config", "/etc/caddy/Caddyfile"],
    )

    assert result.returncode == 0
    assert result.stdout.splitlines() == ["caddy", "run", "--config", "/etc/caddy/Caddyfile"]
    assert (dest / "chunks" / "new.js").read_text(encoding="utf-8") == "new"
    assert (dest / "css" / "app.css").read_text(encoding="utf-8") == "body{}"
    assert (dest / "chunks" / "new.js").stat().st_mtime >= started - 2
    assert (dest / "chunks" / "shared.js").stat().st_mtime >= started - 2
    assert (dest / "chunks" / "shared.js").stat().st_ino == old_inode


def test_keeps_recent_old_files_and_prunes_expired_and_empty_dirs(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    _write_file(src / "chunks" / "current.js", "cur")
    recent = _write_file(dest / "chunks" / "recent.js", "rec", age_hours=47)
    expired = _write_file(dest / "old-build" / "nested" / "expired.js", "exp", age_hours=49)
    empty_dir = dest / "empty-dir"
    empty_dir.mkdir(parents=True)

    result = _run_entrypoint(src, dest)

    assert result.returncode == 0
    assert result.stdout.strip() == "RAN:ok"
    assert (dest / "chunks" / "current.js").exists()
    assert recent.exists()
    assert not expired.exists()
    assert not (dest / "old-build").exists()
    assert not empty_dir.exists()
    assert dest.exists()


def test_custom_keep_hours_and_leading_zero_and_zero(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    _write_file(src / "chunks" / "current.js", "cur", age_hours=100)
    keep_me = _write_file(dest / "chunks" / "keep.js", "keep", age_hours=6)
    drop_me = _write_file(dest / "chunks" / "drop.js", "drop", age_hours=10)

    # Leading zero must not be parsed as invalid octal.
    result = _run_entrypoint(src, dest, extra_env={"CK_EDGE_STATIC_KEEP_HOURS": "08"})
    assert result.returncode == 0
    assert result.stderr == ""
    assert keep_me.exists()
    assert not drop_me.exists()
    assert (dest / "chunks" / "current.js").exists()

    # Keep hours = 0 deletes old foreign files, never the current build.
    stale_foreign = _write_file(dest / "chunks" / "foreign.js", "old", age_hours=1)
    result_zero = _run_entrypoint(src, dest, extra_env={"CK_EDGE_STATIC_KEEP_HOURS": "0"})
    assert result_zero.returncode == 0
    assert not stale_foreign.exists()
    assert (dest / "chunks" / "current.js").exists()


@pytest.mark.parametrize("bad_value", ["abc", "-5", "48h", "1.5", "48 1", "9999999999"])
def test_invalid_keep_hours_falls_back_to_48_with_message(tmp_path: Path, bad_value: str) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    _write_file(src / "chunks" / "new.js", "new")
    recent = _write_file(dest / "chunks" / "recent.js", "rec", age_hours=47)
    expired = _write_file(dest / "chunks" / "expired.js", "exp", age_hours=49)

    result = _run_entrypoint(src, dest, extra_env={"CK_EDGE_STATIC_KEEP_HOURS": bad_value})

    assert result.returncode == 0
    assert result.stdout.strip() == "RAN:ok"
    assert bad_value in result.stderr
    assert "48" in result.stderr
    assert (dest / "chunks" / "new.js").exists()
    assert recent.exists()
    assert not expired.exists()


def test_disabled_when_ck_edge_static_is_false(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    _write_file(src / "chunks" / "new.js", "new")
    old = _write_file(dest / "chunks" / "old.js", "old", age_hours=200)

    result = _run_entrypoint(
        src,
        dest,
        extra_env={"CK_EDGE_STATIC": "false", "CK_EDGE_STATIC_KEEP_HOURS": "0"},
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "RAN:ok"
    assert not (dest / "chunks" / "new.js").exists()
    assert old.exists()


def test_unwritable_dest_logs_and_still_starts(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write_file(src / "chunks" / "new.js", "new")
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file", encoding="utf-8")

    result = _run_entrypoint(src, blocker)

    assert result.returncode == 0
    assert result.stdout.strip() == "RAN:ok"
    assert result.stderr.strip() != ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod read-only checks")
def test_readonly_dest_and_failed_cleanup_still_start(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write_file(src / "chunks" / "new.js", "new")

    ro_dest = tmp_path / "ro-dest"
    ro_dest.mkdir()
    ro_dest.chmod(0o555)
    try:
        ro_result = _run_entrypoint(src, ro_dest)
    finally:
        ro_dest.chmod(0o755)
    assert ro_result.returncode == 0
    assert ro_result.stdout.strip() == "RAN:ok"
    assert "not writable" in ro_result.stderr.lower()

    # Writable root, read-only subdir with expired file -> cleanup fails, start succeeds.
    partial_dest = tmp_path / "partial-dest"
    ro_sub = partial_dest / "old-sub"
    expired = _write_file(ro_sub / "expired.js", "exp", age_hours=49)
    ro_sub.chmod(0o555)
    try:
        partial_result = _run_entrypoint(src, partial_dest)
    finally:
        ro_sub.chmod(0o755)
    assert partial_result.returncode == 0
    assert partial_result.stdout.strip() == "RAN:ok"
    assert (partial_dest / "chunks" / "new.js").exists()
    assert expired.exists()
    assert "failed to delete" in partial_result.stderr.lower()


def test_rolling_update_keeps_both_old_and_new_edge_assets(tmp_path: Path) -> None:
    v1_src = tmp_path / "v1"
    v2_src = tmp_path / "v2"
    volume = tmp_path / "volume"
    _write_file(v1_src / "chunks" / "v1.js", "v1", age_hours=72)
    _write_file(v1_src / "chunks" / "shared.js", "shared")
    _write_file(v2_src / "chunks" / "v2.js", "v2")
    _write_file(v2_src / "chunks" / "shared.js", "shared")

    # Start v1, then roll out v2, then start a second v1 container on the same volume.
    assert _run_entrypoint(v1_src, volume).returncode == 0
    assert _run_entrypoint(v2_src, volume).returncode == 0
    assert (volume / "chunks" / "v1.js").exists()
    assert (volume / "chunks" / "v2.js").exists()
    assert (volume / "chunks" / "shared.js").exists()

    assert _run_entrypoint(v1_src, volume).returncode == 0
    assert (volume / "chunks" / "v1.js").exists()
    assert (volume / "chunks" / "v2.js").exists()
    assert (volume / "chunks" / "shared.js").exists()


def test_dockerfile_compose_env_and_docs_configuration() -> None:
    dockerfile = (REPO_ROOT / "web" / "Dockerfile.web").read_text(encoding="utf-8")
    assert "/srv/static-image/_next/static" in dockerfile
    assert "edge-entrypoint.sh" in dockerfile
    assert 'ENTRYPOINT ["/usr/local/bin/edge-entrypoint.sh"]' in dockerfile
    assert 'CMD ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]' in dockerfile
    assert "COPY --from=build /app/.next/static /srv/static/_next/static" not in dockerfile

    for name in ("docker-compose.web.yml", "docker-compose.dev.yml"):
        data = yaml.safe_load((REPO_ROOT / "deploy" / name).read_text(encoding="utf-8"))
        edge = data["services"]["caddy-edge"]
        assert "edge-static:/srv/static/_next/static" in edge["volumes"]
        assert any("CK_EDGE_STATIC_KEEP_HOURS" in item for item in edge["environment"])
        assert "edge-static" in data["volumes"]

    reload_data = yaml.safe_load((REPO_ROOT / "deploy" / "docker-compose.reload.yml").read_text(encoding="utf-8"))
    assert "edge-static" not in (reload_data.get("volumes") or {})

    env_example = (REPO_ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")
    assert "CK_EDGE_STATIC_KEEP_HOURS=48" in env_example

    deploy_md = (REPO_ROOT / "deploy" / "DEPLOY.md").read_text(encoding="utf-8")
    assert "CK_EDGE_STATIC_KEEP_HOURS" in deploy_md
    assert "edge-static" in deploy_md
    assert "Each Swarm node has its own local `edge-static` volume" in deploy_md
