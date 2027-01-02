"""The production compose file passes documented settings on, and the backup
scripts work from deploy/.env."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import time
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


def _fake_bin(tmp_path: Path, name: str, text: str) -> None:
    program = tmp_path / "bin" / name
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text(text)
    program.chmod(0o755)


def _run_backup(
    tmp_path: Path,
    script: str,
    exit_code: int,
    *,
    args: tuple[str, ...] = (),
    cwd: Path | None = None,
    use_env_dir: bool = True,
    **extra: str,
) -> tuple[subprocess.CompletedProcess, Path, str]:
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy(DEPLOY / script, tmp_path / script)
    if script == "backup.sh":
        shutil.copy(DEPLOY / "backup-db.sh", tmp_path / "backup-db.sh")
    shutil.copy(DEPLOY / "scripts" / "env.sh", tmp_path / "scripts" / "env.sh")
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=secret\n")
    _fake_bin(tmp_path, "docker", FAKE_DOCKER)
    backups = tmp_path / "backups"
    backups.mkdir(exist_ok=True)
    old = backups / ("ck_backup_old.sql.gz" if script == "backup-db.sh" else "corridorkey_old.sql.gz")
    old.write_bytes(b"old")
    os.utime(old, (0, 0))
    log = tmp_path / "log"
    env = {
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_EXIT": str(exit_code),
        **({"CK_BACKUP_DIR": str(backups)} if use_env_dir else {}),
        **extra,
    }
    result = subprocess.run(
        ["bash", str(tmp_path / script), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    return result, backups, log.read_text() if log.exists() else ""


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
@pytest.mark.parametrize("script", ["backup-db.sh", "backup.sh"])
def test_backup_reads_env(tmp_path: Path, script: str) -> None:
    result, backups, log = _run_backup(tmp_path, script, 0)
    assert result.returncode == 0, result.stderr
    assert "mydb-1 pg_dump -U supabase_admin -d mydb" in log
    # Without this, pg_dump leaves out a missing schema and still succeeds.
    assert "--strict-names" in log
    assert "secret" not in log + result.stdout + result.stderr
    assert len(list(backups.iterdir())) == 1  # the new file; the old one is pruned


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
def test_both_backup_scripts_use_the_same_pg_dump_command(tmp_path: Path) -> None:
    res_db, backups_db, log_db = _run_backup(tmp_path / "db", "backup-db.sh", 0)
    res_sh, backups_sh, log_sh = _run_backup(tmp_path / "sh", "backup.sh", 0)
    assert res_db.returncode == 0, res_db.stderr
    assert res_sh.returncode == 0, res_sh.stderr
    assert log_sh == log_db
    assert list(backups_db.glob("ck_backup_*.sql.gz"))
    assert list(backups_sh.glob("corridorkey_*.sql.gz"))


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
def test_backup_scripts_keep_their_names_dirs_and_retention(tmp_path: Path) -> None:
    now = time.time()
    # backup.sh: 7-day default, relative CK_BACKUP_DIR resolved against caller cwd, ignores args.
    caller = tmp_path / "caller"
    caller.mkdir()
    rel_dir = caller / "rel_backups"
    rel_dir.mkdir()
    sh_9d = rel_dir / "corridorkey_9d.sql.gz"
    sh_9d.write_bytes(b"9d")
    os.utime(sh_9d, (now - 9 * 86400, now - 9 * 86400))
    res, _, _ = _run_backup(
        tmp_path / "sh",
        "backup.sh",
        0,
        args=(str(tmp_path / "ignored"),),
        cwd=caller,
        use_env_dir=False,
        CK_BACKUP_DIR="rel_backups",
    )
    assert res.returncode == 0, res.stderr
    assert not sh_9d.exists()
    assert len(list(rel_dir.glob("corridorkey_*.sql.gz"))) == 1
    assert not (tmp_path / "sh" / "rel_backups").exists()

    # backup.sh default dir is /var/backups/corridorkey when CK_BACKUP_DIR is unset.
    mkdir_log = tmp_path / "mkdir.log"
    _fake_bin(
        tmp_path / "def",
        "mkdir",
        f"#!/bin/bash\necho \"$*\" >> {mkdir_log}\nexit 1\n",
    )
    res_def, _, _ = _run_backup(tmp_path / "def", "backup.sh", 0, use_env_dir=False)
    assert res_def.returncode != 0
    assert mkdir_log.read_text().strip() == "-p /var/backups/corridorkey"

    # backup-db.sh: 30-day default, directory argument.
    custom = tmp_path / "custom"
    custom.mkdir()
    db_9d = custom / "ck_backup_9d.sql.gz"
    db_32d = custom / "ck_backup_32d.sql.gz"
    db_9d.write_bytes(b"9d")
    db_32d.write_bytes(b"32d")
    os.utime(db_9d, (now - 9 * 86400, now - 9 * 86400))
    os.utime(db_32d, (now - 32 * 86400, now - 32 * 86400))
    res_db, _, _ = _run_backup(
        tmp_path / "db",
        "backup-db.sh",
        0,
        args=(str(custom),),
        use_env_dir=False,
    )
    assert res_db.returncode == 0, res_db.stderr
    assert db_9d.exists()
    assert not db_32d.exists()
    assert len(list(custom.glob("ck_backup_*.sql.gz"))) == 2


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
@pytest.mark.parametrize("script", ["backup-db.sh", "backup.sh"])
def test_failed_backup_leaves_no_file_and_keeps_old_ones(tmp_path: Path, script: str) -> None:
    result, backups, _ = _run_backup(tmp_path, script, 1, POSTGRES_PASSWORD="secret")
    assert result.returncode != 0
    assert [f.read_bytes() for f in backups.iterdir()] == [b"old"]


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
def test_password_from_environment_is_enough_when_compose_fails(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    shutil.copy(DEPLOY / "scripts" / "env.sh", tmp_path / "scripts" / "env.sh")
    (tmp_path / ".env").write_text("broken\n")
    _fake_bin(tmp_path, "docker", "#!/bin/bash\nexit 1\n")
    result = subprocess.run(
        ["bash", "-c", "set -e; source scripts/env.sh; load_env POSTGRES_PASSWORD; echo went-on"],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}", "POSTGRES_PASSWORD": "secret"},
        capture_output=True,
        text=True,
    )
    assert result.stdout == "went-on\n", result.stderr
    assert "Warning" in result.stderr


DUMP = b"CREATE SCHEMA auth;\nCREATE SCHEMA ck;\n-- rows\n-- PostgreSQL database dump complete\n"

# Passes the script's first read of the backup, then stops early on the second.
FAILING_GUNZIP = """#!/bin/bash
echo x >> "$GUNZIP_CALLS"
if [ "$(wc -l < "$GUNZIP_CALLS")" -lt 2 ]; then exec "$REAL_GUNZIP" "$@"; fi
"$REAL_GUNZIP" "$@" | head -c 25
echo "gzip: read error" >&2
exit 1
"""

# "exec" stands for psql: it keeps the SQL it was sent.
RESTORE_DOCKER = """#!/bin/bash
if [ "$1" = compose ]; then
  printf 'POSTGRES_PASSWORD=secret\\nPOSTGRES_DB=mydb\\nCK_DB_CONTAINER=mydb-1\\n'
