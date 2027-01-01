"""Email sending for CorridorKey notifications.

Uses SMTP directly. GoTrue sends no mail: the API asks GoTrue for action
links (``/admin/generate_link``) and mails them itself. Reads config from
environment:
    CK_SMTP_HOST, CK_SMTP_PORT, CK_SMTP_USER, CK_SMTP_PASS,
    CK_SMTP_FROM_EMAIL, CK_SMTP_FROM_NAME

No-op if SMTP is not configured.
"""

from __future__ import annotations

import logging
import os
import smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from .pii import mask_email

logger = logging.getLogger(__name__)

_SMTP_HOST = os.environ.get("CK_SMTP_HOST", "").strip()
_SMTP_PORT = int(os.environ.get("CK_SMTP_PORT", "587").strip())
_SMTP_USER = os.environ.get("CK_SMTP_USER", "").strip()
_SMTP_PASS = os.environ.get("CK_SMTP_PASS", "").strip()
_FROM_EMAIL = os.environ.get("CK_SMTP_FROM_EMAIL", "").strip()
_FROM_NAME = os.environ.get("CK_SMTP_FROM_NAME", "CorridorKey").strip()


def site_url() -> str:
    """Public site URL (no trailing slash), read at call time."""
    return (
        (os.environ.get("CK_SITE_URL") or os.environ.get("SITE_URL") or "https://corridorkey.cloud").strip().rstrip("/")
    )


def email_confirmation_required() -> bool:
    """CK_REQUIRE_EMAIL_CONFIRMATION (default false), read at call time."""
    return os.environ.get("CK_REQUIRE_EMAIL_CONFIRMATION", "false").strip().lower() in ("true", "1", "yes")


def validate_startup_config() -> None:
    """Refuse to start when confirmation is required but SMTP is not set up."""
    if email_confirmation_required() and not is_smtp_configured():
        raise RuntimeError(
            "CK_REQUIRE_EMAIL_CONFIRMATION=true needs SMTP_HOST and SMTP_ADMIN_EMAIL "
            "(CK_SMTP_HOST and CK_SMTP_FROM_EMAIL) to send confirmation mail. Configure both, or set "
            "CK_REQUIRE_EMAIL_CONFIRMATION=false."
        )


logger.info(f"SMTP Config: host={_SMTP_HOST}, port={_SMTP_PORT}, user={_SMTP_USER}, has_pass={bool(_SMTP_PASS)}")


def is_smtp_configured() -> bool:
    return bool(_SMTP_HOST and _FROM_EMAIL)


def smtp_host_configured() -> bool:
    """True if an SMTP host is set."""
    return bool(_SMTP_HOST)


def send_email(to: str, subject: str, html_body: str, text_body: str | None = None) -> bool:
    """Send an email. Returns True on success, False on failure. Never raises."""
    if not is_smtp_configured():
        logger.warning("SMTP not configured — skipping email (set CK_SMTP_HOST and CK_SMTP_FROM_EMAIL)")
        return False

    try:
        msg = MIMEMultipart("alternative")
        msg["From"] = f"{_FROM_NAME} <{_FROM_EMAIL}>"
        msg["To"] = to
        msg["Subject"] = subject

        if text_body:
            msg.attach(MIMEText(text_body, "plain"))
        msg.attach(MIMEText(html_body, "html"))

        if _SMTP_PORT == 465:
            server_cm = smtplib.SMTP_SSL(_SMTP_HOST, _SMTP_PORT, timeout=20)
        else:
            server_cm = smtplib.SMTP(_SMTP_HOST, _SMTP_PORT, timeout=20)
        has_credentials = bool(_SMTP_USER and _SMTP_PASS)
        with server_cm as server:
            server.ehlo()
            tls_active = _SMTP_PORT == 465
            if not tls_active and (server.has_extn("starttls") or has_credentials):
                # Upgrade whenever the server offers it, and always try when we
                # have credentials.
                try:
                    server.starttls()
                    server.ehlo()
                    tls_active = True
                except smtplib.SMTPNotSupportedError:
                    tls_active = False
            if has_credentials:
                if not tls_active:
                    # Never send credentials in plaintext.
                    logger.error(f"MAIL:Refusing to send credentials to {_SMTP_HOST}:{_SMTP_PORT} without TLS")
                    return False
                server.login(_SMTP_USER, _SMTP_PASS)
            # Without credentials a plain connection is allowed (local dev relays
            # such as Mailpit/MailHog).
            server.sendmail(_FROM_EMAIL, to, msg.as_string())

        logger.info("MAIL:Email sent to %s: %s", mask_email(to), subject)
        return True
    except Exception:
        logger.warning("MAIL:Failed to send email to %s", mask_email(to), exc_info=True)
        return False


