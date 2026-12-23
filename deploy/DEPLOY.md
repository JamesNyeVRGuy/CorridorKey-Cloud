# CorridorKey Cloud Deployment Guide

Email confirmation is **on by default in production** (`docker-compose.web.yml`)
and off in the dev and reload stacks. With it on, new accounts stay `pending`
until the user opens the emailed link (`/auth/confirm`). It requires
`SMTP_HOST` and `SMTP_ADMIN_EMAIL`: the API refuses to start without them.
Set `CK_REQUIRE_EMAIL_CONFIRMATION=false` in `.env` to let sign-ups log in
immediately (for example on a private instance without mail).

## Quick Start

```bash
cd deploy

# 1. Create your .env from the example
cp .env.example .env

# 2. Generate secrets (omit --update-env to preview yes before updating)
sh scripts/generate-keys.sh --update-env

# 3. Set CK_AUTH_ENABLED=true in .env

# 4. Start the stack (creates Projects/ and weights/ as you, then builds and starts)
./dev-up.sh
#    or manually: mkdir -p Projects weights/corridorkey weights/gvm weights/videomama && \
#    docker compose -f docker-compose.dev.yml --env-file .env up -d --build

# 5. Create the first admin user
./create-admin.sh admin@example.com
```

## Environment Configuration

Everything lives in a single `.env` file. Key rules:

- **No quotes** around values: `JWT_SECRET=abc123` not `JWT_SECRET="abc123"`
- **No trailing spaces** after values
- **Unix line endings** (LF). Windows editors may save as CRLF which breaks env var parsing.
  Check with: `file .env` — should say "ASCII text", not "ASCII text, with CRLF line terminators"
  Fix with: `dos2unix .env` or `sed -i 's/\r$//' .env`
- **Three secrets must match**: `JWT_SECRET`, `CK_JWT_SECRET`, and `GOTRUE_JWT_SECRET` must all be the same value. GoTrue signs JWTs with it, CorridorKey validates with it.

### Required Variables (for auth mode)

| Variable                 | Description                                                     |
| ------------------------ | --------------------------------------------------------------- |
| `POSTGRES_PASSWORD`      | Database password (all Supabase services use this)              |
| `JWT_SECRET`             | JWT signing secret (shared between GoTrue and CK)               |
| `CK_JWT_SECRET`          | Same as JWT_SECRET (CK reads this name)                         |
| `CK_AUTH_ENABLED`        | `true` to enable login/auth                                     |
| `CK_GOTRUE_INTERNAL_URL` | `http://supabase-auth:9999` (Docker internal)                   |
| `CK_DATABASE_URL`        | `postgresql://supabase_admin:<pw>@supabase-db:5432/corridorkey` |
| `CK_MIGRATION_URL`       | `postgresql://supabase_admin:<pw>@supabase-db:5432/corridorkey` |
| `SERVICE_ROLE_KEY`       | Supabase admin API key (for create-admin.sh)                    |

### Optional Variables

| Variable             | Default | Description                                |
| -------------------- | ------- | ------------------------------------------ |
| `CK_METRICS_ENABLED` | `false` | Enable Prometheus /metrics endpoint        |
| `CK_LOG_FORMAT`      | `text`  | `json` for Loki/structured logging         |
| `CK_DOCS_PUBLIC`     | auto    | `true`/`false` to override API docs access |
| `CK_STORAGE_BACKEND` | `local` | `s3` for S3-compatible storage             |
| `CK_WEIGHTS_DIR`     | `./weights` | Host directory for CorridorKey 2.0 model weights |
| `CK_VMS_DIR`         | `./vfms` | Host directory for C-RADIO, MoGe, and RVM foundation models |
| `CK_PREVIEW_CACHE_TTL_DAYS` | `7` | Evict unused preview caches after N days (`<=0` disables) |
| `CK_PREVIEW_CACHE_MAX_GB` | `20` | Cap preview cache + MP4 size in GiB (`<=0` disables) |

