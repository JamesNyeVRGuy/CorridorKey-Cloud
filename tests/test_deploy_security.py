"""Self-hosted ports stay local and the admin scripts fail safely.

The scripts run for real, from a copy of deploy/, with stand-ins for `curl` and
`docker` first on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from web.api.routes.auth import MIN_PASSWORD_LENGTH

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")

SERVICE_KEY = "service-key-secret"
DB_PASSWORD = "db-password-secret"

# Records each call, then answers with the next reply queued for "METHOD /path".
CURL_STUB = """
import json, os, sys
args = sys.argv[1:]
url = next(a for a in args if a.startswith("http"))
method = args[args.index("-X") + 1] if "-X" in args else "GET"
headers = [open(a[1:]).read().strip() for a in args if a.startswith("@") and a != "@-"]
body = sys.stdin.read() if "@-" in args else ""
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps({"tool": "curl", "args": args, "url": url, "headers": headers, "body": body}) + "\\n")
replies = json.load(open(os.environ["STUB_REPLIES"]))
key = method + " " + url.split("/", 3)[3]
if key not in replies:
    sys.exit("curl: (7) Failed to connect")
print(json.dumps(replies[key]))
"""

# `docker exec` answers like psql. `docker compose` refuses missing required variables, like Compose.
DOCKER_STUB = """
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    stdin = sys.stdin.read() if args[0] == "exec" else ""
    log.write(json.dumps({"tool": "docker", "args": args, "stdin": stdin,
                          "pgpassword": os.environ.get("PGPASSWORD")}) + "\\n")
if args[0] == "exec":
    print(os.environ.get("STUB_SQL", "UPDATE 1"))
else:
    env = {}
    for line in open(args[args.index("--env-file") + 1]):
        if "=" in line and not line.startswith("#"):
            key, value = line.rstrip("\\n").split("=", 1)
            env[key] = value
    env.update(os.environ)
    for i, arg in enumerate(args):
        if arg == "-f":
            for name in re.findall(r"\\$\\{(\\w+):\\?", open(args[i + 1]).read()):
                if not env.get(name):
                    sys.exit(f"required variable {name} is missing a value")
"""


class Sandbox:
    def __init__(self, tmp_path: Path):
        self.deploy = tmp_path / "deploy"
        self.deploy.mkdir()
        for source in [*DEPLOY.glob("*.sh"), *DEPLOY.glob("docker-compose*.yml")]:
            shutil.copy(source, self.deploy / source.name)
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
        self.write_env()

    def write_env(self, extra: str = "") -> None:
        base = f"SERVICE_ROLE_KEY={SERVICE_KEY}\nPOSTGRES_PASSWORD={DB_PASSWORD}\nJWT_SECRET=jwt\n"
        (self.deploy / ".env").write_text(base + extra, encoding="utf-8")

    def run(self, script: str, *args: str, replies: dict | None = None, **env: str):
        self.replies.write_text(json.dumps(replies or {}), encoding="utf-8")
        return subprocess.run(
            ["bash", str(self.deploy / script), *args],
            env={**self.env, **env},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def calls(self, tool: str) -> list[dict]:
        if not self.log.exists():
            return []
        lines = self.log.read_text(encoding="utf-8").splitlines()
        return [call for call in map(json.loads, lines) if call["tool"] == tool]


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


@pytest.mark.parametrize(
    ("name", "variable", "count"),
    [
        ("docker-compose.supabase.yml", "SUPABASE_BIND_ADDR", 4),
        ("docker-compose.monitoring.yml", "MONITORING_BIND_ADDR", 3),
    ],
)
def test_every_published_port_defaults_to_loopback(name: str, variable: str, count: int) -> None:
    services = yaml.safe_load((DEPLOY / name).read_text(encoding="utf-8"))["services"]
    ports = [port for service in services.values() for port in service.get("ports", [])]
    assert len(ports) == count
    for port in ports:
        assert port.startswith(f"${{{variable}:-127.0.0.1}}:"), port


def test_grafana_password_is_required() -> None:
    compose = yaml.safe_load((DEPLOY / "docker-compose.monitoring.yml").read_text(encoding="utf-8"))
    environment = compose["services"]["grafana"]["environment"]
    assert any(e.startswith("GF_SECURITY_ADMIN_PASSWORD=${GF_ADMIN_PASSWORD:?") for e in environment)


def test_admin_needs_a_password_when_there_is_no_terminal(sandbox: Sandbox) -> None:
    result = sandbox.run("create-admin.sh", "a@example.com")
    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert not sandbox.calls("curl") and not sandbox.calls("docker")


def test_typed_password_keeps_its_spaces(sandbox: Sandbox) -> None:
    sandbox.replies.write_text(json.dumps({"POST admin/users": {"id": "u1"}}), encoding="utf-8")
    keyboard, terminal = os.openpty()
    try:
        os.write(keyboard, b"  pw with space  \n" * 2)
        result = subprocess.run(
            ["bash", str(sandbox.deploy / "create-admin.sh"), "a@example.com"],
            env=sandbox.env,
            stdin=terminal,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        os.close(keyboard)
        os.close(terminal)
    assert result.returncode == 0, result.stderr
    assert json.loads(sandbox.calls("curl")[0]["body"])["password"] == "  pw with space  "


def test_new_admin_keeps_secrets_out_of_arguments_and_output(sandbox: Sandbox) -> None:
    email, password = """o'brien"\\$@example.com""", """  p'a"s\\s $word  """
    result = sandbox.run("create-admin.sh", email, password, replies={"POST admin/users": {"id": "u1"}})
    assert result.returncode == 0, result.stderr
    assert "Admin user ready" in result.stdout
    assert password not in result.stdout + result.stderr
    (call,) = sandbox.calls("curl")
    assert json.loads(call["body"])["email"] == email
    assert json.loads(call["body"])["password"] == password
    assert call["headers"] == [f"Authorization: Bearer {SERVICE_KEY}"]
    assert SERVICE_KEY not in " ".join(call["args"])
    assert password not in " ".join(call["args"])