def send_approval_email(to: str, name: str) -> bool:
    """Send account approval notification."""
    import html as _html

    safe_name = _html.escape(name) if name else ""
    subject = "Your CorridorKey account has been approved"
    html = f"""
    <div style="font-family: -apple-system, sans-serif; max-width: 480px; margin: 0 auto; padding: 32px;">
        <h2 style="color: #f0efe8; margin-bottom: 16px;">Account Approved</h2>
        <p style="color: #9d9c93; line-height: 1.6;">
            Hi{(" " + safe_name) if safe_name else ""},
        </p>
        <p style="color: #9d9c93; line-height: 1.6;">
            Your CorridorKey account has been approved. You can now sign in and start processing your footage.
        </p>
        <a href="{site_url()}/login"
           style="display: inline-block; margin-top: 16px; padding: 12px 24px;
                  background: #fff203; color: #000; text-decoration: none;
                  border-radius: 6px; font-weight: 600; font-size: 14px;">
            Sign In
        </a>
        <p style="color: #605f56; font-size: 12px; margin-top: 24px;">
            — The CorridorKey Team
        </p>
    </div>
    """
    text = (
        f"Hi{(' ' + name) if name else ''}, your CorridorKey account has been approved. Sign in at {site_url()}/login"
    )
    return send_email(to, subject, html, text)


def _button_mail(title: str, intro: str, button: str, link: str, outro: str) -> tuple[str, str]:
    import html as _html

    safe_link = _html.escape(link, quote=True)
    body = f"""
    <div style="font-family: -apple-system, sans-serif; max-width: 480px; margin: 0 auto; padding: 32px;">
        <h2 style="color: #f0efe8; margin-bottom: 16px;">{_html.escape(title)}</h2>
        <p style="color: #9d9c93; line-height: 1.6;">{_html.escape(intro)}</p>
        <a href="{safe_link}"
           style="display: inline-block; margin-top: 16px; padding: 12px 24px;
                  background: #fff203; color: #000; text-decoration: none;
                  border-radius: 6px; font-weight: 600; font-size: 14px;">
            {_html.escape(button)}
        </a>
        <p style="color: #605f56; font-size: 12px; margin-top: 24px;">{_html.escape(outro)}</p>
    </div>
    """
    return body, f"{intro}\n\n{link}\n\n{outro}"


def send_confirmation_email(to: str, link: str) -> bool:
    """Send the email-confirmation link (a GoTrue action link)."""
    html, text = _button_mail(
        "Confirm your email",
        "Welcome to CorridorKey. Confirm your email address to activate your account.",
        "Confirm email",
        link,
        "If you did not sign up, you can ignore this message.",
    )
    return send_email(to, "Confirm your CorridorKey email address", html, text)


def send_password_reset_email(to: str, link: str) -> bool:
    """Send the password-reset link (a GoTrue action link)."""
    html, text = _button_mail(
        "Reset your password",
        "We received a request to reset your CorridorKey password.",
        "Reset password",
        link,
        "If you did not request this, you can ignore this message.",
    )
    return send_email(to, "Reset your CorridorKey password", html, text)


def send_node_address_email(
    to: str,
    *,
    label: str,
    token_preview: str,
    addresses: list[str],
    more: int,
    previous_ip: str,
    at: datetime,
    is_creator: bool,
) -> bool:
    """Tell people that a node token was used from a new address. *at* is in UTC.

    Text chosen by someone else stays out: the node's name, set by whoever holds
    the token, and for other recipients than the creator also the label.
    """
    label = " ".join(label.split())[:80]
    if is_creator:
        token = f'Your node token "{label}"' if label else "One of your node tokens"
        action, button, path = "re-roll or revoke the token", "Open my nodes", "/nodes#my-nodes"
        outro = "The token keeps working until you re-roll or revoke it."
    else:
        token = f"The node token {token_preview} of your organization"
        action, button, path = "revoke the token under Nodes, Add node", "Open node tokens", "/nodes/setup"
        outro = "You get this because the person who created the token has left. It keeps working until you revoke it."
    new = f"New address: {addresses[0]}." if len(addresses) == 1 else f"New addresses: {', '.join(addresses)}"
    if len(addresses) > 1:
        new += f" and {more} more." if more else "."
    html, text = _button_mail(
        "Node used from a new address",
        f"{token} was used from a new address on {at:%Y-%m-%d} at {at:%H:%M} UTC. {new} "
        f"Previous address: {previous_ip}. "
        "If you moved this node or your internet address changed, you can ignore this. "
        f"If not, {action}.",
        button,
        f"{site_url()}{path}",
        outro,
    )
    return send_email(to, "A CorridorKey node was used from a new address", html, text)


def send_password_changed_email(to: str, *, sessions_revoked: bool = True) -> bool:
    """Notify the account owner that their password was changed.

    Intentionally includes no reset or action links.
    """
    sessions = (
        "and your other active sessions were signed out."
        if sessions_revoked
        else "but your other active sessions could not be signed out automatically. Sign out on your other devices."
    )
    subject = "Your CorridorKey password was changed"
    html = f"""
    <div style="font-family: -apple-system, sans-serif; max-width: 480px; margin: 0 auto; padding: 32px;">
        <h2 style="color: #f0efe8; margin-bottom: 16px;">Password changed</h2>
        <p style="color: #9d9c93; line-height: 1.6;">
            The password for your CorridorKey account was just changed, {sessions}
        </p>
        <p style="color: #9d9c93; line-height: 1.6;">
            If you did not make this change, use the Forgot Password option on the login page to regain access
            and contact your administrator.
        </p>
        <p style="color: #605f56; font-size: 12px; margin-top: 24px;">
            — The CorridorKey Team
        </p>
    </div>
    """
    text = (
        f"The password for your CorridorKey account was just changed, {sessions} "
        "If you did not make this change, use the Forgot Password option on the "
        "login page to regain access and contact your administrator."
    )
    return send_email(to, subject, html, text)
