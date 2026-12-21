"""Tests for web.api.account_flags (spam / look-alike detection)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from web.api.account_flags import AccountInfo, Flag, _levenshtein, _levenshtein_banded, canonical_email, flag_accounts
from web.api.routes.admin_users import _flag_cache_key

T0 = 1_700_000_000.0


def _account(user_id: str, email: str, name: str = "Test User", signed_up_at: float = T0) -> AccountInfo:
    return AccountInfo(user_id=user_id, email=email, name=name, signed_up_at=signed_up_at)


def _codes(result: dict[str, list[Flag]], user_id: str) -> list[str]:
    return [flag.code for flag in result.get(user_id, [])]


def test_banded_levenshtein_matches_plain_distance_within_bound():
    values = ["", "cat", "cart", "cut", "cast", "dog"]
    for left in values:
        for right in values:
            distance = _levenshtein(left, right)
            if distance <= 2:
                assert _levenshtein_banded(left, right, 2) == distance


def test_banded_levenshtein_caps_distance_above_bound():
    assert _levenshtein_banded("abcdef", "uvwxyz", 2) == 3


def test_overview_flag_cache_key_tracks_count_and_max_timestamps():
    class Record:
        def __init__(
            self,
            signed_up_at: float,
            banned_at: float,
            user_id="u",
            email="u@example.com",
            name="User",
            banned=False,
        ):
            self.signed_up_at = signed_up_at
            self.banned_at = banned_at
            self.user_id = user_id
            self.email = email
            self.name = name
            self.banned = banned

    baseline = _flag_cache_key([Record(1, 0), Record(3, 2)])
    assert baseline[:3] == (2, 3.0, 2.0)
    assert baseline != _flag_cache_key([Record(1, 0), Record(3, 2, email="edited@example.com")])
    assert baseline != _flag_cache_key([Record(1, 0), Record(3, 2, name="Edited")])
    same_max = [Record(1, 0, user_id="older", banned=False), Record(3, 2, user_id="newer", banned=True)]
    changed_ban = [Record(1, 0, user_id="older", banned=True), Record(3, 2, user_id="newer", banned=True)]
    assert _flag_cache_key(same_max) != _flag_cache_key(changed_ban)


def test_similar_email_exact_pair_is_not_relabelled_by_recent_scan_order():
    now = T0 + 100 * 86400
    old = _account("old", "john.smithson@gmail.com", "Older Person", now - 60 * 86400)
    recent = _account("recent", "johnsmithson+x@gmail.com", "Recent Person", now - 60)

    flags = flag_accounts([old, recent], now=now)

    detail = next(flag.detail for flag in flags["old"] if flag.code == "similar_email")
    assert detail.startswith("Same mailbox")
    assert "distance 0" not in detail


def test_flag_coverage_reports_truncation_separately_from_skips(monkeypatch):
    monkeypatch.setattr("web.api.account_flags._MAX_RECENT_ACCOUNTS", 1)
    now = T0 + 100 * 86400
    rows = [
        _account("old", "old@example.test", "Old Person", now - 60 * 86400),
        _account("new1", "new1@example.test", "New One", now - 100),
        _account("new2", "new2@example.test", "New Two", now - 50),
    ]

    _, coverage = flag_accounts(rows, now=now, with_metadata=True)

    assert coverage == {
        "skipped_rules": [],
        "truncated_rules": ["similar_email", "similar_name"],
        "recent_window": {"days": 30, "cap": 1, "scanned": 1},
    }


def test_flag_coverage_reports_rules_that_do_not_run():
    now = T0 + 100 * 86400
    rows = [
        _account(f"old-{i}", f"member{i}@domain{i}.example", f"Older Name {i}", now - 60 * 86400) for i in range(5001)
    ]

    _, coverage = flag_accounts(rows, now=now, with_metadata=True)

    assert coverage["skipped_rules"] == ["similar_name"]
    assert "similar_name" not in coverage["truncated_rules"]
    assert coverage["recent_window"] == {"days": 30, "cap": 80, "scanned": 0}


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
        # exactly one flag per code, listing every other account
        assert _codes(result, user_id) == ["similar_email"]
        assert set(result[user_id][0].related_user_ids) == set(others)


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


# --- review fixes -------------------------------------------------------------


def test_related_ids_are_symmetric_and_exclude_self():
    accounts = [
        _account("u1", "jsmith@gmail.com", name="Alice Green", signed_up_at=T0),
        _account("u2", "j.smith@gmail.com", name="Alice Green", signed_up_at=T0 + 10),
        _account("u3", "j.smith+x@gmail.com", name="Carol Gold", signed_up_at=T0 + 20),
        _account("u4", "a@newco.io", name="Ann Alpha", signed_up_at=T0),
        _account("u5", "b@newco.io", name="Bob Beta", signed_up_at=T0 + 5),
        _account("u6", "c@newco.io", name="Carol Gamma", signed_up_at=T0 + 9),
    ]
    result = flag_accounts(accounts)
    for user_id, flags in result.items():
        codes = [f.code for f in flags]
        assert len(codes) == len(set(codes)), "at most one flag per code per user"
        for flag in flags:
            assert user_id not in flag.related_user_ids
            for other in flag.related_user_ids:
                assert user_id in {r for f in result[other] if f.code == flag.code for r in f.related_user_ids}


def test_duplicate_user_id_records_do_not_relate_to_self():
    account = _account("u1", "jsmith@gmail.com", name="Alice Green")
    assert flag_accounts([account, account]) == {}


def test_similar_name_many_shared_names_get_single_flag():
    accounts = [_account(f"u{i}", f"person{i}x@acme{i}.com", name="Maria Garcia") for i in range(4)]
    result = flag_accounts(accounts)
    assert set(result) == {"u0", "u1", "u2", "u3"}
    for user_id in result:
        assert _codes(result, user_id) == ["similar_name"]
        assert len(result[user_id][0].related_user_ids) == 3


def test_similar_name_placeholder_names_ignored():
    accounts = [
        _account("u1", "a@one.com", name="Test User"),
        _account("u2", "b@two.com", name="test user"),
        _account("u3", "c@three.com", name="Admin"),
        _account("u4", "d@four.com", name="admin"),
    ]
    assert flag_accounts(accounts) == {}


def test_similar_name_skipped_above_account_cap(monkeypatch):
    monkeypatch.setattr("web.api.account_flags._MAX_SIMILAR_NAME_ACCOUNTS", 1)
    accounts = [
        _account("u1", "alice@one.com", name="Alice Johnson"),
        _account("u2", "bob@two.com", name="Alice Johnson"),
    ]
    assert flag_accounts(accounts) == {}


def test_similar_name_non_latin_names_compared():
    accounts = [
        _account("u1", "a@one.com", name="\u738b\u5c0f\u660e\u5f3a\u674e\u534e"),
        _account("u2", "b@two.com", name="\u738b\u5c0f\u660e\u5f3a\u674e\u534e"),
    ]
    assert _codes(flag_accounts(accounts), "u1") == ["similar_name"]


def test_disposable_subdomain_flagged():
    result = flag_accounts([_account("u1", "user@inbox.mailinator.com")])
    assert _codes(result, "u1") == ["disposable_domain"]


def test_disposable_lookalike_suffix_not_flagged():
    assert flag_accounts([_account("u1", "user@notmailinator.com")]) == {}


def test_random_local_part_non_latin_not_flagged_as_no_vowels():
    assert flag_accounts([_account("u1", "\u5f20\u4e09\u674e\u56db\u738b\u4e94\u8d75\u516d\u5b59\u4e03@corp.cn")]) == {}


def test_similar_email_large_bucket_skips_fuzzy_but_keeps_exact(monkeypatch):
    monkeypatch.setattr("web.api.account_flags._MAX_FUZZY_BUCKET", 1)
    accounts = [
        _account("u1", "michael@acme.com", name="Michael Scott"),
        _account("u2", "michale@acme.com", name="Dwight Schrute", signed_up_at=T0 + 7200),
        _account("u3", "michael+x@acme.com", name="Pam Beesly", signed_up_at=T0 + 14400),
    ]
    result = flag_accounts(accounts)
    assert set(result) == {"u1", "u3"}


def test_signup_burst_ignores_unknown_signup_times():
    names = ["Ann Alpha", "Bob Beta", "Carol Gamma"]
    accounts = [_account(f"u{i}", f"p{i}@oldco.io", name=n, signed_up_at=0.0) for i, n in enumerate(names)]
    assert flag_accounts(accounts) == {}


def test_planted_recent_lookalike_pair_flagged_at_5000():
    from web.api.account_flags import AccountInfo, flag_accounts

    now = 1_800_000_000.0
    accounts = [AccountInfo(f"u{i}", f"member{i}@gmail.com", f"Person Name{i}", now - 60 * 86400) for i in range(4998)]
    accounts.extend(
        (
            AccountInfo("planted-a", "johnny.appleseed@gmail.com", "Johnny Appleseed", now - 3600),
            AccountInfo("planted-b", "johnny.appleseeb@gmail.com", "Johnny Appleseeb", now - 60),
        )
    )
    flagged = flag_accounts(accounts, now=now)
    assert {"similar_email", "similar_name"} <= {f.code for uid in ("planted-a", "planted-b") for f in flagged[uid]}
