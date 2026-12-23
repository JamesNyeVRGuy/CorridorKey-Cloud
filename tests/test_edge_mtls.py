"""Tests for edge-to-API mTLS, certificate generation, dual launcher, and header middleware."""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from web.api.proxy_headers import TrustedEdgeHeadersMiddleware, is_mtls_enabled
from web.api.rate_limit import RateLimitMiddleware, _auth_counter, _request_counter
from web.api.serve import ServerSettings, build_ssl_context, run_dual_servers
from web.api.serve import main as serve_main

REPO_ROOT = Path(__file__).resolve().parent.parent
GEN_CERTS_SCRIPT = REPO_ROOT / "scripts" / "gen-edge-certs.sh"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_gen_certs(target_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(GEN_CERTS_SCRIPT), "--dir", str(target_dir), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _issue_custom_client_cert(ca_cert: Path, ca_key: Path, out_dir: Path, cn: str) -> tuple[Path, Path]:
    key = out_dir / f"{cn}.key"
    csr = out_dir / f"{cn}.csr"
    crt = out_dir / f"{cn}.crt"
    ext = out_dir / f"{cn}.ext"
    ext.write_text(
        "basicConstraints = CA:FALSE\nkeyUsage = critical,digitalSignature\nextendedKeyUsage = clientAuth\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-out", str(key)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "req", "-new", "-sha256", "-key", str(key), "-subj", f"/CN={cn}", "-out", str(csr)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-sha256",
            "-days",
            "7",
            "-in",
            str(csr),
            "-CA",
            str(ca_cert),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-CAserial",
            str(out_dir / f"{cn}.srl"),
            "-extfile",
            str(ext),
            "-out",
            str(crt),
        ],
        check=True,
        capture_output=True,
    )
    return crt, key


def _make_echo_app(*, mtls_enabled: bool = True, tls_port: int = 3443) -> FastAPI:
    app = FastAPI()

    @app.get("/echo")
    def echo(request: Request):
        return {
            "client": request.client.host if request.client else None,
            "scheme": request.url.scheme,
            "host": request.url.netloc,
            "xff": request.headers.get("x-forwarded-for"),
            "xfp": request.headers.get("x-forwarded-proto"),
            "xfh": request.headers.get("x-forwarded-host"),
            "xf_prefix": request.headers.get("x-forwarded-prefix"),
        }

    app.add_middleware(TrustedEdgeHeadersMiddleware, mtls_enabled=mtls_enabled, tls_port=tls_port)
    return app


def _call_asgi(
    app,
    scope: dict,
) -> dict:
    captured: dict = {}

    async def inner(s, receive, send):
        captured["scope"] = s

    mw = app(inner)

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(_msg):
        return

    asyncio.run(mw(scope, _receive, _send))
    return captured["scope"]


