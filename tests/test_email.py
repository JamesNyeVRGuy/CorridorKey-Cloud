"""Tests for SMTP transport selection in web.api.email.send_email."""

from __future__ import annotations

import smtplib

import pytest

from web.api import email as email_mod


class FakeSMTP:
    """Minimal stand-in for smtplib.SMTP / SMTP_SSL that records calls."""

    instances: list[FakeSMTP] = []
    advertise_starttls = True
    ssl = False

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.calls: list[str] = []
        self.tls = self.ssl
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        self.calls.append("ehlo")

    def has_extn(self, name):
        return name.lower() == "starttls" and self.advertise_starttls and not self.tls

    def starttls(self):
        if not self.advertise_starttls:
            raise smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")
        self.calls.append("starttls")
        self.tls = True

    def login(self, user, password):
        assert self.tls, "credentials sent without TLS"
        self.calls.append("login")

    def sendmail(self, from_addr, to, msg):
        self.calls.append("sendmail")


class FakeSMTPSSL(FakeSMTP):
    ssl = True


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(FakeSMTP, "advertise_starttls", True)
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)
    monkeypatch.setattr(email_mod, "_SMTP_HOST", "smtp.test")
    monkeypatch.setattr(email_mod, "_FROM_EMAIL", "noreply@test")

    def configure(port, creds, advertise=True):
        monkeypatch.setattr(email_mod, "_SMTP_PORT", port)
        monkeypatch.setattr(email_mod, "_SMTP_USER", "user" if creds else "")
        monkeypatch.setattr(email_mod, "_SMTP_PASS", "pass" if creds else "")
        monkeypatch.setattr(FakeSMTP, "advertise_starttls", advertise)

    return configure


def _send():
    return email_mod.send_email("to@test", "subj", "<p>hi</p>", "hi")


@pytest.mark.parametrize("creds", [False, True])
def test_port_465_uses_smtp_ssl(smtp, creds):
    smtp(465, creds)
    assert _send() is True
    (server,) = FakeSMTP.instances
    assert isinstance(server, FakeSMTPSSL)
    assert "starttls" not in server.calls
    assert ("login" in server.calls) is creds
    assert server.calls[-1] == "sendmail"


@pytest.mark.parametrize("port", [25, 587, 1025])
@pytest.mark.parametrize("creds", [False, True])
def test_starttls_when_advertised(smtp, port, creds):
    smtp(port, creds, advertise=True)
    assert _send() is True
    (server,) = FakeSMTP.instances
    assert type(server) is FakeSMTP
    assert "starttls" in server.calls
    if creds:
        assert server.calls.index("starttls") < server.calls.index("login")
    else:
        assert "login" not in server.calls
    assert server.calls[-1] == "sendmail"


@pytest.mark.parametrize("port", [25, 587, 1025, 2525])
def test_plain_relay_without_credentials(smtp, port):
    """Mailpit/MailHog-style relays: no STARTTLS, no auth -> plain send."""
    smtp(port, False, advertise=False)
    assert _send() is True
    (server,) = FakeSMTP.instances
    assert server.calls == ["ehlo", "sendmail"]


@pytest.mark.parametrize("port", [25, 587, 1025])
def test_credentials_never_sent_without_tls(smtp, port):
    smtp(port, True, advertise=False)
    assert _send() is False
    (server,) = FakeSMTP.instances
    assert "login" not in server.calls
    assert "sendmail" not in server.calls


def test_credentials_without_tls_logs_error(smtp, caplog):
    smtp(587, True, advertise=False)
    with caplog.at_level("ERROR", logger="web.api.email"):
        assert _send() is False
    assert any("without TLS" in r.getMessage() for r in caplog.records)