The web proxy uses `CK_API_PROXY_TIMEOUT_MS` and `CK_PROXY_TIMEOUT_MS` as
upstream inactivity limits. `CK_REQUEST_TIMEOUT_MS` controls Node's incoming
request body deadline and defaults to `0` (disabled) so slow large uploads can
finish; set a positive millisecond value to enforce a total body deadline.
`CK_HEADERS_TIMEOUT_MS` defaults to `60000` milliseconds and limits receipt of
request headers. These options are passed to Node's HTTP server. Both timeout
variables must be non-negative integers; an invalid value logs a warning and
falls back to the default instead of stopping the server. `CK_HEADERS_TIMEOUT_MS`
must not exceed a positive `CK_REQUEST_TIMEOUT_MS` (Node requires
`headersTimeout <= requestTimeout`); if it does, the server logs a warning and
clamps `headersTimeout` down to `CK_REQUEST_TIMEOUT_MS`.

### Trusted proxies

`CK_TRUSTED_PROXIES` lists the addresses and CIDRs allowed to supply the
`X-Forwarded-For`/`X-Forwarded-Proto` headers to the web server. The web
server also accepts `X-Forwarded-Host` only from these peers; direct requests
use `CK_PUBLIC_URL` (defaulting to `SITE_URL`) for node setup links. Requests
from any other source have forwarded address and scheme headers overwritten from the
socket address, so clients cannot spoof the address the API uses for rate
limits, org IP allowlists and audit logs. The default (`127.0.0.1,::1`)
trusts only loopback, which is correct when the port is reached directly.
Entries are exact IPv4 or IPv6 addresses, or IPv4 CIDRs; IPv6 entries match
exact addresses only (IPv6 CIDR matching is not supported).

`./prod-up.sh --with-tls` publishes the web port as `127.0.0.1:${CK_PORT}`;
the `docker-compose.caddy.yml` overlay overrides `CK_TRUSTED_PROXIES` inside
the web container with `127.0.0.1,::1,<CK_CADDY_IP>` (default `10.213.250.2`;
override with `CK_CADDY_IP`). Caddy attaches to the fixed `ck-edge` address on
the `10.213.250.0/24` subnet (override with `CK_EDGE_SUBNET` if it clashes),
so only Caddy can reach that address and the docker-proxy gateway stays
untrusted.

The split Compose file connects only the web and API services to an isolated
`api-proxy` network. The web service uses fixed address `CK_API_WEB_IP`
(default `10.213.249.2`), and Uvicorn's `FORWARDED_ALLOW_IPS` defaults to
that single address. Other services on the shared default network cannot
present themselves as the web proxy. If you change `CK_API_WEB_IP`, set
`FORWARDED_ALLOW_IPS` to the same address. The internal API alias is
`corridorkey-api-proxy`.

If you run your own reverse proxy on the host instead of Caddy, bind the web
port to `127.0.0.1` and trust the proxy's source address — usually the
Docker bridge gateway:

```sh
docker network inspect <project>_default -f '{{(index .IPAM.Config 0).Gateway}}'
```

Org IP allowlists and audit IPs are only reliable in this configuration:
behind a trusted proxy the API sees the real client address, while a spoofed
`X-Forwarded-For` from outside the trusted range is dropped.

## Model Weights (CorridorKey 2.0)

Cloud inference processes each clip as one whole sequence. The v2 engine
ignores `frame_range`, so inference and pipeline jobs using v2 are unsharded
and use one GPU per clip. A batch of different clips can still use multiple
GPUs or nodes; a single v2 clip cannot be split across them safely.

CorridorKey 2.0 weights are stored in two directories:

```
weights/
  corridorkey_v2.safetensors      main keying model
  foundation_stats.safetensors    C-RADIO/MoGe normalization stats
vfms/
  rvm/pretrain_rvm_small16_256_204031069.npz
  moge/model.pt                   MoGe-2 depth/normal features
  cradio/C-RADIOv4-SO400M         C-RADIO foundation features
```

Populate them from the repo root:

```bash
python scripts/download_weights.py
```

Downloads come from HuggingFace (`nikopueringer/CorridorKey2.0`,
`nvidia/C-RADIOv4-SO400M`, `Ruicheng/moge-2-vitb-normal`) and the
representations4d checkpoint storage. Point `CK_WEIGHTS_DIR` / `CK_VMS_DIR`
at these directories (compose defaults: `./weights` and `./vfms`, relative
to `deploy/`).

After the node image/code update rolls out, upgraded nodes sync these v2
weights automatically on first start and then run every inference and pipeline
job with CorridorKey 2.0. Keep the `weights/` and `vfms/` mounts or named
volumes persistent. Once every node has completed rollout and verified its v2
weights, the old v1 checkpoint and GVM/VideoMaMa volumes can be deleted.