def test_short_password_is_refused_before_anything_is_sent(sandbox: Sandbox) -> None:
    password = "x" * (MIN_PASSWORD_LENGTH - 1)
    result = sandbox.run("create-admin.sh", "a@example.com", password, replies={"POST admin/users": {"id": "u1"}})
    assert result.returncode == 2
    assert f"at least {MIN_PASSWORD_LENGTH} characters" in result.stderr
    assert not sandbox.calls("curl") and not sandbox.calls("docker")
    result = sandbox.run("create-admin.sh", "a@example.com", password + "x", replies={"POST admin/users": {"id": "u1"}})
    assert result.returncode == 0, result.stderr


def test_refused_password_says_why_and_fails(sandbox: Sandbox) -> None:
    refusal = {"error_code": "weak_password", "msg": "Password is known to be weak."}
    result = sandbox.run(
        "create-admin.sh",
        "new@example.com",
        "password1",
        replies={"POST admin/users": refusal, "POST signup": {"error_code": "signup_disabled"}},
        STUB_SQL="UPDATE 0",
    )
    assert result.returncode == 1
    assert "weak_password: Password is known to be weak." in result.stderr
    assert "Admin user ready" not in result.stdout
    assert "password1" not in result.stdout + result.stderr


def test_existing_account_with_a_quote_in_the_email_is_promoted(sandbox: Sandbox) -> None:
    result = sandbox.run(
        "create-admin.sh",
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
    assert SERVICE_KEY not in " ".join(a for call in sandbox.calls("curl") for a in call["args"])


def test_sql_fallback_passes_the_email_and_database_password_safely(sandbox: Sandbox) -> None:
    email = "o'brien@example.com"
    result = sandbox.run(
        "create-admin.sh",
        email,
        "pw12345678",
        replies={
            "POST admin/users": {"error_code": "email_exists"},
            "GET admin/users": {"users": []},
            "POST signup": {"error_code": "signup_disabled"},
        },
    )
    assert result.returncode == 0, result.stderr
    (call,) = sandbox.calls("docker")
    assert f"email={email}" in call["args"]
    assert ":'email'" in call["stdin"] and email not in call["stdin"]
    assert call["pgpassword"] == DB_PASSWORD
    assert DB_PASSWORD not in " ".join(call["args"])


@pytest.mark.parametrize(
    ("bind", "host"),
    [("", "127.0.0.1"), ("0.0.0.0", "127.0.0.1"), ("192.168.1.10", "192.168.1.10"), ("fd00::5", "[fd00::5]")],
)
def test_admin_script_calls_the_bound_address(sandbox: Sandbox, bind: str, host: str) -> None:
    sandbox.write_env(f"SUPABASE_BIND_ADDR={bind}\n")
    result = sandbox.run("create-admin.sh", "a@example.com", "pw12345678", replies={"POST admin/users": {"id": "u"}})
    assert result.returncode == 0, result.stderr
    assert sandbox.calls("curl")[0]["url"] == f"http://{host}:54324/admin/users"


def test_connection_errors_are_shown(sandbox: Sandbox) -> None:
    result = sandbox.run("create-admin.sh", "a@example.com", "pw12345678")
    assert result.returncode != 0
    assert "Failed to connect" in result.stderr


@pytest.mark.parametrize("extra", ["", "CK_DOMAIN=keying.example.com\nGF_ADMIN_PASSWORD=grafana\n"])
def test_prod_down_works_with_and_without_tls_and_monitoring(sandbox: Sandbox, extra: str) -> None:
    sandbox.write_env(extra)
    result = sandbox.run("prod-down.sh")
    assert result.returncode == 0, result.stderr
    (call,) = sandbox.calls("docker")
    assert call["args"][-2:] == ["down", "--remove-orphans"]
    assert "docker-compose.monitoring.yml" in call["args"]
    assert "docker-compose.caddy.yml" in call["args"]
