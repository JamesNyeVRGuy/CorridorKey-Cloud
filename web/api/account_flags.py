"""Linear-time deterministic signals for suspicious account signups."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

import disposable_email

__all__ = ["AccountInfo", "Flag", "canonical_email", "flag_accounts"]

_PUBLIC_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "hotmail.co.uk",
        "hotmail.fr",
        "hotmail.de",
        "hotmail.it",
        "hotmail.es",
        "live.com",
        "live.co.uk",
        "msn.com",
        "windowslive.com",
        "yahoo.com",
        "yahoo.co.uk",
        "yahoo.fr",
        "yahoo.de",
        "icloud.com",
        "me.com",
        "mac.com",
        "proton.me",
        "protonmail.com",
        "protonmail.ch",
        "protonmail.fr",
        "aol.com",
        "gmx.com",
        "gmx.net",
        "gmx.de",
        "mail.com",
        "zoho.com",
        "zohomail.com",
        "yandex.com",
        "yandex.ru",
        "mail.ru",
        "fastmail.com",
        "comcast.net",
        "verizon.net",
        "sbcglobal.net",
        "att.net",
        "bellsouth.net",
        "earthlink.net",
        "juno.com",
        "netzero.net",
        "web.de",
        "t-online.de",
        "freenet.de",
        "orange.fr",
        "free.fr",
        "wanadoo.fr",
        "laposte.net",
        "qq.com",
        "163.com",
        "126.com",
        "naver.com",
        "hanmail.net",
        "daum.net",
    }
)
_BURST_WINDOW_SECONDS = 3600.0
_BURST_MIN_ACCOUNTS = 3
_RANDOM_LOCAL_MIN_LEN = 10
_RANDOM_LOCAL_MIN_DIGIT_RATIO = 0.5
# Preserve a commonly used disposable domain missing from the upstream snapshot.
_DISPOSABLE_COMPAT_DOMAINS = frozenset({"tempmail.com"})
_MAX_RELATED_DUPLICATE_IDS = 20


@dataclass(frozen=True)
class AccountInfo:
    user_id: str
    email: str
    name: str
    signed_up_at: float


@dataclass(frozen=True)
class Flag:
    code: str
    detail: str
    related_user_ids: tuple[str, ...] = ()


def _split_email(email: str) -> tuple[str, str]:
    if "@" not in email:
        return email.strip().lower(), ""
    local, _, domain = email.strip().rpartition("@")
    return local.lower(), domain.lower()


def canonical_email(email: str) -> str:
    """Lowercase and normalize Gmail dots and plus tags for duplicate detection."""
    local, domain = _split_email(email)
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        domain = "gmail.com"
        local = local.replace(".", "")
    return f"{local}@{domain}" if domain else local


def flag_accounts(accounts: list[AccountInfo], *, now: float | None = None, with_metadata: bool = False):
    """Return account flags from deterministic signals in O(n log n) time."""
    unique = list({account.user_id: account for account in accounts}.values())
    if now is not None:
        unique = [account for account in unique if account.signed_up_at <= now]

    flags: dict[str, list[Flag]] = defaultdict(list)
    canonical_groups: dict[str, list[AccountInfo]] = defaultdict(list)
    for account in unique:
        canonical = canonical_email(account.email)
        if "@" in canonical:
            canonical_groups[canonical].append(account)
        _, domain = _split_email(account.email)
        if domain and (
            disposable_email.is_disposable(domain)
            or any(domain == known or domain.endswith(f".{known}") for known in _DISPOSABLE_COMPAT_DOMAINS)
        ):
            flags[account.user_id].append(Flag("disposable_domain", f"Disposable email domain: {domain}"))
        _flag_random_local_part(account, flags)

    for canonical, group in canonical_groups.items():
        if len(group) < 2:
            continue
        for index, account in enumerate(group):
            related_indexes = range(max(0, index - _MAX_RELATED_DUPLICATE_IDS), index)
            related = tuple(group[other].user_id for other in related_indexes)
            remaining = _MAX_RELATED_DUPLICATE_IDS - len(related)
            related += tuple(group[other].user_id for other in range(index + 1, min(len(group), index + 1 + remaining)))
            flags[account.user_id].append(Flag("similar_email", f"Same canonical mailbox as {canonical}", related))

    _flag_signup_bursts(unique, flags)
    result = {account.user_id: flags[account.user_id] for account in unique if flags[account.user_id]}
    metadata = {"skipped_rules": [], "truncated_rules": []}
    return (result, metadata) if with_metadata else result


def _flag_random_local_part(account: AccountInfo, flags: dict[str, list[Flag]]) -> None:
    if "@" not in account.email:
        return
    local = _split_email(canonical_email(account.email))[0]
    if len(local) < _RANDOM_LOCAL_MIN_LEN:
        return
    digit_count = sum(char.isdigit() for char in local)
    if digit_count / len(local) >= _RANDOM_LOCAL_MIN_DIGIT_RATIO:
        detail = f"Random-looking local part ({digit_count} of {len(local)} chars are digits)"
    elif local.isascii() and not set(local.lower()) & set("aeiou"):
        detail = "Random-looking local part (no vowels)"
    else:
        return
    flags[account.user_id].append(Flag("random_local_part", detail))


def _flag_signup_bursts(accounts: list[AccountInfo], flags: dict[str, list[Flag]]) -> None:
    by_domain: dict[str, list[AccountInfo]] = defaultdict(list)
    for account in accounts:
        _, domain = _split_email(account.email)
        if domain and domain not in _PUBLIC_EMAIL_DOMAINS and account.signed_up_at > 0:
            by_domain[domain].append(account)

    for domain, group in by_domain.items():
        group.sort(key=lambda account: account.signed_up_at)
        end = 0
        counts = [0] * len(group)
        for start, account in enumerate(group):
            end = max(end, start)
            while end < len(group) and group[end].signed_up_at - account.signed_up_at <= _BURST_WINDOW_SECONDS:
                end += 1
            counts[start] = end - start
        # Mark qualifying intervals without materializing quadratic related-id lists.
        diff = [0] * (len(group) + 1)
        for start, count in enumerate(counts):
            if count >= _BURST_MIN_ACCOUNTS:
                diff[start] += 1
                diff[start + count] -= 1
        active = 0
        for idx, account in enumerate(group):
            active += diff[idx]
            if active:
                flags[account.user_id].append(Flag("signup_burst", f"At least 3 signups on {domain} within 1 hour"))