- **Nodes do not bundle the download script.** The node image intentionally
  omits `scripts/download_weights.py`; the node agent fetches weights at
  startup — HuggingFace first, falling back to the main server over the LAN
  (`web/node/weight_sync.py`). Nodes therefore need outbound internet access
  or LAN reachability to the main server.
- **Loading is offline-first.** The bundled snapshot loader is the primary
  path, with an offline HuggingFace fallback that reads the HF cache
  (`HF_HOME=/app/.cache/huggingface` in the container).
- **Read-only nodes.** The hardened node image runs with `read_only: true`,
  so the HF cache must be a volume — the compose files already mount one.
- **First run.** The first clip after startup pays for loading the model and
  foundation checkpoints; the model then stays resident, so later clips skip
  the load.

## GPU Memory Planning

The cloud worker picks the largest Hann window that fits the free VRAM per
clip (`select_vram_profile`, margin ×1.1 + 0.3 GB), preferring larger
low-VRAM windows over smaller normal ones. Measured peaks (GiB), inputs
padded to multiples of 128:

Normal mode, by Hann chunk size:

| Resolution          | 8 frames | 24 frames | 48 frames | 80 frames |
| ------------------- | -------- | --------- | --------- | --------- |
| 1280×720 (0.98 MP)  | 6.19     | 7.52      | 9.77      | 12.89     |
| 1920×1080 (2.21 MP) | 7.50     | 11.33     | 18.66     | 24.89     |
| 2560×1440 (3.93 MP) | 9.06     | 14.78     | 23.92     | 33.19     |
| 3840×2160 (8.36 MP) | 13.94    | 25.96     | 45.15     | 70.45     |

Low-VRAM mode (exact), by Hann chunk size:

| Resolution          | 1 frame | 2 frames | 4 frames | 8 frames | 24 frames | 48 frames | 80 frames |
| ------------------- | ------- | -------- | -------- | -------- | --------- | --------- | --------- |
| 1280×720 (0.98 MP)  | 2.71    | 2.78     | 2.94     | 3.25     | 4.54      | 6.57      | 9.50      |
| 1920×1080 (2.21 MP) | 2.80    | 2.97     | 3.35     | 4.12     | 7.69      | 13.20     | 20.56     |
| 2560×1440 (3.93 MP) | 2.92    | 3.23     | 3.85     | 5.09     | 10.09     | 17.57     | 27.75     |
| 3840×2160 (8.36 MP) | 3.25    | 3.92     | 5.28     | 8.38     | 20.78     | 39.66     | 64.65     |

The budget is the GPU's free memory at clip start plus what the process
already holds (the loaded model counts). A 16 GB card can run 4K at a Hann
chunk of 8 frames in normal mode (13.94 × 1.1 + 0.3 ≈ 15.6 GB); larger
windows fall back to smaller chunks or low-VRAM mode. The selection is
logged per clip ("Auto VRAM: ...") — no operator action is required.


## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│ Docker Network                                                   │
│                                                                   │
│ ┌─────────────┐  ┌──────────────┐  ┌────────────┐  ┌──────────┐ │
│ │ supabase-db │  │ supabase-auth│  │corridorkey │  │corridorkey│ │
│ │ (Postgres)  │←─│   (GoTrue)   │←─│    -api    │←─│    -web   │ │
│ │   :5432     │  │    :9999     │  │  FastAPI   │  │  Next.js  │ │
│ │             │  │              │  │   :3000    │  │   :5173   │ │
│ └─────────────┘  └──────────────┘  └────────────┘  └─────┬────┘ │
└──────────────────────────────────────────────────────────┼───────┘
                                                           │
                                          Host port 3000
                                          (or via Caddy)