class TestTrustedEdgeHeadersMiddleware:
    def test_edge_listener_applies_and_strips_forwarded_headers(self):
        scope = _call_asgi(
            lambda app: TrustedEdgeHeadersMiddleware(app, mtls_enabled=True, tls_port=3443),
            {
                "type": "http",
                "scheme": "https",
                "server": ("0.0.0.0", 3443),
                "client": ("172.18.0.5", 45678),
                "headers": [
                    (b"host", b"corridorkey-api:3443"),
                    (b"x-forwarded-for", b"1.2.3.4, 203.0.113.9"),
                    (b"x-forwarded-proto", b"https"),
                    (b"x-forwarded-host", b"app.example.com"),
                    (b"x-forwarded-prefix", b"/sub"),
                ],
            },
        )
        assert scope["client"] == ("203.0.113.9", 45678)
        assert scope["scheme"] == "https"
        header_map = {k.lower(): v for k, v in scope["headers"]}
        assert header_map[b"host"] == b"app.example.com"
        assert not any(k.lower().startswith(b"x-forwarded-") for k, _ in scope["headers"])

    def test_edge_listener_multiple_xff_headers_uses_rightmost(self):
        scope = _call_asgi(
            lambda app: TrustedEdgeHeadersMiddleware(app, mtls_enabled=True, tls_port=3443),
            {
                "type": "http",
                "scheme": "https",
                "server": ("0.0.0.0", 3443),
                "client": ("172.18.0.5", 1234),
                "headers": [
                    (b"x-forwarded-for", b"198.51.100.1"),
                    (b"x-forwarded-for", b"198.51.100.2, 198.51.100.77"),
                ],
            },
        )
        assert scope["client"] == ("198.51.100.77", 1234)
        assert not any(k.lower().startswith(b"x-forwarded-") for k, _ in scope["headers"])

    def test_internal_listener_ignores_and_strips_forwarded_headers(self):
        scope = _call_asgi(
            lambda app: TrustedEdgeHeadersMiddleware(app, mtls_enabled=True, tls_port=3443),
            {
                "type": "http",
                "scheme": "http",
                "server": ("127.0.0.1", 3001),
                "client": ("10.0.0.9", 5555),
                "headers": [
                    (b"host", b"corridorkey-api:3001"),
                    (b"x-forwarded-for", b"1.2.3.4"),
                    (b"x-forwarded-proto", b"https"),
                    (b"x-forwarded-host", b"evil.example.com"),
                ],
            },
        )
        assert scope["client"] == ("10.0.0.9", 5555)
        assert scope["scheme"] == "http"
        header_map = {k.lower(): v for k, v in scope["headers"]}
        assert header_map[b"host"] == b"corridorkey-api:3001"
        assert not any(k.lower().startswith(b"x-forwarded-") for k, _ in scope["headers"])

    def test_mtls_off_ignores_and_strips_even_on_tls_port(self):
        scope = _call_asgi(
            lambda app: TrustedEdgeHeadersMiddleware(app, mtls_enabled=False, tls_port=3443),
            {
                "type": "http",
                "scheme": "https",
                "server": ("0.0.0.0", 3443),
                "client": ("172.18.0.5", 4444),
                "headers": [
                    (b"host", b"internal:3443"),
                    (b"x-forwarded-for", b"1.2.3.4"),
                    (b"x-forwarded-proto", b"https"),
                    (b"x-forwarded-host", b"spoof.example.com"),
                ],
            },
        )
        assert scope["client"] == ("172.18.0.5", 4444)
        header_map = {k.lower(): v for k, v in scope["headers"]}
        assert header_map[b"host"] == b"internal:3443"
        assert not any(k.lower().startswith(b"x-forwarded-") for k, _ in scope["headers"])

    def test_https_on_wrong_port_is_untrusted(self):
        scope = _call_asgi(
            lambda app: TrustedEdgeHeadersMiddleware(app, mtls_enabled=True, tls_port=3443),
            {
                "type": "http",
                "scheme": "https",
                "server": ("0.0.0.0", 9999),
                "client": ("172.18.0.8", 4444),
                "headers": [(b"x-forwarded-for", b"1.2.3.4")],
            },
        )
        assert scope["client"] == ("172.18.0.8", 4444)
        assert not any(k.lower().startswith(b"x-forwarded-") for k, _ in scope["headers"])

    def test_websocket_on_edge_listener_rewrites_client_and_scheme(self):
        scope = _call_asgi(
            lambda app: TrustedEdgeHeadersMiddleware(app, mtls_enabled=True, tls_port=3443),
            {
                "type": "websocket",
                "scheme": "wss",
                "server": ("0.0.0.0", 3443),
                "client": ("172.18.0.5", 4444),
                "headers": [
                    (b"host", b"corridorkey-api:3443"),
                    (b"x-forwarded-for", b"203.0.113.55"),
                    (b"x-forwarded-proto", b"http"),
                    (b"x-forwarded-host", b"ws.example.com"),
                ],
            },
        )
        assert scope["client"] == ("203.0.113.55", 4444)
        assert scope["scheme"] == "ws"
        header_map = {k.lower(): v for k, v in scope["headers"]}
        assert header_map[b"host"] == b"ws.example.com"
        assert not any(k.lower().startswith(b"x-forwarded-") for k, _ in scope["headers"])

    def test_invalid_forwarded_values_are_ignored(self):
        scope = _call_asgi(
            lambda app: TrustedEdgeHeadersMiddleware(app, mtls_enabled=True, tls_port=3443),
            {
                "type": "http",
                "scheme": "https",
                "server": ("0.0.0.0", 3443),
                "client": ("172.18.0.5", 4444),
                "headers": [
                    (b"host", b"corridorkey-api:3443"),
                    (b"x-forwarded-for", b"not-an-ip"),
                    (b"x-forwarded-proto", b"ftp"),
                    (b"x-forwarded-host", b"bad/host\r\nInjected: 1"),
                ],
            },
        )
        assert scope["client"] == ("172.18.0.5", 4444)
        assert scope["scheme"] == "https"
        header_map = {k.lower(): v for k, v in scope["headers"]}
        assert header_map[b"host"] == b"corridorkey-api:3443"

    def test_rate_limiter_uses_rewritten_client_ip_not_raw_xff(self):
        _request_counter._windows.clear()
        _auth_counter._windows.clear()

        app = FastAPI()

        @app.post("/api/auth/login")
        def login(request: Request):
            return {"ip": request.client.host if request.client else None}

        app.add_middleware(RateLimitMiddleware)
        app.add_middleware(TrustedEdgeHeadersMiddleware, mtls_enabled=True, tls_port=3443)

        # Untrusted listener: rotating X-Forwarded-For must NOT bypass auth rate limit.
        client = TestClient(app, base_url="http://testserver:3001")
        statuses = [
            client.post("/api/auth/login", headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code
            for i in range(12)
        ]
        assert statuses[:10] == [200] * 10
        assert statuses[10:] == [429, 429]

        _request_counter._windows.clear()
        _auth_counter._windows.clear()

    def test_is_mtls_enabled_parsing(self):
        assert is_mtls_enabled("on") is True
        assert is_mtls_enabled("true") is True
        assert is_mtls_enabled("1") is True
        assert is_mtls_enabled("off") is False
        assert is_mtls_enabled("false") is False
        assert is_mtls_enabled("0") is False
        with pytest.raises(ValueError, match="CK_API_MTLS"):
            is_mtls_enabled("maybe")


class TestServeLauncher:
    def test_missing_certs_exit_nonzero(self, monkeypatch, caplog, tmp_path):
        monkeypatch.setenv("CK_API_MTLS", "on")
        monkeypatch.setenv("CK_API_TLS_CERT", str(tmp_path / "missing.crt"))
        monkeypatch.setenv("CK_API_TLS_KEY", str(tmp_path / "missing.key"))
        monkeypatch.setenv("CK_API_TLS_CA", str(tmp_path / "missing.ca"))

        with caplog.at_level("ERROR"):
            rc = serve_main([])
        assert rc != 0
        assert "missing.crt" in caplog.text

    def test_invalid_cert_file_exits_nonzero(self, monkeypatch, caplog, tmp_path):
        cert = tmp_path / "api-server.crt"
        key = tmp_path / "api-server.key"
        ca = tmp_path / "ca.crt"
        for f in (cert, key, ca):
            f.write_text("not a pem certificate\n", encoding="utf-8")

        monkeypatch.setenv("CK_API_MTLS", "on")
        monkeypatch.setenv("CK_API_TLS_CERT", str(cert))
        monkeypatch.setenv("CK_API_TLS_KEY", str(key))
        monkeypatch.setenv("CK_API_TLS_CA", str(ca))

        with caplog.at_level("ERROR"):
            rc = serve_main([])
        assert rc != 0
        assert "Invalid mTLS" in caplog.text

    def test_invalid_mtls_env_exits_nonzero(self, monkeypatch, caplog):
        monkeypatch.setenv("CK_API_MTLS", "bogus")
        with caplog.at_level("ERROR"):
            rc = serve_main([])
        assert rc != 0
        assert "CK_API_MTLS" in caplog.text

    def test_same_tls_and_internal_port_exits_nonzero(self, monkeypatch, caplog):
        monkeypatch.setenv("CK_API_MTLS", "off")
        monkeypatch.setenv("CK_API_TLS_PORT", "3443")
        monkeypatch.setenv("CK_API_INTERNAL_PORT", "3443")
        with caplog.at_level("ERROR"):
            rc = serve_main([])
        assert rc != 0
        assert "must differ" in caplog.text


class TestGenEdgeCertsScript:
    def test_generates_expected_ekus_sans_and_permissions(self, tmp_path):
        res = _run_gen_certs(tmp_path)
        assert res.returncode == 0, res.stderr

        for name in ("ca.key", "ca.crt", "edge-client.key", "edge-client.crt", "api-server.key", "api-server.crt"):
            assert (tmp_path / name).is_file()

        for key_name in ("ca.key", "edge-client.key", "api-server.key"):
            mode = (tmp_path / key_name).stat().st_mode & 0o777
            assert mode == 0o600, f"{key_name} mode was {oct(mode)}"

        edge_eku = subprocess.check_output(
            ["openssl", "x509", "-in", str(tmp_path / "edge-client.crt"), "-noout", "-ext", "extendedKeyUsage"],
            text=True,
        )
        assert "TLS Web Client Authentication" in edge_eku
        assert "TLS Web Server Authentication" not in edge_eku

        api_ext = subprocess.check_output(
            [
                "openssl",
                "x509",
                "-in",
                str(tmp_path / "api-server.crt"),
                "-noout",
                "-ext",
                "extendedKeyUsage,subjectAltName",
            ],
            text=True,
        )
        assert "TLS Web Server Authentication" in api_ext
        assert "TLS Web Client Authentication" not in api_ext
        assert "DNS:corridorkey-api" in api_ext

        edge_subj = subprocess.check_output(
            ["openssl", "x509", "-in", str(tmp_path / "edge-client.crt"), "-noout", "-subject"],
            text=True,
        )
        assert "CN=caddy-edge" in edge_subj.replace(" ", "")

    def test_idempotent_without_force_and_refuses_partial_overwrite(self, tmp_path):
        assert _run_gen_certs(tmp_path).returncode == 0
        before_edge = (tmp_path / "edge-client.crt").read_bytes()
        before_ca = (tmp_path / "ca.crt").read_bytes()

        # Re-run without --force leaves existing files intact.
        res = _run_gen_certs(tmp_path)
        assert res.returncode == 0
        assert (tmp_path / "edge-client.crt").read_bytes() == before_edge
        assert (tmp_path / "ca.crt").read_bytes() == before_ca

        # --force rotates leaf certs while preserving the CA.
        res_force = _run_gen_certs(tmp_path, "--force")
        assert res_force.returncode == 0, res_force.stderr
        assert (tmp_path / "ca.crt").read_bytes() == before_ca
        assert (tmp_path / "edge-client.crt").read_bytes() != before_edge

        # Partial cert set without --force must fail rather than overwrite.
        (tmp_path / "api-server.crt").unlink()
        res_partial = _run_gen_certs(tmp_path)
        assert res_partial.returncode != 0
        assert "refusing to overwrite" in res_partial.stderr


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl required")
class TestMTLSLiveHandshake:
    def test_mtls_enforcement_and_internal_listener(self):
        with tempfile.TemporaryDirectory() as td:
            cert_dir = Path(td) / "main"
            other_dir = Path(td) / "other"
            assert _run_gen_certs(cert_dir).returncode == 0
            assert _run_gen_certs(other_dir).returncode == 0

            wrong_cn_crt, wrong_cn_key = _issue_custom_client_cert(
                cert_dir / "ca.crt",
                cert_dir / "ca.key",
                Path(td),
                "not-caddy-edge",
            )

            tls_port = _free_port()
            internal_port = _free_port()
            settings = ServerSettings(
                mtls_enabled=True,
                tls_bind="127.0.0.1",
                tls_port=tls_port,
                internal_bind="127.0.0.1",
                internal_port=internal_port,
                cert_file=str(cert_dir / "api-server.crt"),
                key_file=str(cert_dir / "api-server.key"),
                ca_file=str(cert_dir / "ca.crt"),
                allowed_client_cns=frozenset({"caddy-edge"}),
                timeout_keep_alive=5,
            )
            ssl_ctx = build_ssl_context(settings.cert_file, settings.key_file, settings.ca_file)
            app = _make_echo_app(mtls_enabled=True, tls_port=tls_port)

            loop_ready = threading.Event()
            stop_holder: list[tuple[asyncio.AbstractEventLoop, asyncio.Task]] = []

            def _runner():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                task = loop.create_task(run_dual_servers(app, settings, ssl_ctx))
                stop_holder.append((loop, task))
                loop_ready.set()
                try:
                    loop.run_until_complete(task)
                except asyncio.CancelledError:
                    pass
                finally:
                    loop.close()

            thread = threading.Thread(target=_runner, daemon=True)
            thread.start()
            assert loop_ready.wait(timeout=5)

            # Wait for internal listener to accept connections.
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{internal_port}/echo", timeout=1):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                pytest.fail("Dual-listener API server did not start in time")

            try:
                # 1. Valid edge-client cert succeeds and applies/strips forwarded headers.
                valid_ctx = ssl.create_default_context(cafile=str(cert_dir / "ca.crt"))
                valid_ctx.check_hostname = False
                valid_ctx.load_cert_chain(
                    certfile=str(cert_dir / "edge-client.crt"),
                    keyfile=str(cert_dir / "edge-client.key"),
                )
                req = urllib.request.Request(
                    f"https://127.0.0.1:{tls_port}/echo",
                    headers={
                        "X-Forwarded-For": "203.0.113.42",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Host": "studio.example.com",
                    },
                )
                with urllib.request.urlopen(req, context=valid_ctx, timeout=5) as resp:
                    import json

                    data = json.loads(resp.read().decode())
                assert data["client"] == "203.0.113.42"
                assert data["scheme"] == "https"
                assert data["host"] == "studio.example.com"
                assert data["xff"] is None
                assert data["xfp"] is None
                assert data["xfh"] is None

                # 2. Internal listener ignores and strips spoofed forwarded headers.
                int_req = urllib.request.Request(
                    f"http://127.0.0.1:{internal_port}/echo",
                    headers={
                        "X-Forwarded-For": "1.2.3.4",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Host": "spoof.example.com",
                    },
                )
                with urllib.request.urlopen(int_req, timeout=5) as resp:
                    import json

                    int_data = json.loads(resp.read().decode())
                assert int_data["client"] == "127.0.0.1"
                assert int_data["scheme"] == "http"
                assert int_data["xff"] is None
                assert int_data["xfp"] is None
                assert int_data["xfh"] is None

                # 3. No client cert -> handshake fails.
                no_cert_ctx = ssl.create_default_context(cafile=str(cert_dir / "ca.crt"))
                no_cert_ctx.check_hostname = False
                with pytest.raises((ssl.SSLError, urllib.error.URLError, ConnectionError)):
                    urllib.request.urlopen(f"https://127.0.0.1:{tls_port}/echo", context=no_cert_ctx, timeout=5)

                # 4. Client cert from a different CA -> handshake fails.
                other_ca_ctx = ssl.create_default_context(cafile=str(cert_dir / "ca.crt"))
                other_ca_ctx.check_hostname = False
                other_ca_ctx.load_cert_chain(
                    certfile=str(other_dir / "edge-client.crt"),
                    keyfile=str(other_dir / "edge-client.key"),
                )
                with pytest.raises((ssl.SSLError, urllib.error.URLError, ConnectionError)):
                    urllib.request.urlopen(f"https://127.0.0.1:{tls_port}/echo", context=other_ca_ctx, timeout=5)

                # 5. api-server cert used as a client cert (serverAuth EKU only) -> rejected.
                server_as_client_ctx = ssl.create_default_context(cafile=str(cert_dir / "ca.crt"))
                server_as_client_ctx.check_hostname = False
                server_as_client_ctx.load_cert_chain(
                    certfile=str(cert_dir / "api-server.crt"),
                    keyfile=str(cert_dir / "api-server.key"),
                )
                with pytest.raises((ssl.SSLError, urllib.error.URLError, ConnectionError)):
                    urllib.request.urlopen(
                        f"https://127.0.0.1:{tls_port}/echo",
                        context=server_as_client_ctx,
                        timeout=5,
                    )

                # 6. Same-CA clientAuth cert with unexpected CN -> rejected by CN check.
                wrong_cn_ctx = ssl.create_default_context(cafile=str(cert_dir / "ca.crt"))
                wrong_cn_ctx.check_hostname = False
                wrong_cn_ctx.load_cert_chain(certfile=str(wrong_cn_crt), keyfile=str(wrong_cn_key))
                with pytest.raises((ssl.SSLError, urllib.error.URLError, ConnectionError, OSError)):
                    urllib.request.urlopen(f"https://127.0.0.1:{tls_port}/echo", context=wrong_cn_ctx, timeout=5)
            finally:
                if stop_holder:
                    loop, task = stop_holder[0]
                    loop.call_soon_threadsafe(task.cancel)
                thread.join(timeout=5)
                # Ensure env isn't dirtied
                assert os.environ.get("CK_API_MTLS") != "bogus"


def test_middleware_trusts_nothing_unless_launcher_enables_it(monkeypatch):
    """An app built without the mTLS launcher must ignore forwarded headers even on the TLS port."""
    import asyncio

    from web.api.proxy_headers import TrustedEdgeHeadersMiddleware

    monkeypatch.setenv("CK_API_MTLS", "on")
    seen = {}

    async def inner(scope, receive, send):
        seen.update(scope)

    mw = TrustedEdgeHeadersMiddleware(inner, tls_port=3443)
    scope = {
        "type": "http",
        "scheme": "https",
        "server": ("127.0.0.1", 3443),
        "client": ("10.0.0.5", 1234),
        "headers": [(b"x-forwarded-for", b"203.0.113.7"), (b"host", b"api")],
    }
    asyncio.run(mw(scope, None, None))
    assert seen["client"] == ("10.0.0.5", 1234)
    assert all(not k.startswith(b"x-forwarded-") for k, _ in seen["headers"])


def test_failed_lifespan_startup_exits_non_zero():
    """uvicorn's serve() returns quietly when startup fails; the launcher must not exit 0."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _failing_lifespan(app):
        raise RuntimeError("CorridorKey needs Postgres: set CK_DATABASE_URL")
        yield

    settings = ServerSettings(
        mtls_enabled=False,
        tls_bind="127.0.0.1",
        tls_port=_free_port(),
        internal_bind="127.0.0.1",
        internal_port=_free_port(),
        cert_file="",
        key_file="",
        ca_file="",
        allowed_client_cns=frozenset(),
        timeout_keep_alive=5,
    )

    async def _run():
        await asyncio.wait_for(run_dual_servers(FastAPI(lifespan=_failing_lifespan), settings, None), timeout=10)

    with pytest.raises(SystemExit) as exc:
        asyncio.run(_run())
    assert exc.value.code == 3
