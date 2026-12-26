"""Webhook URLs must not reach internal services (SSRF)."""

import http.server
import socket
import threading
import urllib.request

import pytest

from web.api import webhooks
from web.api.webhooks import Webhook, _validate_webhook_url


def _resolves_to(monkeypatch, *ips):
    def fake_getaddrinfo(host, port, *a, **k):
        fam = lambda ip: socket.AF_INET6 if ":" in ip else socket.AF_INET  # noqa: E731
        return [(fam(ip), socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    monkeypatch.setattr(webhooks.socket, "getaddrinfo", fake_getaddrinfo)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x",
        "http://127.1.2.3/x",
        "http://10.255.255.1/x",
        "http://172.17.0.1:3001/x",
        "http://192.168.1.10/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/x",
        "http://0.0.0.0/x",
        "http://[::1]/x",
        "http://[::ffff:127.0.0.1]/x",
        "http://[::ffff:10.0.0.1]/x",
        "http://[fd00::1]/x",
        "http://[fe80::1]/x",
        "http://224.0.0.1/x",
        "http://localhost:8000/x",
        "http://redis:6379/",
        "http://corridorkey-api:3000/x",
        "http://supabase-kong:8000/x",
        "http://anything.internal/x",
        "http://user:pw@example.com/x",
        "ftp://example.com/x",
        "file:///etc/passwd",
    ],
)
def test_rejects_internal_targets(url):
    with pytest.raises(ValueError):
        _validate_webhook_url(url)


@pytest.mark.parametrize("ip", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "::1", "::ffff:192.168.0.1"])
def test_rejects_names_resolving_to_private_addresses(monkeypatch, ip):
    _resolves_to(monkeypatch, "93.184.215.14", ip)
    with pytest.raises(ValueError, match="private/reserved"):
        _validate_webhook_url("https://hooks.example.com/x")


def test_accepts_public_hosts(monkeypatch):
    _resolves_to(monkeypatch, "93.184.215.14", "2606:2800:21f:cb07:6820:80da:af6b:8b2c")
    _validate_webhook_url("https://discord.com/api/webhooks/1/abc")
    _validate_webhook_url("http://8.8.8.8/x")


def test_unresolvable_host_rejected(monkeypatch):
    def boom(*a, **k):
        raise socket.gaierror("nope")

    monkeypatch.setattr(webhooks.socket, "getaddrinfo", boom)
    with pytest.raises(ValueError, match="does not resolve"):
        _validate_webhook_url("https://nope.example.com/x")


def test_create_webhook_validates_before_saving(monkeypatch):
    saved = []
    monkeypatch.setattr(webhooks, "_save_webhooks", saved.append)
    with pytest.raises(ValueError):
        webhooks.create_webhook("o1", "http://10.0.0.1/x", ["job_completed"], "json", "u1")
    assert saved == []


@pytest.fixture
def local_server():
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv.server_address[1], hits
    srv.shutdown()


def test_delivery_refuses_loopback_even_if_dns_changes(monkeypatch, local_server):
    """DNS rebinding: validation sees a public IP, the connection lands on loopback."""
    port, hits = local_server
    _resolves_to(monkeypatch, "93.184.215.14")
    real_create = socket.create_connection
    monkeypatch.setattr(
        webhooks.socket, "create_connection", lambda addr, *a, **k: real_create(("127.0.0.1", port), *a, **k)
    )
    hook = Webhook(id="h1", org_id="o1", url=f"http://rebind.example.com:{port}/x", events=["job_completed"])
    assert webhooks._deliver(hook, "job_completed", {"a": 1}, retries=1) is False
    assert hits == []


def test_delivery_skips_stored_private_urls(local_server):
    port, hits = local_server
    hook = Webhook(id="h1", org_id="o1", url=f"http://127.0.0.1:{port}/x", events=["job_completed"])
    assert webhooks._deliver(hook, "job_completed", {"a": 1}, retries=1) is False
    assert hits == []


def test_redirects_are_not_followed():
    req = urllib.request.Request("https://hooks.example.com/x", data=b"{}", method="POST")
    assert webhooks._NoRedirect().redirect_request(req, None, 302, "Found", {}, "http://10.0.0.1/") is None


def test_opener_ignores_env_proxies(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://10.0.0.1:3128")
    captured = {}
    real_add = urllib.request.OpenerDirector.add_handler

    def spy(self, h):
        if isinstance(h, urllib.request.ProxyHandler):
            captured["proxies"] = h.proxies
        return real_add(self, h)

    monkeypatch.setattr(urllib.request.OpenerDirector, "add_handler", spy)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda self, req, timeout=None: None)
    webhooks._open_webhook(urllib.request.Request("http://example.com/"), timeout=1)
    assert captured["proxies"] == {}