```

- **supabase-db**: Postgres 15 with Supabase extensions. Stores auth users and CK app state.
- **supabase-auth**: GoTrue — handles login, signup, JWT issuance.
- **corridorkey-web**: Next.js server on port 5173, published as host port 3000 by default. It serves the UI and proxies `/api` and `/ws` to the API service.
- **corridorkey-api**: FastAPI + uvicorn on the private Docker network at port 3000. This service owns GPU access, Projects and model-weight mounts, and API environment settings.

The split keeps the existing browser and render-node URLs on port 3000. The Next.js container does not request a GPU; only the API container does. `web/Dockerfile.web` builds the Next.js production server and `web/Dockerfile.api` builds FastAPI.

## Docker Compose Files

| File                               | Purpose                                        |
| ---------------------------------- | ---------------------------------------------- |
| `docker-compose.dev.yml`           | Full stack: CK + Supabase (builds from source) |
| `docker-compose.web.yml`           | Split Next.js web and FastAPI API services; API mounts v2 `weights/`, `vfms/`, and HF cache |
| `docker-compose.node.yml`          | Render farm node agent with persistent v2 weights, foundation models, and HF cache |
| `docker-compose.node-hardened.yml` | Hardened node (read-only, dropped caps)        |
| `docker-compose.monitoring.yml`    | Prometheus + Grafana + Loki                    |
| `docker-compose.caddy.yml`         | TLS/HTTPS via Caddy                            |
| `docker-compose.supabase.yml`      | Supabase stack only (no CK)                    |

Compose files are **composable**:

```bash
# Dev + monitoring
docker compose -f docker-compose.dev.yml -f docker-compose.monitoring.yml --env-file .env up -d

# Production: pre-built image + Caddy HTTPS (web bound to loopback behind Caddy)
CK_BIND_ADDR=127.0.0.1 docker compose -f docker-compose.supabase.yml -f docker-compose.web.yml \
  -f docker-compose.caddy.yml --env-file .env up -d
```

## Upgrading from the single-service layout

CI now publishes `corridorkey-web` as the Next.js-only image, so pulling `:latest` or `:cloud` on an old single-service compose file starts a container that listens on port 5173 with no FastAPI behind it. Upgrade a pre-split host like this:

1. Back up: `deploy/backup.sh` and `deploy/backup-db.sh`.
2. Replace the old compose file with the current `deploy/docker-compose.web.yml`, or merge it into yours: move every `CK_*`/DB/SMTP/S3 env var, the Projects and weights volumes, and the GPU reservation from the old `corridorkey-web` service to a new `corridorkey-api` service.
3. Add `CK_API_PROXY`, `CK_TRUSTED_PROXIES` and the timeout vars to `.env` from `deploy/.env.example`. Remove any old broad `FORWARDED_ALLOW_IPS` value such as `172.16.0.0/12`; the split Compose default trusts only the fixed web address on the isolated API proxy network. Hosts that already set a wide `CK_TRUSTED_PROXIES` range keep it unless they use the Caddy overlay, which overrides it with the fixed Caddy address.
4. Pull both images: `docker compose -f docker-compose.supabase.yml -f docker-compose.web.yml --env-file .env pull`.
5. `docker compose -f docker-compose.supabase.yml -f docker-compose.web.yml --env-file .env up -d --remove-orphans`.
6. Verify: `curl -fsS http://localhost:${CK_PORT:-3000}/api/health` and log in.

Unchanged: browser and render-node URLs (host port 3000), the Projects data and the database. To roll back, pin both services to the previous image digest/tag and restore the old compose file.

## First-Time Setup

### 1. Generate Supabase API Keys

You need ANON_KEY and SERVICE_ROLE_KEY. Generate them using the JWT_SECRET:

```bash
# Using the Supabase key generator:
# https://supabase.com/docs/guides/self-hosting#api-keys

# Or manually with jwt-cli:
# ANON_KEY: role=anon
# SERVICE_ROLE_KEY: role=service_role
```

### 2. Create Admin User

After the stack is up:

```bash
./create-admin.sh
```

This creates the first `platform_admin` user via GoTrue's admin API, bypassing GoTrue's disabled public signup.

### 3. Invite Users

1. Log in as admin at `http://localhost:3000/login`
2. Go to Admin → Users → Generate Invite Link
3. Share the link with your team
4. Approve users in the Admin → Users → Pending section

## Cloudflare Cache Rules

The frontend sets its own `Cache-Control` headers in
`web/frontend/next.config.ts`: build output under `/_next/static/*` gets
`public, max-age=31536000, immutable`, brand assets
(`/Corridor_Digital_Logo.svg`, `/favicon.svg`, `/og-image.png`) get one day
plus `stale-while-revalidate`, and public HTML pages (`/`, `/login`,
`/signup`, `/pending`, `/status`, `/auth/confirm`, `/terms`, `/privacy`) are
forced to revalidate. Cloudflare's default caching respects origin headers,
but configure the following Cache Rules on the primary (proxied) zone to
make that explicit and to protect the API.

### Rules

1. **Bypass `/api/*`** (highest priority) — action **Bypass**, condition:
   URI Path starts with `/api/`. Every `/api` response must reach the origin.
   See "Why the API must bypass" below.
