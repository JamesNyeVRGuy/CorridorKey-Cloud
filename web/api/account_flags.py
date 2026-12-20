"""Spam / look-alike account flags (temporary stub of the interface).

This stub is replaced by the real implementation. It only fixes the public
names and shapes that callers import.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AccountInfo:
    user_id: str
    email: str
    name: str
    signed_up_at: float  # epoch seconds


@dataclass(frozen=True)
class Flag:
    code: str  # similar_email | similar_name | disposable_domain | signup_burst | random_local_part
    detail: str
    related_user_ids: tuple[str, ...] = ()


def canonical_email(email: str) -> str:
    return email.lower()


def flag_accounts(accounts: list[AccountInfo], *, now: float | None = None) -> dict[str, list[Flag]]:
    return {}