else
  echo "$*" >> "$FAKE_LOG"
  cat > "$PSQL_INPUT"
fi
"""


def _run_restore(
    tmp_path: Path,
    *args: str,
    gunzip: str | None = None,
    content: bytes | None = None,
    docker: str = RESTORE_DOCKER,
    **extra: str,
) -> tuple[subprocess.CompletedProcess, str, str]:
    (tmp_path / "scripts").mkdir()
    shutil.copy(DEPLOY / "restore-db.sh", tmp_path / "restore-db.sh")
    shutil.copy(DEPLOY / "scripts" / "env.sh", tmp_path / "scripts" / "env.sh")
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=secret\n")
    (tmp_path / "b.sql.gz").write_bytes(gzip.compress(DUMP) if content is None else content)
    _fake_bin(tmp_path, "docker", docker)
    if gunzip:
        _fake_bin(tmp_path, "gunzip", gunzip)
    log, sql = tmp_path / "log", tmp_path / "sql"
    env = {
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "PSQL_INPUT": str(sql),
        "GUNZIP_CALLS": str(tmp_path / "calls"),
        "REAL_GUNZIP": shutil.which("gunzip") or "gunzip",
        **extra,
    }
    result = subprocess.run(
        ["bash", str(tmp_path / "restore-db.sh"), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    return result, log.read_text() if log.exists() else "", sql.read_text() if sql.exists() else ""


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
def test_restore_reads_env_and_commits_last(tmp_path: Path) -> None:
    result, log, sql = _run_restore(tmp_path, "--yes", "b.sql.gz")
    assert result.returncode == 0, result.stderr
    assert "mydb-1 psql -U supabase_admin -d mydb" in log
    assert sql.startswith("BEGIN;\n")
    assert DUMP.decode() in sql
    assert sql.endswith("COMMIT;\n")


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
def test_restore_does_not_commit_after_a_read_error(tmp_path: Path) -> None:
    result, _, sql = _run_restore(tmp_path, "--yes", "b.sql.gz", gunzip=FAILING_GUNZIP)
    assert "BEGIN;" in sql
    assert "COMMIT" not in sql
    assert result.returncode != 0
    assert "Restore complete" not in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
@pytest.mark.parametrize(
    ("args", "content"),
    [
        (("--yes", "b.sql.gz"), gzip.compress(DUMP)[:30]),  # damaged
        (("--yes", "b.sql.gz"), gzip.compress(DUMP[:40])),  # incomplete
        (("b.sql.gz",), None),  # not confirmed
        (("--yes", "b.sql.gz", "b.sql.gz"), None),  # two files
    ],
)
def test_restore_refuses_before_touching_the_database(
    tmp_path: Path, args: tuple[str, ...], content: bytes | None
) -> None:
    result, log, _ = _run_restore(tmp_path, *args, content=content)
    assert result.returncode != 0
    assert log == ""


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
def test_restore_refuses_old_full_backup_and_explains_options(tmp_path: Path) -> None:
    full_dump = b"CREATE SCHEMA storage;\n" + DUMP
    result, log, _ = _run_restore(tmp_path, "--yes", "b.sql.gz", content=gzip.compress(full_dump))
    assert result.returncode != 0
    assert log == ""
    assert "Nothing was changed" in result.stderr
    assert "new backup" in result.stderr
    assert "empty database" in result.stderr
    assert "CREATE DATABASE" in result.stderr
    assert "psql" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="bash scripts")
def test_restore_does_not_guess_the_database_when_env_is_unreadable(tmp_path: Path) -> None:
    broken = RESTORE_DOCKER.replace("  printf", "  exit 1; printf", 1)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    result, log, _ = _run_restore(tmp_path / "a", "--yes", "b.sql.gz", docker=broken, POSTGRES_PASSWORD="secret")
    assert result.returncode != 0
    assert "POSTGRES_DB" in result.stderr
    assert log == ""
    target = {"POSTGRES_PASSWORD": "secret", "POSTGRES_DB": "stage", "CK_DB_CONTAINER": "stage-1"}
    result, log, _ = _run_restore(tmp_path / "b", "--yes", "b.sql.gz", docker=broken, **target)
    assert result.returncode == 0, result.stderr
    assert "stage-1 psql -U supabase_admin -d stage" in log


def _has_compose() -> bool:
    return bool(shutil.which("docker")) and (
        subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0
    )


@pytest.mark.skipif(not _has_compose(), reason="needs docker compose")
@pytest.mark.parametrize("no_gpu", [False, True])
def test_no_gpu_overlay_drops_the_gpu_request(no_gpu: bool) -> None:
    files = ["docker-compose.supabase.yml", "docker-compose.web.yml"] + ["docker-compose.no-gpu.yml"] * no_gpu
    command = ["docker", "compose", "--env-file", os.devnull]
    for name in files:
        command += ["-f", str(DEPLOY / name)]
    env = {**os.environ, "POSTGRES_PASSWORD": "x", "JWT_SECRET": "y"}
    env.pop("NVIDIA_VISIBLE_DEVICES", None)
    result = subprocess.run([*command, "config", "--format", "json"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    api = json.loads(result.stdout)["services"]["corridorkey-api"]
    devices = api.get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices")
    assert bool(devices) is not no_gpu
    assert api["environment"]["NVIDIA_VISIBLE_DEVICES"] == ("void" if no_gpu else "all")