2. **`/_next/static/*`** — leave to Cloudflare's default caching. The origin
   sends `public, max-age=31536000, immutable` for these content-addressed
   files. Do not add an "Override origin" TTL that shortens it, and do not
   add a custom cache key that ignores the query string.
3. **Brand assets** — `/Corridor_Digital_Logo.svg`, `/favicon.svg`, and
   `/og-image.png` get `public, max-age=86400, stale-while-revalidate=604800`
   from `next.config.ts`. Default caching respects this; if you extend the
   edge TTL with a page rule, keep it modest — the origin header bounds
   staleness to one week.

### Why the API must bypass

- Every `/api` response is per-user. Authenticated responses are sent with
  `Cache-Control: private` and must never be stored on a shared cache.
  Bypassing `/api/*` at the edge guarantees this even if an origin header is
  wrong or changes later.
- Previews and downloads (`/api/preview/*`) authenticate with the `ck_media`
  cookie: a short-lived (15 minutes by default, `CK_MEDIA_COOKIE_TTL_SECONDS`),
  HttpOnly, `SameSite=Lax` token scoped to `Path=/api/preview`, issued by
  `POST /api/auth/media-cookie`. The URL itself carries no credential, so a
  cache that keys only on the URL would serve one user's clip to anyone who
  requests the same path, including users in other orgs. Never enable
  **Cache Everything** on `/api/preview/*`, and never strip cookies or ignore
  the query string on any `/api` rule.
- WebSocket handshakes (`/ws`) still carry the session token in the `token`
  query parameter, because browsers cannot set headers on a WebSocket
  upgrade. WebSockets are never cached, but the URL appears in logs (below).

### Redact `token` from logs

The `/ws` handshake carries the session token in the `token` query parameter,
so Cloudflare edge logs, Caddy access logs and backend logs can contain
credentials. Preview and download URLs no longer do (they use the `ck_media`
cookie), but older log files from before the cookie change may. When
reviewing, sharing or archiving logs:

- Scrub `token=` values (replace with `***`) before pasting logs anywhere
  outside the ops team.
- Cloudflare edge log exports include the full query string by default;
  filter or redact `token` parameters before storing exports. Do not log the
  `Cookie` request header.
- Treat backend logs as secret-bearing. If a token value appears in a log
  that leaves your control, treat it as compromised.

## Split-Host File Transfers (Cloudflare Bypass)

Cloudflare's free plan caps request bodies at 100 MB, which is lower than
a typical clip. The deploy supports routing `/api/upload/*` and
`/api/preview/*` through a dedicated hostname that is excluded from the
proxied CDN (DNS-only, or a separate origin rule), while keeping the main
WebUI behind Cloudflare.

### When to enable

Enable this if you (a) front the main site with Cloudflare or any CDN that
imposes a request body cap, and (b) expect uploads or downloads larger than
that cap. If you serve everything from one origin with no CDN cap, leave
`CKWEB_FILE_BASE` unset — the frontend and backend both fall back to
same-origin.

### Configuration

1. Pick a hostname (example: `files.corridorkey.cloud`) and create a DNS
   record for it pointing at the same server. In Cloudflare, set this
   record to **DNS only** (gray cloud) so the upload bypasses the proxy.
2. Set `CKWEB_FILE_BASE` in `deploy/.env`:
   ```
   CKWEB_FILE_BASE=files.corridorkey.cloud
   ```
   Use the hostname only, with no scheme and no trailing slash. The
   frontend defaults to `https://` if no scheme is present.
3. Rebuild the web image. Compose passes `CKWEB_FILE_BASE` as the
   `NEXT_PUBLIC_CKWEB_FILE_BASE` build argument, which Next.js bakes into the
   frontend at `npm run build` time. Rebuild whenever you change
   `CKWEB_FILE_BASE`.
   Pulling `ghcr.io/jamesnyevrguy/corridorkey-web:latest` gets an image
   that was built with the CI default (`files.corridorkey.cloud`); any
   other hostname requires a local build.
4. Restart the Caddy container. The provided `Caddyfile` adds a second
   vhost for `{$CKWEB_FILE_BASE}` that only proxies `/api/upload/*` and
   `/api/preview/*` to the backend and 404s on every other path.

### Behavior after enabling

- The Next.js frontend issues uploads and preview/download requests directly to the
  file host (cross-origin). The main page still loads from the primary
  host.
