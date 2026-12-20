# End-to-end auth checks

`auth_e2e.py` is a standalone script (not a pytest test; the filename has no
`test_` prefix so pytest never collects it). It exits non-zero if any check
fails, printing `PASS`/`FAIL` with detail per check.

## What it checks

Against a running dev stack with auth enabled:

- `create-admin.sh` bootstraps a platform admin; the admin can log in, `/api/auth/me`
  reports tier `platform_admin`, and the admin API is reachable (and anonymous
  requests to it are rejected). The refresh-token flow works.
- Open registration (`/api/auth/register`) creates a confirmed user who can log in
  immediately with tier `pending` and a queue position >= 1.
- Wrong password and unknown email both return an identical generic 401 (no user
  enumeration).
- Admin approval flow: after `/api/admin/users/{id}/approve`, a *fresh* login
  response carries `user.app_metadata.tier == "member"` and the approved user can
  use `/api/jobs`.
- Rejected users are blocked: after `/api/admin/users/{id}/reject`, `/api/jobs` with
  the user's old token returns 403 and the body mentions "rejected".
- Invite generation + signup returns a GoTrue UUID as `user_id`, and the invite
  user can log in immediately.
- `POST /api/auth/invite/consume` is deprecated (401 without auth / 410 with auth).
- `forgot-password` returns 200 when SMTP is configured, 503 when not (the script
  reads `SMTP_HOST` from the deploy directory's `.env`).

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
