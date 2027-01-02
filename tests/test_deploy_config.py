"""The production compose file passes documented settings on, and the backup
scripts work from deploy/.env."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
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


# A stand-in for docker: "compose ... config --environment" prints the settings,
# "exec" runs a pg_dump that succeeds or fails as the test asks.
FAKE_DOCKER = """#!/bin/bash
if [ "$1" = compose ]; then
  printf 'POSTGRES_PASSWORD=secret\\nPOSTGRES_DB=mydb\\nCK_DB_CONTAINER=mydb-1\\n'
else
  echo "$*" >> "$FAKE_LOG"
  echo "-- partial output"
  exit "${FAKE_EXIT:-0}"
fi
"""


def _run_backup(
    tmp_path: Path, script: str, exit_code: int, **extra: str
) -> tuple[subprocess.CompletedProcess, Path, str]:
    (tmp_path / "scripts").mkdir()
    shutil.copy(DEPLOY / script, tmp_path / script)
    shutil.copy(DEPLOY / "scripts" / "env.sh", tmp_path / "scripts" / "env.sh")
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=secret\n")
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    backups = tmp_path / "backups"
    backups.mkdir()
    old = backups / ("ck_backup_old.sql.gz" if script == "backup-db.sh" else "corridorkey_old.sql.gz")
    old.write_bytes(b"old")
    os.utime(old, (0, 0))
    log = tmp_path / "log"
    env = {
        "PATH": f"{docker.parent}{os.pathsep}{os.environ['PATH']}",
        "CK_BACKUP_DIR": str(backups),
        "FAKE_LOG": str(log),
        "FAKE_EXIT": str(exit_code),
        **extra,
    }
    result = subprocess.run(["bash", str(tmp_path / script)], env=env, capture_output=True, text=True)
    return result, backups, log.read_text() if log.exists() else ""


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
@pytest.mark.parametrize("script", ["backup-db.sh", "backup.sh"])
def test_backup_reads_env(tmp_path: Path, script: str) -> None:
    result, backups, log = _run_backup(tmp_path, script, 0)
    assert result.returncode == 0, result.stderr
    assert "mydb-1 pg_dump -U supabase_admin -d mydb" in log
    assert "secret" not in log + result.stdout + result.stderr
    assert len(list(backups.iterdir())) == 1  # the new file; the old one is pruned


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
@pytest.mark.parametrize("script", ["backup-db.sh", "backup.sh"])
def test_failed_backup_leaves_no_file_and_keeps_old_ones(tmp_path: Path, script: str) -> None:
    result, backups, _ = _run_backup(tmp_path, script, 1, POSTGRES_PASSWORD="secret")
    assert result.returncode != 0
    assert [f.read_bytes() for f in backups.iterdir()] == [b"old"]
