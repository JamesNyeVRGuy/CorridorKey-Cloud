# End-to-end auth checks

`auth_e2e.py` is a standalone script (not a pytest test; the filename has no
`test_` prefix so pytest never collects it). It exits non-zero if any check
fails, printing `PASS`/`FAIL` with detail per check.

## What it checks

Against a running dev stack with auth enabled:

- `create-admin.sh` bootstraps a platform admin; the admin can log in, `/api/auth/me`
  reports tier `platform_admin`, and the admin API is reachable (and anonymous
  requests to it are rejected). The refresh-token flow works.
- `/api/auth/status` reports `email_confirmation_required`; the rest of the script
  adapts to `CK_REQUIRE_EMAIL_CONFIRMATION` of the running stack.
- Open signup (`/api/auth/signup`, no invite) returns 201: `confirmation_required`
  when the flag is on, `active` when it is off. Duplicate emails give 409
  `email_taken`, short passwords 400 `weak_password`, and the deprecated
  `/api/auth/register` alias behaves the same.
- With the flag on: login before confirming returns 403 `email_not_confirmed`, the
  user is listed as `pending`, and `resend-confirmation` answers 200 (503 without
  SMTP), also for unknown emails. The script cannot read the mailbox, so it
  confirms the address through the GoTrue admin API, which is what the emailed link
  does. The next login then promotes the user to `member`.
- `POST /api/auth/confirmed` is idempotent for a confirmed user and 401 without a token.
- Wrong password and unknown email both return an identical generic 401 (no user
  enumeration).
- Invite signup stays optional: the token is consumed and the local user id is the
  GoTrue UUID.
- `POST /api/auth/invite/consume` is deprecated (401 without auth / 410 with auth).
- `forgot-password` returns 200 when SMTP is configured, 503 when not (the script
  reads `SMTP_HOST` from the deploy directory's `.env`); `reset-password` rejects an
  invalid token with 401 `invalid_or_expired_link`. `POST /api/auth/verify`
  (redeems the `token_hash` from mail links) rejects bad hashes and unsupported types
  the same way; the happy path needs a real mailbox and is covered by unit tests.

Admin approval and rejection are gone from this flow (see the auth v2 notes: bans
and the user overview are covered by their own tests).

Auth endpoints are rate-limited (10/min per IP by default, set by `CK_AUTH_RATE_LIMIT`). The script's `req`
helper retries on HTTP 429, sleeping for the `Retry-After` header value (default
10 s), up to 6 times.

## Requirements

- A running stack from `deploy/docker-compose.dev.yml` with `CK_AUTH_ENABLED=true`.
- `create-admin.sh` available in the deploy directory.
- Recommended: add `CK_AUTH_RATE_LIMIT=1000` to `deploy/.env` for fast runs. The
  compose files pass it to the web container (default `10` requests/min per IP when
  unset), so recreate that container after changing it (`docker compose ... up -d`).

## Run

```bash
python3 tests/e2e/auth_e2e.py <deploy-dir> [base_url]
# e.g.
python3 tests/e2e/auth_e2e.py deploy
```

`<deploy-dir>` must contain the `.env` and `create-admin.sh` used by the stack;
`base_url` defaults to `http://localhost:3000`.
