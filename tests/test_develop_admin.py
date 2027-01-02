"""The development admin script requires a password and escapes credentials safely.

The script runs for real, from a copy of develop/scripts/admin.sh, with stand-ins
for `curl` and `docker` first on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from web.api.routes.auth import MIN_PASSWORD_LENGTH

ADMIN_SCRIPT = Path(__file__).resolve().parents[1] / "develop" / "scripts" / "admin.sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")

SERVICE_KEY = "service-key-secret"
DB_PASSWORD = "db-password-secret"

# Records each call, then answers with the reply configured for "METHOD path".
CURL_STUB = """
import json, os, sys
args = sys.argv[1:]
url = next(a for a in args if a.startswith("http"))
method = args[args.index("-X") + 1] if "-X" in args else "GET"
body = sys.stdin.read() if "@-" in args else (args[args.index("-d") + 1] if "-d" in args else "")
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({"tool": "curl", "args": args, "url": url, "body": body}) + "\\n")
replies = json.load(open(os.environ["STUB_REPLIES"]))
key = method + " " + url.split("/", 3)[3]
if key not in replies:
    sys.exit("curl: (7) Failed to connect")
print(json.dumps(replies[key]))
"""

# Records `docker compose exec` calls and reads SQL sent on stdin.
DOCKER_STUB = """
import json, os, sys
args = sys.argv[1:]
stdin = sys.stdin.read() if args[:2] == ["compose", "exec"] else ""
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({"tool": "docker", "args": args, "stdin": stdin}) + "\\n")
if args[:2] == ["compose", "exec"]:
    print(os.environ.get("STUB_SQL", "UPDATE 1"))
