"""Benchmark realistic admin flag populations at supported scales."""

from __future__ import annotations

import random
import time

from web.api.account_flags import AccountInfo, flag_accounts

FIRST = (
    "Alex",
    "Avery",
    "Casey",
    "Jordan",
    "Morgan",
    "Riley",
    "Taylor",
    "Cameron",
    "Jamie",
    "Parker",
    "Quinn",
    "Drew",
    "Robin",
    "Skyler",
    "Reese",
    "Rowan",
    "Sam",
    "Kendall",
    "Emerson",
    "Finley",
)
LAST = (
    "Smith",
    "Johnson",
    "Brown",
    "Jones",
    "Garcia",
    "Miller",
    "Davis",
    "Wilson",
    "Anderson",
    "Thomas",
    "Taylor",
    "Moore",
    "Martin",
    "Lee",
    "Perez",
    "Thompson",
    "White",
    "Harris",
    "Sanchez",
    "Clark",
)
DOMAINS = ("gmail.com", "outlook.com", "yahoo.com", "icloud.com", "proton.me", "example.org")


def population(size: int, now: float) -> list[AccountInfo]:
    rng = random.Random(71 + size)
    rows = []
    for i in range(size):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        domain = "gmail.com" if rng.random() < 0.5 else rng.choice(DOMAINS[1:])
        suffix = str(i) if i % 4 == 0 else ""
        age = rng.random() * 30 * 86400 if i < size // 10 else 60 * 86400 + rng.random() * 300 * 86400
        rows.append(
            AccountInfo(f"user-{i}", f"{first.lower()}.{last.lower()}{suffix}@{domain}", f"{first} {last}", now - age)
        )
    if size > 2:
        rows[-2] = AccountInfo("planted-a", "johnny.appleseed@gmail.com", "Johnny Appleseed", now - 3600)
        rows[-1] = AccountInfo("planted-b", "johnny.appleseeb@gmail.com", "Johnny Appleseeb", now - 60)
    return rows


def main() -> None:
    now = time.time()
    for size in (1000, 3200, 5000):
        rows = population(size, now)
        started = time.perf_counter()
        flags, skipped = flag_accounts(rows, now=now, with_skipped_rules=True)
        elapsed = time.perf_counter() - started
        planted = all(
            any(f.code in ("similar_email", "similar_name") for f in flags.get(uid, ()))
            for uid in ("planted-a", "planted-b")
        )
        print(f"{size} users: {elapsed:.3f}s; {len(flags)} flagged; planted pair={planted}; skipped={skipped}")


if __name__ == "__main__":
    main()
