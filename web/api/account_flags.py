"""Spam / look-alike detection for user accounts (auth v2, admin user overview).

Pure Python, standard library only, no I/O. ``flag_accounts`` takes a batch
of ``AccountInfo`` records and returns per-user flags for suspicious
signups: look-alike emails and names, disposable domains, signup bursts and
random-looking local parts.

The pairwise comparisons are O(n^2) in the worst case, which is fine up to a
few thousand users; email rules are bucketed by domain first.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

__all__ = ["AccountInfo", "Flag", "canonical_email", "flag_accounts"]

#: Providers excluded from ``signup_burst``: mass signups there carry no
#: useful signal and would drown the admin view in noise.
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

#: Common disposable-mail domains. Deliberately a small, boring list; the
#: admin view only needs to surface the obvious ones.
_DISPOSABLE_DOMAINS = frozenset(
    {
        "0-mail.com",
        "10minutemail.com",
        "10minutemail.net",
        "10minutemail.org",
        "10minutemail.co.uk",
        "20minutemail.com",
        "33mail.com",
        "discard.email",
        "dispostable.com",
        "dispostable.net",
        "dispostable.org",
        "dropmy.me",
        "fakebox.xyz",
        "getairmail.com",
        "getnada.com",
        "guerrillamail.com",
        "guerrillamail.net",
        "guerrillamail.org",
        "jetable.org",
        "jetable.fr",
        "maildrop.cc",
        "maildrop2.com",
        "mailsac.com",
        "mailsac.net",
        "mailinator.com",
        "mailinator.net",
        "mailinator.org",
        "spamgourmet.com",
        "temp-mail.com",
        "temp-mail.io",
        "temp-mail.net",
        "temp-mail.org",
        "temp-mailbox.com",
        "tempinbox.com",
        "tempinbox.io",
        "tempinbox.net",
        "tempinbox.org",
        "tempmail.com",
        "tempmail.io",
        "tempmail.net",
        "tempmail.org",
        "tempmailo.com",
        "tempr.email",
        "trashmail.com",
        "trashmail.net",
        "trashmail.org",
        "throwawayemail.com",
        "throwawayemail.io",
        "throwawayemail.net",
        "throwawayemail.org",
        "yopmail.com",
        "yopmail.fr",
        "yopmail.net",
    }
)

_BURST_WINDOW_SECONDS = 3600.0
_BURST_MIN_ACCOUNTS = 3
_SIMILAR_EMAIL_MAX_DISTANCE = 2
_SIMILAR_EMAIL_MIN_LOCAL_LEN = 6
_SIMILAR_NAME_MAX_DISTANCE = 1
_SIMILAR_NAME_MIN_LEN = 5
_RANDOM_LOCAL_MIN_LEN = 10
_RANDOM_LOCAL_MAX_VOWEL_RATIO = 0.5  # local part is "random" when >= 50% digits

_TRAILING_DIGITS_RE = re.compile(r"\d+$")
_NON_LETTERS_RE = re.compile(r"[^a-z]")
_VOWELS = frozenset("aeiou")


@dataclass(frozen=True)
class AccountInfo:
    user_id: str
    email: str
    name: str
    signed_up_at: float  # epoch seconds


@dataclass(frozen=True)
class Flag:
    code: str  # similar_email | similar_name | disposable_domain | signup_burst | random_local_part
    detail: str  # human-readable, e.g. "Same mailbox as bob@gmail.com (dots/+tag removed)"
    related_user_ids: tuple[str, ...] = ()


def canonical_email(email: str) -> str:
    """Lowercase and strip a ``+tag`` from the local part.

    For gmail.com and googlemail.com the dots are also removed and
    googlemail is folded into gmail, so ``J.Smith+news@GoogleMail.com`` and
    ``jsmith@gmail.com`` canonicalise to the same value.
    """
    local, domain = _split_email(email)
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        domain = "gmail.com"
        local = local.replace(".", "")
    if not domain:
        return local
    return f"{local}@{domain}"


def flag_accounts(accounts: list[AccountInfo], *, now: float | None = None) -> dict[str, list[Flag]]:
    """Return per-user flags for every account that has at least one.

    ``now`` is the scan time; accounts with ``signed_up_at`` after it are
    ignored (clock-skew / future-dated rows should not be flagged).
    """
    if now is not None:
        accounts = [a for a in accounts if a.signed_up_at <= now]

    flags: dict[str, list[Flag]] = defaultdict(list)
    for rule in (_similar_emails, _similar_names, _disposable_domains, _signup_bursts, _random_local_parts):
        for user_id, user_flags in rule(accounts).items():
            flags[user_id].extend(user_flags)

    # ``defaultdict`` would leak empty lists; rebuild keeping account order.
    return {account.user_id: flags[account.user_id] for account in accounts if flags[account.user_id]}


def _split_email(email: str) -> tuple[str, str]:
    if "@" not in email:
        return email.lower(), ""
    local, _, domain = email.rpartition("@")
    return local.lower(), domain.lower()


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current = [i]
        for j, char_b in enumerate(b, start=1):
            cost = 0 if char_a == char_b else 1
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost))
        previous = current
    return previous[-1]


def _normalise_name(name: str) -> str:
    """Lowercase, drop trailing digits, keep letters only."""
    return _NON_LETTERS_RE.sub("", _TRAILING_DIGITS_RE.sub("", name.strip().lower()))


def _similar_emails(accounts: list[AccountInfo]) -> dict[str, list[Flag]]:
    flags: dict[str, list[Flag]] = defaultdict(list)
    by_domain: dict[str, list[AccountInfo]] = defaultdict(list)
    for account in accounts:
        canonical = canonical_email(account.email)
        if "@" not in canonical:
            continue  # not an email address; nothing to compare
        _, domain = _split_email(canonical)
        by_domain[domain].append(account)

    for group in by_domain.values():
        for i, account in enumerate(group):
            for other in group[i + 1 :]:
                pair = _email_pair_flags(account, other)
                if pair is None:
                    continue
                flags[account.user_id].append(pair[0])
                flags[other.user_id].append(pair[1])

    return flags


def _email_pair_flags(a: AccountInfo, b: AccountInfo) -> tuple[Flag, Flag] | None:
    """Flags for a similar-mailbox pair, one per direction, or None."""
    a_local = _split_email(canonical_email(a.email))[0]
    b_local = _split_email(canonical_email(b.email))[0]

    if a_local == b_local:
        prefix, detail = "Same mailbox", "(dots/+tag removed)"
    else:
        a_stripped = _TRAILING_DIGITS_RE.sub("", a_local)
        b_stripped = _TRAILING_DIGITS_RE.sub("", b_local)
        if a_stripped and a_stripped == b_stripped and len(a_stripped) >= 4:
            prefix, detail = "Same mailbox", "(trailing digits removed)"
        elif len(a_local) >= _SIMILAR_EMAIL_MIN_LOCAL_LEN and len(b_local) >= _SIMILAR_EMAIL_MIN_LOCAL_LEN:
            distance = _levenshtein(a_local, b_local)
            if distance > _SIMILAR_EMAIL_MAX_DISTANCE:
                return None
            prefix, detail = "Similar mailbox", f"(local-part distance {distance})"
        else:
            return None

    return (
        Flag(code="similar_email", detail=f"{prefix} as {b.email} {detail}", related_user_ids=(b.user_id,)),
        Flag(code="similar_email", detail=f"{prefix} as {a.email} {detail}", related_user_ids=(a.user_id,)),
    )


def _similar_names(accounts: list[AccountInfo]) -> dict[str, list[Flag]]:
    flags: dict[str, list[Flag]] = defaultdict(list)
    normalised = [(account, _normalise_name(account.name)) for account in accounts]
    for i, (account, norm_a) in enumerate(normalised):
        for other, norm_b in normalised[i + 1 :]:
            if len(norm_a) < _SIMILAR_NAME_MIN_LEN or len(norm_b) < _SIMILAR_NAME_MIN_LEN:
                continue
            distance = 0 if norm_a == norm_b else _levenshtein(norm_a, norm_b)
            if distance > _SIMILAR_NAME_MAX_DISTANCE:
                continue
            flags[account.user_id].append(
                Flag(
                    code="similar_name",
                    detail=f"Similar name to {other.name} (normalised, distance {distance})",
                    related_user_ids=(other.user_id,),
                )
            )
            flags[other.user_id].append(
                Flag(
                    code="similar_name",
                    detail=f"Similar name to {account.name} (normalised, distance {distance})",
                    related_user_ids=(account.user_id,),
                )
            )
    return flags


def _disposable_domains(accounts: list[AccountInfo]) -> dict[str, list[Flag]]:
    flags: dict[str, list[Flag]] = defaultdict(list)
    for account in accounts:
        domain = _split_email(account.email)[1]
        if domain in _DISPOSABLE_DOMAINS:
            flags[account.user_id].append(
                Flag(
                    code="disposable_domain",
                    detail=f"Disposable email domain: {domain}",
                )
            )
    return flags


def _signup_bursts(accounts: list[AccountInfo]) -> dict[str, list[Flag]]:
    flags: dict[str, list[Flag]] = defaultdict(list)
    by_domain: dict[str, list[AccountInfo]] = defaultdict(list)
    for account in accounts:
        domain = _split_email(account.email)[1]
        if not domain or domain in _PUBLIC_EMAIL_DOMAINS:
            continue
        by_domain[domain].append(account)

    for domain, group in by_domain.items():
        group.sort(key=lambda account: account.signed_up_at)
        related: dict[str, set[str]] = defaultdict(set)
        for i, account in enumerate(group):
            last = i
            while (
                last + 1 < len(group) and group[last + 1].signed_up_at - account.signed_up_at <= _BURST_WINDOW_SECONDS
            ):
                last += 1
            if last - i + 1 < _BURST_MIN_ACCOUNTS:
                continue
            window = group[i : last + 1]
            for member in window:
                related[member.user_id].update(other.user_id for other in window if other is not member)

        for member in group:
            neighbours = sorted(related.get(member.user_id, ()))
            if not neighbours:
                continue
            flags[member.user_id].append(
                Flag(
                    code="signup_burst",
                    detail=f"{len(neighbours) + 1} signups on {domain} within 1 hour",
                    related_user_ids=tuple(neighbours),
                )
            )
    return flags


def _random_local_parts(accounts: list[AccountInfo]) -> dict[str, list[Flag]]:
    flags: dict[str, list[Flag]] = defaultdict(list)
    for account in accounts:
        if "@" not in account.email:
            continue
        local = _split_email(canonical_email(account.email))[0]
        if len(local) < _RANDOM_LOCAL_MIN_LEN:
            continue
        digit_count = sum(char.isdigit() for char in local)
        if digit_count / len(local) >= _RANDOM_LOCAL_MAX_VOWEL_RATIO:
            detail = f"Random-looking local part ({digit_count} of {len(local)} chars are digits)"
        elif not _VOWELS & set(local):
            detail = "Random-looking local part (no vowels)"
        else:
            continue
        flags[account.user_id].append(Flag(code="random_local_part", detail=detail))
    return flags
