# Frontend parity harness (old SvelteKit vs new Next.js)

Runs both frontends side by side against the same API and compares them route by route,
then runs the critical flows. Playwright (chromium only) lives in this directory's own
`package.json`; `web/frontend` dependencies are untouched.

## What it captures (per route, anonymous and as a platform admin)

HTTP status, final path after redirects, page title, visible h1-h3 headings, text landmarks
(nav links, buttons, labels, placeholders, table headers), the set of `/api` requests made on
load (method + path), console and page errors, and a full-page screenshot. Screenshots are
compared with `pixelmatch` (per-pixel tolerance 0.1; a route is "visually equal" up to 3%
differing pixels). Differences are reported, not failed. Third-party hosts (fonts, analytics,
Turnstile) are stubbed so both apps load identically.

Verdicts: `match`, `minor-diff`, `diff` (needs triage), `expected-diff` (auth pages follow the
auth v2 contract, `/admin/users` is now a user overview), `error`.

## Run

1. API: any running CorridorKey API with auth enabled (default `http://127.0.0.1:3000`).
   Create two accounts whose email starts with `parity-` (an admin and a member), for example
   with `deploy/create-admin.sh parity-admin@example.com <password>` or the GoTrue admin API
   (`app_metadata.tier = platform_admin` / `member`).
2. Old app (from a clean copy of main, never your working tree):

   ```sh
   git archive main web/frontend --prefix=old/ | tar -x -C /tmp/ck-parity-old
   cd /tmp/ck-parity-old/old/web/frontend && npm ci
   echo "export const ssr = false;" > src/routes/+layout.ts   # old dev server breaks under SSR (localStorage)
   CK_API_PROXY=http://127.0.0.1:3000 npx vite dev --port 5174 --host 127.0.0.1
   ```
3. New app (production standalone mode):

   ```sh
   cd web/frontend && npm ci && npx next build
   NODE_ENV=production PORT=5173 HOSTNAME=127.0.0.1 node .next/standalone/server.js
   ```
   Standalone Next.js serves pages only; put `deploy/Caddyfile` (or another
   proxy) in front to route `/api`, `/ws`, `/_next/static`, and `public/`.
4. Harness:

   ```sh
   cd tests/e2e/frontend_parity
   npm ci && npx playwright install chromium
   npm run all          # parity.mjs then flows.mjs
   ```

Reports land in `$PARITY_OUT` (default `~/.local/state/ck-orch/parity/`): `parity.md`,
`parity.json`, `flows.md`, `flows.json`, plus `screenshots/`, `diffs/`, `flow-shots/`.

## Configuration (env)

`PARITY_OLD_URL`, `PARITY_NEW_URL`, `PARITY_API_URL`, `PARITY_OUT`, `PARITY_ADMIN_EMAIL`,
`PARITY_USER_EMAIL`, `PARITY_PASSWORD`, `PARITY_PIXEL_TOLERANCE`, `PARITY_VISUAL_OK`.

The parity run needs at least one clip in the admin account to cover `/clips/<name>`
(upload a tiny frames zip to `/api/upload/frames?name=parity-clip`); otherwise it records the
not-found state. The signup flows create `parity-` accounts; nothing is deleted.

## Flows (`flows.mjs`)

login (success, bad password), email-not-confirmed and banned (mocked API responses, since the
stack may not return the v2 codes; N/A on the old app), signup with and without invite, clips
list to clip detail, jobs, nodes, node setup, orgs, admin dashboard/users/audit/system, and
member blocked from admin.
