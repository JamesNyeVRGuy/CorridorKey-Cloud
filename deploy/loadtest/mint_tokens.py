"""Mint short-lived test JWTs for the load test.

Reads the signing secret from CK_JWT_SECRET (or JWT_SECRET) and writes a JSON
array of tokens for synthetic users. Use against a staging stack only: the
tokens are valid member logins for whoever holds the file.

    CK_JWT_SECRET=... python deploy/loadtest/mint_tokens.py --users 5000
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

import jwt


def main() -> int:
    parser = argparse.ArgumentParser(description="Mint load-test JWTs.")
    parser.add_argument("--users", type=int, default=5000, help="Number of synthetic users (default 5000).")
    parser.add_argument("--hours", type=float, default=2.0, help="Token lifetime (default 2).")
    parser.add_argument("--out", type=Path, default=Path(__file__).with_name("tokens.json"))
    args = parser.parse_args()

    secret = os.environ.get("CK_JWT_SECRET") or os.environ.get("JWT_SECRET")
    if not secret:
        print("Set CK_JWT_SECRET to the secret of the stack under test.", file=sys.stderr)
        return 1

    now = int(time.time())
    tokens = []
    for i in range(args.users):
        claims = {
            "sub": str(uuid.uuid5(uuid.NAMESPACE_URL, f"ck-loadtest-{i}")),
            "email": f"loadtest-{i}@example.invalid",
            "aud": "authenticated",
            "role": "authenticated",
            "iat": now,
            "exp": now + int(args.hours * 3600),
            "app_metadata": {"tier": "member"},
        }
        tokens.append(jwt.encode(claims, secret, algorithm="HS256"))

    args.out.touch(mode=0o600)
    args.out.chmod(0o600)  # touch() keeps the mode of a file that already exists
    args.out.write_text(json.dumps(tokens))
    print(f"Wrote {len(tokens)} tokens to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
