"""Time account flagging for 5,000 synthetic users."""

from __future__ import annotations

import time

from web.api.account_flags import AccountInfo, flag_accounts


def _suffix(value: int) -> str:
    chars = []
    for _ in range(3):
        chars.append(chr(ord("a") + value % 26))
        value //= 26
    return "".join(chars)


def main() -> None:
    now = time.time()
    users = [
        AccountInfo(
            user_id=f"user-{i}",
            email=f"member{i:04d}@domain{i}.example",
            name=f"Person {_suffix(i)} Sample",
            signed_up_at=now if i < 100 else now - 60 * 86400,
        )
        for i in range(5000)
    ]
    started = time.perf_counter()
    result = flag_accounts(users, now=now)
    print(f"5000 users: {time.perf_counter() - started:.3f}s ({len(result)} flagged)")


if __name__ == "__main__":
    main()