"""


class Sandbox:
    def __init__(self, tmp_path: Path):
        self.develop = tmp_path / "develop"
        scripts = self.develop / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy(ADMIN_SCRIPT, scripts / "admin.sh")
        (self.develop / ".env").write_text(
            f"SERVICE_ROLE_KEY={SERVICE_KEY}\nPOSTGRES_PASSWORD={DB_PASSWORD}\n",
            encoding="utf-8",
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, code in (("curl", CURL_STUB), ("docker", DOCKER_STUB)):
            stub = bin_dir / name
            stub.write_text(f"#!{sys.executable}\n{code}", encoding="utf-8")
            stub.chmod(0o755)
        self.log = tmp_path / "calls.jsonl"
        self.replies = tmp_path / "replies.json"
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(self.log),
            "STUB_REPLIES": str(self.replies),
        }

    def run(self, *args: str, replies: dict | None = None, **env: str):
        all_replies = {"GET health": {"status": "ok"}, **(replies or {})}
        self.replies.write_text(json.dumps(all_replies), encoding="utf-8")
        return subprocess.run(
            ["bash", str(self.develop / "scripts" / "admin.sh"), *args],
            env={**self.env, **env},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_tty(self, *args: str, typed: bytes, replies: dict | None = None):
        all_replies = {"GET health": {"status": "ok"}, **(replies or {})}
        self.replies.write_text(json.dumps(all_replies), encoding="utf-8")
        keyboard, terminal = os.openpty()
        try:
            os.write(keyboard, typed)
            return subprocess.run(
                ["bash", str(self.develop / "scripts" / "admin.sh"), *args],
                env=self.env,
                stdin=terminal,
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            os.close(keyboard)
            os.close(terminal)

    def calls(self, tool: str) -> list[dict]:
        if not self.log.exists():
            return []
        lines = self.log.read_text(encoding="utf-8").splitlines()
        return [call for call in map(json.loads, lines) if call["tool"] == tool]


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


def test_missing_email_prints_usage_and_exits_2(sandbox: Sandbox) -> None:
    result = sandbox.run()
    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert not sandbox.calls("curl") and not sandbox.calls("docker")


def test_admin_needs_a_password_when_there_is_no_terminal(sandbox: Sandbox) -> None:
    result = sandbox.run("a@example.com")
    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert not sandbox.calls("curl") and not sandbox.calls("docker")


def test_typed_password_keeps_its_spaces(sandbox: Sandbox) -> None:
    password = "  pw with space  "
    result = sandbox.run_tty(
        "a@example.com",
        typed=(password + "\n").encode() * 2,
        replies={"POST admin/users": {"id": "u1"}},
    )
    assert result.returncode == 0, result.stderr
    assert password not in result.stdout + result.stderr
    post_call = next(c for c in sandbox.calls("curl") if c["url"].endswith("/admin/users"))
    assert json.loads(post_call["body"])["password"] == password


def test_mismatched_typed_passwords_are_refused(sandbox: Sandbox) -> None:
    result = sandbox.run_tty("a@example.com", typed=b"password-one\npassword-two\n")
    assert result.returncode == 2
    assert "do not match" in result.stderr
    assert not sandbox.calls("curl") and not sandbox.calls("docker")


def test_empty_typed_password_is_refused(sandbox: Sandbox) -> None:
    result = sandbox.run_tty("a@example.com", typed=b"\n\n")
    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert not sandbox.calls("curl") and not sandbox.calls("docker")


def test_short_password_is_refused_before_anything_is_sent(sandbox: Sandbox) -> None:
    password = "x" * (MIN_PASSWORD_LENGTH - 1)
    result = sandbox.run("a@example.com", password, replies={"POST admin/users": {"id": "u1"}})
    assert result.returncode == 2
    assert f"at least {MIN_PASSWORD_LENGTH} characters" in result.stderr
    assert not sandbox.calls("curl") and not sandbox.calls("docker")
    result = sandbox.run("a@example.com", password + "x", replies={"POST admin/users": {"id": "u1"}})
    assert result.returncode == 0, result.stderr


def test_new_admin_never_prints_password_and_escapes_credentials(sandbox: Sandbox) -> None:
    email, password = """o'brien"\\$@example.com""", """  p'a"s\\s $word  """
    result = sandbox.run(email, password, replies={"POST admin/users": {"id": "u1"}})
    assert result.returncode == 0, result.stderr
    assert "Admin user ready" in result.stdout
    assert password not in result.stdout + result.stderr
    post_call = next(c for c in sandbox.calls("curl") if c["url"].endswith("/admin/users"))
    body = json.loads(post_call["body"])
    assert body["email"] == email
    assert body["password"] == password


def test_existing_account_with_a_quote_in_the_email_is_promoted(sandbox: Sandbox) -> None:
    result = sandbox.run(
        "O'Brien@example.com",
        "pw12345678",
        replies={
            "POST admin/users": {"error_code": "email_exists"},
            "GET admin/users": {"users": [{"id": "u7", "email": "o'brien@example.com"}]},
            "PUT admin/users/u7": {"id": "u7"},
        },
    )
    assert result.returncode == 0, result.stderr
    assert "Updated user u7 to platform_admin" in result.stdout


def test_signup_and_sql_fallback_escape_credentials_and_never_print_password(sandbox: Sandbox) -> None:
    email, password = """o'brien"\\$@example.com""", """  p'a"s\\s $word  """
    result = sandbox.run(
        email,
        password,
        replies={
            "POST admin/users": {"error_code": "email_exists"},
            "GET admin/users": {"users": []},
            "POST signup": {"error_code": "signup_disabled"},
        },
    )
    assert result.returncode == 0, result.stderr
    assert "Admin user ready" in result.stdout
    assert password not in result.stdout + result.stderr
    signup_call = next(c for c in sandbox.calls("curl") if c["url"].endswith("/signup"))
    body = json.loads(signup_call["body"])
    assert body["email"] == email
    assert body["password"] == password
    (docker_call,) = sandbox.calls("docker")
    assert f"email={email}" in docker_call["args"]
    assert ":'email'" in docker_call["stdin"] and email not in docker_call["stdin"]
