"""Spam / look-alike detection for user accounts (auth v2, admin user overview).

Pure Python, standard library only, no I/O. ``flag_accounts`` takes a batch
of ``AccountInfo`` records and returns per-user flags for suspicious
signups: look-alike emails and names, disposable domains, signup bursts and
random-looking local parts.

Email rules are bucketed by domain first. The remaining pairwise comparisons
(fuzzy emails within one domain, similar_name across all accounts) are O(n^2)
and are skipped above 5000 accounts.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations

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
_SIMILAR_EMAIL_MIN_STRIPPED_LEN = 4
_MAX_FUZZY_BUCKET = 5000  # per-domain cap for pairwise Levenshtein on local parts
_MAX_SIMILAR_NAME_ACCOUNTS = 5000  # similar_name is O(n^2); skipped above this
_RECENT_SIGNUP_SECONDS = 30 * 86400.0
_MAX_RECENT_ACCOUNTS = 80
_SIMILAR_NAME_MAX_DISTANCE = 1
_SIMILAR_NAME_MIN_LEN = 5
_RANDOM_LOCAL_MIN_LEN = 10
_RANDOM_LOCAL_MIN_DIGIT_RATIO = 0.5  # local part is "random" when >= 50% digits

_TRAILING_DIGITS_RE = re.compile(r"\d+$")
#: Generic names that many unrelated people type into a signup form.
_PLACEHOLDER_NAMES = frozenset(
    {"testuser", "test", "user", "admin", "administrator", "anonymous", "unknown", "noname", "name", "firstlast"}
)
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


def flag_accounts(accounts: list[AccountInfo], *, now: float | None = None, with_metadata: bool = False):
    """Return per-user flags for every account that has at least one.

    ``now`` is the scan time; accounts with ``signed_up_at`` after it are
    ignored (clock-skew / future-dated rows should not be flagged).
    """
    # One record per user id, so a user can never be listed as related to itself.
    accounts = list({a.user_id: a for a in accounts}.values())
    if now is not None:
        accounts = [a for a in accounts if a.signed_up_at <= now]
    comparison_now = now if now is not None else max((a.signed_up_at for a in accounts), default=0.0)
    recent = sorted(
        (a for a in accounts if a.signed_up_at >= comparison_now - _RECENT_SIGNUP_SECONDS),
        key=lambda a: a.signed_up_at,
        reverse=True,
    )
    skipped_rules = []
    truncated_rules = []
    if len(recent) > _MAX_RECENT_ACCOUNTS:
        recent = recent[:_MAX_RECENT_ACCOUNTS]
        truncated_rules.extend(("similar_email", "similar_name"))
    recent_ids = {a.user_id for a in recent}

    email_bucket_counts: dict[str, int] = defaultdict(int)
    for account in accounts:
        canonical = canonical_email(account.email)
        if "@" in canonical:
            email_bucket_counts[_split_email(canonical)[1]] += 1
    if any(count > _MAX_FUZZY_BUCKET for count in email_bucket_counts.values()):
        truncated_rules.append("similar_email")
    if len(accounts) > _MAX_SIMILAR_NAME_ACCOUNTS:
        skipped_rules.append("similar_name")
    truncated_rules = sorted(set(truncated_rules) - set(skipped_rules))
    recent_window = {
        "days": int(_RECENT_SIGNUP_SECONDS / 86400),
        "cap": _MAX_RECENT_ACCOUNTS,
        "scanned": len(recent),
    }

    flags: dict[str, list[Flag]] = defaultdict(list)
    for rule in (_disposable_domains, _signup_bursts, _random_local_parts):
        for user_id, user_flags in rule(accounts).items():
            flags[user_id].extend(user_flags)
    for rule in (_similar_emails, _similar_names):
        for user_id, user_flags in rule(accounts, recent_ids).items():
            flags[user_id].extend(user_flags)

    # ``defaultdict`` would leak empty lists; rebuild keeping account order.
    result = {account.user_id: flags[account.user_id] for account in accounts if flags[account.user_id]}
    metadata = {
        "skipped_rules": skipped_rules,
        "truncated_rules": truncated_rules,
        "recent_window": recent_window,
    }
    return (result, metadata) if with_metadata else result


def _split_email(email: str) -> tuple[str, str]:
    if "@" not in email:
        return email.strip().lower(), ""
    local, _, domain = email.strip().rpartition("@")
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


def _levenshtein_banded(a: str, b: str, max_distance: int) -> int:
    """Return exact edit distance up to max_distance, otherwise max_distance + 1."""
    if abs(len(a) - len(b)) > max_distance:
        return max_distance + 1
    if len(a) > len(b):
        a, b = b, a
    previous = {j: j for j in range(min(len(b), max_distance) + 1)}
    for i, char_a in enumerate(a, 1):
        lo, hi = max(0, i - max_distance), min(len(b), i + max_distance)
        current = {}
        for j in range(lo, hi + 1):
            if j == 0:
                current[j] = i
            else:
                current[j] = min(
                    previous.get(j, max_distance + 1) + 1,
                    current.get(j - 1, max_distance + 1) + 1,
                    previous.get(j - 1, max_distance + 1) + (char_a != b[j - 1]),
                )
        if min(current.values(), default=max_distance + 1) > max_distance:
            return max_distance + 1
        previous = current
    return min(previous.get(len(b), max_distance + 1), max_distance + 1)


def _normalise_name(name: str) -> str:
    """Lowercase, drop trailing digits, keep letters only."""
    stripped = _TRAILING_DIGITS_RE.sub("", name.strip().casefold())
    return "".join(char for char in stripped if char.isalpha())


def _fuzzy_prefilter(a: str, b: str, max_distance: int) -> bool:
    """Cheap reject: strings whose lengths differ by more than the max distance."""
    return abs(len(a) - len(b)) <= max_distance


def _merge_related(related: dict[str, dict[str, str]], code: str) -> dict[str, list[Flag]]:
    """Collapse per-pair findings into one flag per user, listing every other account."""
    flags: dict[str, list[Flag]] = {}
    for user_id, others in related.items():
        first_id = next(iter(others))
        detail = others[first_id]
        if len(others) > 1:
            detail += f" (and {len(others) - 1} more)"
        flags[user_id] = [Flag(code=code, detail=detail, related_user_ids=tuple(others))]
    return flags


def _similar_emails(accounts: list[AccountInfo], recent_ids: set[str] | None = None) -> dict[str, list[Flag]]:
    by_domain: dict[str, list[tuple[AccountInfo, str]]] = defaultdict(list)
    for account in accounts:
        canonical = canonical_email(account.email)
        if "@" not in canonical:
            continue  # not an email address; nothing to compare
        local, domain = _split_email(canonical)
        by_domain[domain].append((account, local))

    related: dict[str, dict[str, str]] = defaultdict(dict)
    for group in by_domain.values():
        # Exact and trailing-digit matches are found by hashing, so they stay
        # linear in the bucket size even for huge public-provider buckets.
        pairs: dict[tuple[int, int], tuple[str, str]] = {}
        exact: dict[str, list[int]] = defaultdict(list)
        stripped: dict[str, list[int]] = defaultdict(list)
        for idx, (_, local) in enumerate(group):
            exact[local].append(idx)
            base = _TRAILING_DIGITS_RE.sub("", local)
            if len(base) >= _SIMILAR_EMAIL_MIN_STRIPPED_LEN:
                stripped[base].append(idx)
        for members in exact.values():
            for pair in combinations(members, 2):
                pairs[pair] = ("Same mailbox", "(dots/+tag removed)")
        for members in stripped.values():
            for pair in combinations(members, 2):
                pairs.setdefault(pair, ("Same mailbox", "(trailing digits removed)"))

        # Fuzzy comparisons are bounded within each domain bucket.
        if len(group) <= _MAX_FUZZY_BUCKET:
            recent_indexes = [
                i for i, (account, _) in enumerate(group) if recent_ids is None or account.user_id in recent_ids
            ]
            seen_pairs: set[tuple[int, int]] = set()
            for i in recent_indexes:
                account, a_local = group[i]
                if len(a_local) < _SIMILAR_EMAIL_MIN_LOCAL_LEN:
                    continue
                for j, (_, b_local) in enumerate(group):
                    pair = tuple(sorted((i, j)))
                    if i == j or pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    if (
                        len(b_local) < _SIMILAR_EMAIL_MIN_LOCAL_LEN
                        or tuple(sorted((i, j))) in pairs
                        or not _fuzzy_prefilter(a_local, b_local, _SIMILAR_EMAIL_MAX_DISTANCE)
                    ):
                        continue
                    distance = _levenshtein_banded(a_local, b_local, _SIMILAR_EMAIL_MAX_DISTANCE)
                    if distance <= _SIMILAR_EMAIL_MAX_DISTANCE:
                        pairs[tuple(sorted((i, j)))] = ("Similar mailbox", f"(local-part distance {distance})")

        for (i, j), (prefix, detail) in sorted(pairs.items()):
            a, b = group[i][0], group[j][0]
            related[a.user_id].setdefault(b.user_id, f"{prefix} as {b.email} {detail}")
            related[b.user_id].setdefault(a.user_id, f"{prefix} as {a.email} {detail}")

    return _merge_related(related, "similar_email")


def _similar_names(accounts: list[AccountInfo], recent_ids: set[str] | None = None) -> dict[str, list[Flag]]:
    # Pairwise Levenshtein over every account is O(n^2); beyond this size the
    # rule would stall the admin overview, so it is skipped entirely.
    if len(accounts) > _MAX_SIMILAR_NAME_ACCOUNTS:
        return {}

    candidates = []
    for account in accounts:
        norm = _normalise_name(account.name)
        if len(norm) >= _SIMILAR_NAME_MIN_LEN and norm not in _PLACEHOLDER_NAMES:
            candidates.append((account, norm))

    related: dict[str, dict[str, str]] = defaultdict(dict)
    recent_indexes = [
        i for i, (account, _) in enumerate(candidates) if recent_ids is None or account.user_id in recent_ids
    ]
    seen_pairs: set[tuple[int, int]] = set()
    for i in recent_indexes:
        account, norm_a = candidates[i]
        for j, (other, norm_b) in enumerate(candidates):
            pair = tuple(sorted((i, j)))
            if i == j or pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            if not _fuzzy_prefilter(norm_a, norm_b, _SIMILAR_NAME_MAX_DISTANCE):
                continue
            distance = _levenshtein_banded(norm_a, norm_b, _SIMILAR_NAME_MAX_DISTANCE)
            if distance > _SIMILAR_NAME_MAX_DISTANCE:
                continue
            related[account.user_id].setdefault(other.user_id, f"Similar name to {other.name}")
            related[other.user_id].setdefault(account.user_id, f"Similar name to {account.name}")
    return _merge_related(related, "similar_name")


def _disposable_domains(accounts: list[AccountInfo]) -> dict[str, list[Flag]]:
    flags: dict[str, list[Flag]] = defaultdict(list)
    for account in accounts:
        domain = _split_email(account.email)[1]
        labels = domain.split(".")
        # Match the domain itself and any subdomain of a listed domain.
        if any(".".join(labels[i:]) in _DISPOSABLE_DOMAINS for i in range(len(labels))):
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
        # signed_up_at <= 0 means "unknown" (legacy rows); they would all look
        # like one burst at the epoch.
        if not domain or domain in _PUBLIC_EMAIL_DOMAINS or account.signed_up_at <= 0:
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
        if digit_count / len(local) >= _RANDOM_LOCAL_MIN_DIGIT_RATIO:
            detail = f"Random-looking local part ({digit_count} of {len(local)} chars are digits)"
        elif local.isascii() and not _VOWELS & set(local):
            # ASCII only: a non-Latin local part has no a/e/i/o/u by nature.
            detail = "Random-looking local part (no vowels)"
        else:
            continue
        flags[account.user_id].append(Flag(code="random_local_part", detail=detail))
    return flags
