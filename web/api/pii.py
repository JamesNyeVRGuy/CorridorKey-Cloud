"""Small helpers for keeping personal data out of logs."""


def mask_email(email: str) -> str:
    """Return a low-detail email representation suitable for operational logs."""
    local, sep, domain = (email or "").partition("@")
    if not sep:
        return "<invalid-email>"
    return f"{local[:1]}***@{domain}"
