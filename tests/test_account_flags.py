"""Tests for web.api.account_flags (spam / look-alike detection)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from web.api.account_flags import AccountInfo, Flag, canonical_email, flag_accounts

T0 = 1_700_000_000.0


def _account(user_id: str, email: str, name: str = "Test User", signed_up_at: float = T0) -> AccountInfo:
    return AccountInfo(user_id=user_id, email=email, name=name, signed_up_at=signed_up_at)


def _codes(result: dict[str, list[Flag]], user_id: str) -> list[str]:
    return [flag.code for flag in result.get(user_id, [])]


# --- canonical_email ---------------------------------------------------------


def test_canonical_email_lowercases_and_strips_plus_tag():
    assert canonical_email("Bob.Smith+news@Example.COM") == "bob.smith@example.com"


def test_canonical_email_gmail_removes_dots_and_strips_tag():
    assert canonical_email("J.Smith+news@Gmail.com") == "jsmith@gmail.com"


def test_canonical_email_googlemail_folds_into_gmail():
    assert canonical_email("j.smith@googlemail.com") == canonical_email("jsmith@gmail.com")


def test_canonical_email_keeps_dots_for_other_domains():
    assert canonical_email("first.last+tag@example.com") == "first.last@example.com"


def test_canonical_email_without_at_sign_is_lowercased():
    assert canonical_email("NotAnEmail") == "notanemail"


# --- similar_email ------------------------------------------------------------


def test_similar_email_canonical_match_flagged_both_ways():
    accounts = [
        _account("u1", "j.smith+work@gmail.com", name="Alice Green"),
        _account("u2", "jsmith@gmail.com", name="Charlie Brown"),
    ]
    result = flag_accounts(accounts)
    assert _codes(result, "u1") == ["similar_email"]
    assert _codes(result, "u2") == ["similar_email"]
    assert result["u1"][0].related_user_ids == ("u2",)
    assert result["u2"][0].related_user_ids == ("u1",)
    assert "jsmith@gmail.com" in result["u1"][0].detail


def test_similar_email_three_accounts_same_canonical_each_lists_others():
    accounts = [
        _account("u1", "jsmith@gmail.com", name="Alice Green"),
        _account("u2", "j.smith@gmail.com", name="Bob Grey"),
        _account("u3", "jsmith+1@gmail.com", name="Carol Gold"),
    ]
    result = flag_accounts(accounts)
    assert set(result) == {"u1", "u2", "u3"}
    for user_id, others in (("u1", ("u2", "u3")), ("u2", ("u1", "u3")), ("u3", ("u1", "u2"))):
        related = {r for flag in result[user_id] for r in flag.related_user_ids}
        assert related == set(others)


def test_similar_email_trailing_digits_flagged():
    accounts = [
        _account("u1", "alice42@acme.com", name="Alice Wonder"),
        _account("u2", "alice@acme.com", name="Bob Builder"),
    ]
    result = flag_accounts(accounts)
    assert _codes(result, "u1") == ["similar_email"]
    assert _codes(result, "u2") == ["similar_email"]


def test_similar_email_levenshtein_typo_flagged():
    accounts = [
        _account("u1", "michael@acme.com", name="Michael Scott"),
        _account("u2", "michale@acme.com", name="Dwight Schrute"),  # transposition, distance 2
    ]
    result = flag_accounts(accounts)
    assert _codes(result, "u1") == ["similar_email"]
    assert _codes(result, "u2") == ["similar_email"]
    assert "distance 2" in result["u1"][0].detail


def test_similar_email_googlemail_vs_gmail_flagged():
    accounts = [
        _account("u1", "john.doe@googlemail.com", name="John Doe"),
        _account("u2", "johndoe@gmail.com", name="Jane Roe"),
    ]
    result = flag_accounts(accounts)
    assert set(result) == {"u1", "u2"}


def test_similar_email_false_positive_john_vs_jane_same_domain():
    accounts = [
        _account("u1", "john@acme.com", name="John Doe"),
        _account("u2", "jane@acme.com", name="Jane Roe"),
    ]
    assert flag_accounts(accounts) == {}


def test_similar_email_false_positive_john_vs_jane_gmail():
    accounts = [
        _account("u1", "john@gmail.com", name="John Doe"),
        _account("u2", "jane@gmail.com", name="Jane Roe"),
    ]
    assert flag_accounts(accounts) == {}


def test_similar_email_false_positive_different_people_same_company_domain():
    accounts = [
        _account("u1", "alice.wonderland@acme.com", name="Alice Wonderland", signed_up_at=T0),
        _account("u2", "bob.builder@acme.com", name="Bob Builder", signed_up_at=T0 + 7200),
        _account("u3", "carol.danvers@acme.com", name="Carol Danvers", signed_up_at=T0 + 14400),
    ]
    assert flag_accounts(accounts) == {}


def test_similar_email_false_positive_same_local_part_different_domain():
    accounts = [
        _account("u1", "john@gmail.com", name="John Doe"),
        _account("u2", "john@example.com", name="Jane Roe"),
    ]
    assert flag_accounts(accounts) == {}


# --- similar_name -------------------------------------------------------------


def test_similar_name_equal_normalised_flagged():
    accounts = [
        _account("u1", "alice@acme.com", name="Alice Johnson"),
        _account("u2", "alice@other.com", name="alice johnson"),
    ]
    result = flag_accounts(accounts)
    assert _codes(result, "u1") == ["similar_name"]
    assert _codes(result, "u2") == ["similar_name"]
    assert result["u1"][0].related_user_ids == ("u2",)


def test_similar_name_levenshtein_one_flagged():
    accounts = [
        _account("u1", "bob@acme.com", name="Bob Jones"),
        _account("u2", "rob@acme.com", name="Rob Jones"),
    ]
    result = flag_accounts(accounts)
    assert _codes(result, "u1") == ["similar_name"]
    assert _codes(result, "u2") == ["similar_name"]


def test_similar_name_trailing_digits_stripped_before_compare():
    accounts = [
        _account("u1", "a@acme.com", name="Alicia1"),
        _account("u2", "b@acme.com", name="Alicia2"),
    ]
    result = flag_accounts(accounts)
    assert _codes(result, "u1") == ["similar_name"]
    assert _codes(result, "u2") == ["similar_name"]


def test_similar_name_false_positive_short_names():
    accounts = [
        _account("u1", "a@acme.com", name="Al"),
        _account("u2", "b@acme.com", name="Bo"),
    ]
    assert flag_accounts(accounts) == {}


def test_similar_name_false_positive_different_people():
    accounts = [
        _account("u1", "alice@acme.com", name="Alice Johnson"),
        _account("u2", "bob@acme.com", name="Robert Smith"),
    ]
    assert flag_accounts(accounts) == {}


def test_similar_name_false_positive_john_doe_vs_jane_roe():
    accounts = [
        _account("u1", "john@acme.com", name="John Doe"),
        _account("u2", "jane@acme.com", name="Jane Roe"),
    ]
    assert flag_accounts(accounts) == {}


# --- disposable_domain --------------------------------------------------------


@pytest.mark.parametrize(
    "domain",
    [
        "mailinator.com",
        "guerrillamail.com",
        "10minutemail.com",
        "tempmail.com",
        "yopmail.com",
        "throwawayemail.com",
        "temp-mail.org",
        "spamgourmet.com",
    ],
)
def test_disposable_domain_flagged(domain):
    result = flag_accounts([_account("u1", f"user@{domain}")])
    assert _codes(result, "u1") == ["disposable_domain"]
    assert domain in result["u1"][0].detail
    assert result["u1"][0].related_user_ids == ()


def test_disposable_domain_case_insensitive():
    result = flag_accounts([_account("u1", "User@Mailinator.COM")])
    assert _codes(result, "u1") == ["disposable_domain"]


def test_disposable_domain_false_positives():
    accounts = [
        _account("u1", "user@gmail.com", name="Alice Green"),
        _account("u2", "user@acme.com", name="Bob Grey"),
    ]
    assert flag_accounts(accounts) == {}


# --- signup_burst -------------------------------------------------------------


def test_signup_burst_three_accounts_within_hour_flagged():
    accounts = [
        _account("u1", "a@newco.io", name="Ann Alpha", signed_up_at=T0),
        _account("u2", "b@newco.io", name="Bob Beta", signed_up_at=T0 + 600),
        _account("u3", "c@newco.io", name="Carol Gamma", signed_up_at=T0 + 1200),
    ]
    result = flag_accounts(accounts)
    assert set(result) == {"u1", "u2", "u3"}
    for user_id in ("u1", "u2", "u3"):
        assert _codes(result, user_id) == ["signup_burst"]
    assert result["u1"][0].related_user_ids == ("u2", "u3")
    assert "newco.io" in result["u1"][0].detail


def test_signup_burst_two_accounts_not_flagged():
    accounts = [
        _account("u1", "a@newco.io", name="Ann Alpha", signed_up_at=T0),
        _account("u2", "b@newco.io", name="Bob Beta", signed_up_at=T0 + 600),
    ]
    assert flag_accounts(accounts) == {}


def test_signup_burst_spread_out_not_flagged():
    accounts = [
        _account("u1", "a@newco.io", name="Ann Alpha", signed_up_at=T0),
        _account("u2", "b@newco.io", name="Bob Beta", signed_up_at=T0 + 4000),
        _account("u3", "c@newco.io", name="Carol Gamma", signed_up_at=T0 + 8000),
    ]
    assert flag_accounts(accounts) == {}


@pytest.mark.parametrize("domain", ["gmail.com", "outlook.com", "yahoo.com", "icloud.com"])
def test_signup_burst_public_providers_excluded(domain):
    accounts = [
        _account("u1", f"a@{domain}", name="Ann Alpha", signed_up_at=T0),
        _account("u2", f"b@{domain}", name="Bob Beta", signed_up_at=T0 + 600),
        _account("u3", f"c@{domain}", name="Carol Gamma", signed_up_at=T0 + 1200),
    ]
    assert flag_accounts(accounts) == {}


def test_signup_burst_different_domains_not_flagged():
    accounts = [
        _account("u1", "a@one.io", name="Ann Alpha", signed_up_at=T0),
        _account("u2", "b@two.io", name="Bob Beta", signed_up_at=T0 + 600),
        _account("u3", "c@three.io", name="Carol Gamma", signed_up_at=T0 + 1200),
    ]
    assert flag_accounts(accounts) == {}


def test_signup_burst_now_excludes_future_accounts():
    accounts = [
        _account("u1", "a@newco.io", name="Ann Alpha", signed_up_at=T0),
        _account("u2", "b@newco.io", name="Bob Beta", signed_up_at=T0 + 100),
        _account("u3", "c@newco.io", name="Carol Gamma", signed_up_at=T0 + 200),
    ]
    assert flag_accounts(accounts, now=T0 + 150) == {}
    assert set(flag_accounts(accounts, now=T0 + 250)) == {"u1", "u2", "u3"}


# --- random_local_part --------------------------------------------------------


def test_random_local_part_no_vowels_flagged():
    result = flag_accounts([_account("u1", "xq7zk9w3m2p1@corp.com")])
    assert _codes(result, "u1") == ["random_local_part"]
    assert "no vowels" in result["u1"][0].detail


def test_random_local_part_digit_ratio_flagged():
    result = flag_accounts([_account("u1", "ab12cd34ef56@corp.com")])
    assert _codes(result, "u1") == ["random_local_part"]
    assert "digits" in result["u1"][0].detail


def test_random_local_part_length_and_ratio_boundaries():
    accounts = [
        _account("short", "xq7zk9w3m@corp.com", name="Short Person", signed_up_at=T0),  # 9 chars, would match otherwise
        _account(
            "under_half", "ab12cd34ef5@corp.com", name="Half Person", signed_up_at=T0 + 7200
        ),  # 11 chars, 45% digits
        _account("normal", "christopher@corp.com", name="Normal Person", signed_up_at=T0 + 14400),
        _account("dotted", "john.smith@corp.com", name="Dotted Person", signed_up_at=T0 + 21600),
    ]
    assert flag_accounts(accounts) == {}


def test_random_local_part_false_positive_long_vowel_names():
    accounts = [
        _account("u1", "alexandra.thompson@acme.com", name="Alexandra Thompson"),
        _account("u2", "george.washington@acme.com", name="George Washington"),
    ]
    assert flag_accounts(accounts) == {}


# --- overall behaviour --------------------------------------------------------


def test_only_flagged_users_appear_in_result():
    accounts = [
        _account("flagged", "user@mailinator.com", name="Test User"),
        _account("clean", "nice.person@acme.com", name="Nice Person"),
    ]
    result = flag_accounts(accounts)
    assert set(result) == {"flagged"}


def test_multiple_flags_for_same_user():
    result = flag_accounts([_account("u1", "xq7zk9w3m2p1@mailinator.com")])
    assert _codes(result, "u1") == ["disposable_domain", "random_local_part"]


def test_empty_accounts_returns_empty_dict():
    assert flag_accounts([]) == {}


def test_flag_dataclass_is_frozen_with_default_related_ids():
    flag = Flag(code="x", detail="y")
    assert flag.related_user_ids == ()
    with pytest.raises(FrozenInstanceError):
        flag.code = "z"
