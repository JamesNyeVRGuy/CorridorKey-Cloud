"""Tests for fast deterministic account signup signals."""

from __future__ import annotations

from web.api.account_flags import AccountInfo, canonical_email, flag_accounts
from web.api.routes.admin_users import _flag_cache_key

T0 = 1_700_000_000.0


def _account(user_id: str, email: str, name: str = "Test User", signed_up_at: float = T0) -> AccountInfo:
    return AccountInfo(user_id, email, name, signed_up_at)


def _codes(result, user_id):
    return [flag.code for flag in result.get(user_id, [])]


def test_canonical_email_normalizes_gmail_aliases_and_plus_tags():
    assert canonical_email("J.Smith+news@GoogleMail.com") == "jsmith@gmail.com"
    assert canonical_email("First.Last+news@example.com") == "first.last@example.com"


def test_exact_canonical_email_duplicates_are_flagged():
    result = flag_accounts(
        [
            _account("one", "j.smith+work@gmail.com"),
            _account("two", "jsmith@gmail.com"),
            _account("three", "other@gmail.com"),
        ]
    )
    assert _codes(result, "one") == ["similar_email"]
    assert _codes(result, "two") == ["similar_email"]
    assert "three" not in result


def test_python_disposable_domain_and_subdomain_are_flagged():
    result = flag_accounts(
        [
            _account("direct", "user@mailinator.com"),
            _account("subdomain", "user@sub.tempmail.com"),
            _account("normal", "user@corridorkey.example"),
        ]
    )
    assert _codes(result, "direct") == ["disposable_domain"]
    assert _codes(result, "subdomain") == ["disposable_domain"]
    assert "normal" not in result


def test_signup_burst_flags_accounts_in_one_hour():
    result = flag_accounts(
        [_account(f"u{i}", f"member{i}@small-domain.test", signed_up_at=T0 + i * 600) for i in range(3)]
    )
    assert all(_codes(result, f"u{i}") == ["signup_burst"] for i in range(3))


def test_signup_burst_does_not_flag_public_domains_or_unknown_times():
    rows = [_account(f"u{i}", f"member{i}@gmail.com", signed_up_at=0) for i in range(3)]
    assert flag_accounts(rows) == {}


def test_random_local_part_signal_is_retained():
    result = flag_accounts([_account("random", "abc123456789@example.com")])
    assert _codes(result, "random") == ["random_local_part"]


def test_metadata_reports_no_skipped_or_truncated_rules_for_large_inputs():
    rows = [_account(f"u{i}", f"member{i}@gmail.com") for i in range(10_000)]
    _, metadata = flag_accounts(rows, with_metadata=True)
    assert metadata == {"skipped_rules": [], "truncated_rules": []}


def test_overview_cache_key_tracks_banned_state_when_max_timestamp_is_unchanged():
    class Record:
        def __init__(self, banned):
            self.signed_up_at = 1
            self.banned_at = 7
            self.user_id = "user"
            self.email = "user@example.com"
            self.name = "User"
            self.banned = banned

    assert _flag_cache_key([Record(False)]) != _flag_cache_key([Record(True)])