- CORS is handled automatically at startup: the file origin is appended
  to `allow_origins` so preflights succeed without extra config.
- Authentication travels as a Bearer token in the `Authorization` header
  (uploads) or as a query-string `token=` (preview URLs). No cookies
  means no SameSite interactions with the split origin.

### WAF / bot-rule caveat

WAF rules, bot-fight mode, and any custom page rules configured on the
primary Cloudflare zone do **not** apply to the file host, because the
file host bypasses the proxy. If you rely on Cloudflare for abuse
protection, configure equivalent rules on the file zone or protect the
upstream directly (fail2ban, application-layer rate limits, etc.).

### Tuning upload size

Two env vars control upload behavior on the backend:

- `CK_MAX_UPLOAD_MB` — hard cap per upload. Default 10240 (10 GB).
- `CK_CHUNK_SIZE_MB` — streaming read chunk size. Default 10. Larger
  values use more memory per in-flight request.

Both are forwarded into the `corridorkey-api` container by
`docker-compose.web.yml` and read at import time by
`web/api/routes/upload.py`.

## Custom Domain and CORS

`CK_SITE_URL` drives most of the "what is my site's URL" logic (password
reset links, invite emails, OAuth redirects). Set it once in `.env`:

```
CK_SITE_URL=https://vfx.mystudio.com
```

The CORS origin list is derived from `CK_SITE_URL` automatically, plus
`http://localhost:3000` and `http://127.0.0.1:3000` for local dev. If you
need a different allow-list, set `CK_CORS_ORIGINS` explicitly as a
comma-separated list; it overrides the derived default. The
`CKWEB_FILE_BASE` value is always appended if set.

## Docker Swarm Deployment

Swarm deployments run the same two services as `docker-compose.web.yml`:
`corridorkey-api` (GPU) and `corridorkey-web` (port 3000 to web port 5173).
For v2, the API service also needs persistent mounts for `/app/weights` and `/app/vfms`, plus a writable HF cache volume mounted at `/app/.cache/huggingface` with `HF_HOME=/app/.cache/huggingface`. See **Model Weights (CorridorKey 2.0)** above for required files and startup behavior.

The `prod-up.sh` and `prod-down.sh` scripts use `docker compose`, not Swarm.
Swarm uses `docker stack deploy` which handles env vars, volumes, and
networking differently. This section covers the gotchas.

### Deploying to Swarm

```bash
# 1. Prepare compose for Swarm
#    Swarm doesn't support --env-file on docker stack deploy.
#    Add env_file: to each service in your compose file instead.

# 2. Pull images first (Swarm doesn't auto-pull)
docker pull supabase/postgres:15.6.1.143
docker pull supabase/gotrue:v2.170.0
docker pull ghcr.io/jamesnyevrguy/corridorkey-web:cloud
docker pull ghcr.io/jamesnyevrguy/corridorkey-api:cloud

# 3. Deploy
docker stack deploy -c docker-compose.dev.yml corridorkey
```

### Swarm Compose Modifications

You'll need to modify the compose files for Swarm compatibility.
Key changes:

#### 1. Use `env_file:` instead of `--env-file`

`--env-file` on the CLI does variable **substitution** in the compose
file at parse time. `env_file:` inside a service loads variables
**directly into the container** at runtime. Swarm needs the latter:

```yaml
services:
  corridorkey-web:
    env_file:
      - .env # loads ALL vars into container
    environment:
      CK_CLIPS_DIR: /app/Projects # overrides/additions
```

#### 2. Use mapping format for `environment:`

```yaml
# ✅ Works in Swarm — mapping format
environment:
  CK_AUTH_ENABLED: ${CK_AUTH_ENABLED}
  GOTRUE_JWT_SECRET: ${JWT_SECRET}

# ❌ Can break in Swarm — list format with defaults
environment:
  - CK_AUTH_ENABLED=${CK_AUTH_ENABLED:-false}
  - GOTRUE_JWT_SECRET=${JWT_SECRET:?Set JWT_SECRET}
```

The list format with `:-` defaults and `:?` error syntax doesn't
always work in Swarm's variable substitution.

#### 3. Remove `build:` directives

Swarm doesn't build images — it only pulls. Replace `build:` with
`image:` pointing to a pre-built image:

```yaml
# ❌ Swarm can't build
build:
  context: ..
  dockerfile: web/Dockerfile.web

# ✅ Use pre-built image
image: ghcr.io/jamesnyevrguy/corridorkey-web:cloud
```

Build and push the image separately:

```bash
docker build -t ghcr.io/jamesnyevrguy/corridorkey-web:cloud -f web/Dockerfile.web .
docker push ghcr.io/jamesnyevrguy/corridorkey-web:cloud
```

#### 4. Remove `depends_on:` with `condition:`

Swarm ignores `depends_on` conditions. Services start in parallel.
Use healthchecks and restart policies instead — services will retry
until dependencies are ready.

### Database Volumes in Swarm

**Use local volumes for Postgres, not NFS.** Databases on NFS have
fsync issues, stale file handles, and lock contention that cause
init scripts to fail or data corruption.

```yaml
volumes:
  supabase-db-data:
    driver: local # local disk, NOT NFS
```

NFS is fine for project files (`CK_PROJECTS_DIR`) and model weights.

**Swarm volumes survive `docker stack rm`.** To truly reset the DB:

```bash
docker stack rm corridorkey
sleep 10                          # wait for containers to die
docker volume ls | grep db        # find the volume
docker volume rm corridorkey_supabase-db-data
docker stack deploy ...           # redeploy — init scripts will run
```

The `sleep` matters — if the Postgres container hasn't fully stopped,
it recreates the data directory before your `rm` takes effect.

**Init scripts only run on a fresh volume.** If you see
`PostgreSQL Database directory appears to contain a database; Skipping initialization`,
the volume has stale data. Nuke it.

### Troubleshooting: Role Passwords Not Set

If GoTrue fails with `password authentication failed for supabase_auth_admin`,
the `POSTGRES_PASSWORD` env var didn't reach the DB container during init.
This is common in Swarm because env delivery is less predictable.

**Quick fix** — set passwords manually after init:

```bash
docker exec $(docker ps -q -f name=supabase-db) \
  psql -U supabase_admin -d corridorkey -c "
    ALTER ROLE supabase_auth_admin WITH PASSWORD 'YOUR_POSTGRES_PASSWORD';
    ALTER ROLE authenticator WITH PASSWORD 'YOUR_POSTGRES_PASSWORD';
  "
```

Then restart GoTrue:

```bash
docker service update --force corridorkey_supabase-auth
```

**Permanent fix** — ensure `POSTGRES_PASSWORD` is in `env_file:` for
the `supabase-db` service, not just in the `environment:` mapping.

### Troubleshooting: Images Not Found After Prune

`docker system prune` removes unused images. Swarm's `docker stack deploy`
doesn't auto-pull — it expects images to be local. After a prune:

```bash
# Re-pull all images before redeploying
docker pull supabase/postgres:15.6.1.143
docker pull supabase/gotrue:v2.170.0
docker pull postgrest/postgrest:v12.2.3
docker pull ghcr.io/jamesnyevrguy/corridorkey-web:cloud
docker pull ghcr.io/jamesnyevrguy/corridorkey-api:cloud
```

### Example: Minimal Swarm-Compatible Compose

```yaml
# docker-compose.swarm.yml — adapted for docker stack deploy
version: "3.8"

services:
  supabase-db:
    image: supabase/postgres:15.6.1.143
    env_file: [.env]
    environment:
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: corridorkey
    volumes:
      - supabase-db-data:/var/lib/postgresql/data
      - ./init-roles.sql:/docker-entrypoint-initdb.d/00-init-roles.sql:ro
      - ./init-db.sql:/docker-entrypoint-initdb.d/99-corridorkey.sql:ro
    deploy:
      restart_policy:
        condition: any

  supabase-auth:
    image: supabase/gotrue:v2.170.0
    env_file: [.env]
    environment:
      GOTRUE_API_HOST: "0.0.0.0"
      GOTRUE_API_PORT: "9999"
      GOTRUE_DB_DRIVER: postgres
      GOTRUE_DB_DATABASE_URL: postgres://supabase_auth_admin:${POSTGRES_PASSWORD}@supabase-db:5432/corridorkey
      GOTRUE_JWT_SECRET: ${JWT_SECRET}
      GOTRUE_JWT_AUD: authenticated
      GOTRUE_JWT_DEFAULT_GROUP_NAME: authenticated
      GOTRUE_DISABLE_SIGNUP: "true"
      GOTRUE_MAILER_AUTOCONFIRM: "false"
      GOTRUE_SITE_URL: ${SITE_URL:-http://localhost:3000}
    deploy:
      restart_policy:
        condition: any

  redis:
    image: redis:7-alpine
    command: redis-server --appendonly yes --appendfsync everysec --maxmemory-policy noeviction
    volumes:
      - redis-data:/data
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 10s
      timeout: 3s
      retries: 3
    deploy:
      restart_policy:
        condition: any

  corridorkey-api:
    image: ghcr.io/jamesnyevrguy/corridorkey-api:cloud
    env_file: [.env]
    environment:
      OPENCV_IO_ENABLE_OPENEXR: "1"
      CK_CLIPS_DIR: /app/Projects
      CK_GOTRUE_INTERNAL_URL: http://supabase-auth:9999
      CK_DATABASE_URL: postgresql://postgres:${POSTGRES_PASSWORD}@supabase-db:5432/corridorkey
      CK_MIGRATION_URL: postgresql://supabase_admin:${POSTGRES_PASSWORD}@supabase-db:5432/corridorkey
      CK_REDIS_URL: redis://redis:6379/0
      FORWARDED_ALLOW_IPS: 10.31.240.0/24
      CK_PUBLIC_URL: ${CK_PUBLIC_URL:-${SITE_URL:-http://localhost:3000}}
    volumes:
      - projects:/app/Projects
    deploy:
      restart_policy:
        condition: any
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]
    networks:
      default: {}
      api-proxy:
        aliases:
          - corridorkey-api-proxy

  corridorkey-web:
    image: ghcr.io/jamesnyevrguy/corridorkey-web:cloud
    env_file: [.env]
    environment:
      NODE_ENV: production
      PORT: "5173"
      HOST: 0.0.0.0
      CK_API_PROXY: http://corridorkey-api-proxy:3000
      CK_PUBLIC_URL: ${CK_PUBLIC_URL:-${SITE_URL:-http://localhost:3000}}
      CK_TRUSTED_PROXIES: "127.0.0.1,::1"
    ports:
      - "3000:5173"
    networks:
      - default
      - api-proxy
    deploy:
      restart_policy:
        condition: any

volumes:
  supabase-db-data:
    driver: local
  redis-data:
    driver: local
  projects:
networks:
  default:
    driver: overlay
  api-proxy:
    driver: overlay
    internal: true
    ipam:
      config:
        - subnet: 10.31.240.0/24
```

## Monitoring Setup

### With the bundled stack

```bash
docker compose -f docker-compose.dev.yml -f docker-compose.monitoring.yml --env-file .env up -d
```

Set `CK_METRICS_ENABLED=true` in `.env`. Access:

- Grafana: `http://localhost:3001` (admin/admin — change in `.env`)
- Prometheus: `http://localhost:9090`

### With an external Prometheus

Add to your existing `prometheus.yml`:

```yaml
- job_name: corridorkey
  metrics_path: /metrics
  scrape_interval: 15s
  static_configs:
    - targets: ["YOUR_CK_IP:3000"]
```

Import dashboards from `deploy/monitoring/grafana/dashboards/` into your Grafana.

## Common Issues

| Symptom                                  | Cause                                    | Fix                                                        |
| ---------------------------------------- | ---------------------------------------- | ---------------------------------------------------------- |
| 404 on `/login`                          | `CK_AUTH_ENABLED` not reaching container | Check for CRLF line endings in `.env`. Run `dos2unix .env` |
| `auth_enabled: false` but env is set     | Trailing `\r` in env value               | Same: `dos2unix .env`                                      |
| GoTrue: `password authentication failed` | DB volume has stale data                 | Nuke volume and redeploy                                   |
| GoTrue: `role does not exist`            | Not using `supabase/postgres` image      | Must use `supabase/postgres:15.6.1.143`, not `postgres:15` |
| `Skipping initialization`                | Volume already exists                    | `docker volume rm <volume>`                                |
| `no such image` after prune              | Swarm doesn't auto-pull                  | `docker pull <image>` before deploy                        |
| `missing runtime asset(s)` at inference  | v2 weights or foundation models are missing | Populate `weights/` and `vfms/` with `python scripts/download_weights.py`; check `CK_WEIGHTS_DIR` and `CK_VMS_DIR` |
| Node stuck fetching weights at startup   | No HuggingFace access or LAN route to main server | Allow outbound access or point `CK_MAIN_URL` at the main server |
