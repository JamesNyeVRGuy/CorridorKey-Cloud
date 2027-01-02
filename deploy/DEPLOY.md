# CorridorKey Cloud Deployment Guide

> **Breaking change: Postgres-only storage.** The JSON file storage backend has been removed. Updating an
> existing install **forces a migration**: the API refuses to start while `corridorkey_server_state.json` is
> still in the Projects directory, or without a working `CK_DATABASE_URL`. Migrating is the first step of
> the update; follow [Breaking change: Postgres-only storage](#breaking-change-postgres-only-storage)
> before starting the new version.

> **Breaking change: per-node tokens required.** With `CK_AUTH_ENABLED=true` the server no longer accepts
> the shared `CK_AUTH_TOKEN` from nodes. If any node still uses it, follow
> [Breaking change: per-node tokens required](#breaking-change-per-node-tokens-required) **before** upgrading.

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
#    or manually: mkdir -p Projects weights/corridorkey && \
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

Postgres is required in every mode. Without a working `CK_DATABASE_URL` the API does not start.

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
| `CK_API_REPLICAS`    | `1`     | API replicas you run; above 1 requires `CK_REDIS_URL` or startup fails, and the API stops using its own GPU |
| `CK_SHUTDOWN_DRAIN_SECONDS` | `25` | Time in-flight requests get to finish after SIGTERM |
| `CK_STOP_GRACE_PERIOD` | `45s` | Compose `stop_grace_period` for the API; keep it about 20s above the drain |
| `CK_LOG_FORMAT`      | `text`  | `json` for Loki/structured logging         |
| `CK_DOCS_PUBLIC`     | auto    | `true`/`false` to override API docs access |
| `CK_STORAGE_BACKEND` | `local` | `s3` for S3-compatible storage             |
| `CK_WEIGHTS_DIR`     | `./weights` | Host directory for CorridorKey 2.0 model weights |
| `CK_VMS_DIR`         | `./vfms` | Host directory for C-RADIO, MoGe, and RVM foundation models |
| `CK_PREVIEW_CACHE_TTL_DAYS` | `7` | Evict unused preview caches after N days (`<=0` disables) |
| `CK_PREVIEW_CACHE_MAX_GB` | `20` | Cap preview cache + MP4 size in GiB (`<=0` disables). Platform admins can override this and the TTL at runtime via `PUT /api/admin/preview-cache/settings`. Sweep run history is kept in Postgres (`ck.cache_runs`); if the database is unreachable the jobs still run but are not recorded |

`caddy-edge` streams requests directly to `corridorkey-api` without buffering
request bodies (`flush_interval -1`). Transport timeouts are controlled by Caddy
duration strings:

- `CK_EDGE_DIAL_TIMEOUT` (default `10s`): TCP connect timeout to the API.
- `CK_EDGE_READ_TIMEOUT` (default `0`): read timeout (`0` disables it for large uploads/downloads).
- `CK_EDGE_WRITE_TIMEOUT` (default `0`): write timeout (`0` disables it for large uploads).
- `CK_EDGE_RESPONSE_HEADER_TIMEOUT` (default `0`): wait time for API response headers (`0` disables it).
- `CK_EDGE_STATIC_KEEP_HOURS` (default `48`): hours to keep previous builds' `/_next/static` files in the `edge-static` named volume mounted at `/srv/static/_next/static` on `caddy-edge`. Must be digits only; invalid values log a message and fall back to `48`. On startup, `web/edge-entrypoint.sh` copies `/srv/static-image/_next/static` into `/srv/static/_next/static`, refreshes their modification times, deletes older files from previous builds, and removes empty directories. Nothing is copied or deleted when `CK_EDGE_STATIC=false`. Brand files in `/srv/static` still come directly from the image. If an old edge container runs longer than `CK_EDGE_STATIC_KEEP_HOURS` without restarting, a new container starting on the same volume will remove the old container's files during cleanup.

### Edge-to-API mTLS and trusted proxies

The API no longer trusts forwarded headers by source IP. Instead, `caddy-edge`
and `corridorkey-api` authenticate with mutual TLS (mTLS) over the internal
`api-proxy` network:

- **Edge listener** (`0.0.0.0:${CK_API_TLS_PORT:-3443}`): TLS 1.2+ with
  `ssl.CERT_REQUIRED` against `ca.crt` and an allowlist check on the peer
  certificate CN (`CK_EDGE_CLIENT_CN`, default `caddy-edge`). Only `caddy-edge`
  (holding `edge-client.crt` / `edge-client.key`, `extendedKeyUsage=clientAuth`)
  can complete the handshake. The API's `TrustedEdgeHeadersMiddleware` applies
  `X-Forwarded-For` (rightmost valid IP), `X-Forwarded-Proto`, and
  `X-Forwarded-Host` **only** on this listener, then strips all `X-Forwarded-*`
  headers so downstream code (rate limits, org IP allowlists, audit logs, node
  setup URLs) only reads `request.client.host`, `request.url.scheme`, and
  `request.url.netloc`.
- **Internal listener** (`${CK_API_INTERNAL_BIND:-127.0.0.1}:${CK_API_INTERNAL_PORT:-3001}`):
  plain HTTP for the container healthcheck and Prometheus `/metrics`. Forwarded
  headers arriving here are ignored and stripped. To let Prometheus scrape it
  over the private Docker network, set `CK_API_INTERNAL_BIND=0.0.0.0` and never
  publish port `3001`.
- **Dev escape hatch**: `CK_API_MTLS=off` runs the edge listener over plain
  HTTP, but then **no** forwarded headers are trusted (socket IP only).

#### Generating certificates

`deploy/dev-up.sh`, `deploy/prod-up.sh`, and `develop/scripts/up.sh` call
`scripts/gen-edge-certs.sh` automatically when any deployed certificate file is
missing. To generate them manually (writes to `${CK_EDGE_CERT_DIR:-deploy/certs}`,
gitignored and dockerignored, with keys `chmod 600`):

```sh
./scripts/gen-edge-certs.sh
```

The API container runs as uid 1000, so `api-server.key` must be readable by
that uid. Run as root, the script chowns the key to `CK_API_UID` (default
1000); run as any other user whose uid is not 1000, it prints the `chown`
command to run. Caddy runs as root and needs no change.

Files produced:

- `ca.key` / `ca.crt` — private EC P-256 CA (~10 years). Keep `ca.key` offline
  in production after issuing leaf certs; it is never mounted into any
  container. `prod-up.sh` only checks for the five deployed files so removing
  `ca.key` from the host will not trigger regeneration.
- `edge-client.key` / `edge-client.crt` — `CN=caddy-edge`,
  `extendedKeyUsage=clientAuth` only (~1 year). Mounted read-only with
  `ca.crt` into `caddy-edge`.
- `api-server.key` / `api-server.crt` — `CN=corridorkey-api`,
  `SAN=DNS:corridorkey-api`, `extendedKeyUsage=serverAuth` only (~1 year).
  Mounted read-only with `ca.crt` into `corridorkey-api`.

Each container receives only the three files it needs — `corridorkey-api` never
gets `ca.key` or `edge-client.key`, and `caddy-edge` never gets `ca.key` or
`api-server.key`.

#### Rotating certificates

- **Leaf certs (yearly, or after suspected compromise):** bring `ca.key` back
  temporarily, run `./scripts/gen-edge-certs.sh --force` (reuses the existing
  CA), remove `ca.key` from the host again, then restart `corridorkey-api` and
  `caddy-edge` (`docker compose restart corridorkey-api caddy-edge`).
- **CA rotation:**
  1. Generate a new CA and leaf certs in a staging directory (`./scripts/gen-edge-certs.sh --dir deploy/certs-next --force-ca`).
  2. Temporarily concatenate old and new `ca.crt` into a combined trust bundle so both CAs are accepted during rollout, and restart `corridorkey-api` and `caddy-edge`.
  3. Swap in the new `api-server.{crt,key}` and `edge-client.{crt,key}` and restart both services.
  4. Replace the combined `ca.crt` with the new `ca.crt` alone, restart both services, and delete the old CA material.

#### Docker Swarm secrets

In Swarm, store each deployed file as a `docker secret` (never store `ca.key`
in Swarm) and map it to `/certs/...` via `secrets:` with `target:` so each
service receives only its three files:

```sh
docker secret create ck_edge_ca_crt deploy/certs/ca.crt
docker secret create ck_edge_client_crt deploy/certs/edge-client.crt
docker secret create ck_edge_client_key deploy/certs/edge-client.key
docker secret create ck_api_server_crt deploy/certs/api-server.crt
docker secret create ck_api_server_key deploy/certs/api-server.key
```

#### Outer reverse proxies in front of Caddy

`CK_EDGE_TRUSTED_PROXIES` is configured on **`caddy-edge` only** (space-separated
IPs or CIDRs allowed to supply `X-Forwarded-For`, `X-Forwarded-Proto`, and
`X-Forwarded-Host` to Caddy). The default is empty (trust no upstream proxy):
Caddy overwrites forwarded headers with the real peer address and scheme so
clients cannot spoof them.

`docker-compose.caddy.yml` is the public TLS overlay for `caddy-edge`: it sets
`CK_SITE_ADDRESS=${CK_DOMAIN}` (enabling automatic Let's Encrypt HTTPS for
`CK_DOMAIN` and `CKWEB_FILE_BASE` if set) and publishes ports `80` and `443`.
Without that overlay, `CK_SITE_ADDRESS` defaults to `:80` (plain HTTP, no
automatic HTTPS).

If you run your own reverse proxy on the host instead of public Caddy TLS,
set `CK_BIND_ADDR=127.0.0.1` and add the proxy's source address (usually the
Docker bridge gateway) to `CK_EDGE_TRUSTED_PROXIES`:

```sh
docker network inspect <project>_default -f '{{(index .IPAM.Config 0).Gateway}}'
```

Org IP allowlists and audit IPs are only reliable in this configuration:
behind a trusted proxy the API sees the real client address, while a spoofed
`X-Forwarded-For` from outside `CK_EDGE_TRUSTED_PROXIES` is discarded.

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

Node registration and job routing use the following minimums (with a 0.3 GB
tolerance for cards reporting slightly under nominal VRAM):

- `CK_MIN_NODE_VRAM_GB` (default `4`, set to `0` to disable): minimum VRAM for
  at least one GPU on a registering node.
- Inference jobs require 4 GB up to 2560×1440 total pixels (independent of
  orientation), and 6 GB above that or when resolution is unknown.
- Multi-GPU nodes send `gpu_index` on `/next-job`; older nodes or unknown
  indices fall back to the smallest registered GPU.


## Architecture

```
                       Host :3000 (or :80 / :443 with TLS overlay)
                                    │
                            ┌───────▼───────┐
                            │  caddy-edge   │  (static assets + routing)
                            │  :80 / :443   │  /metrics -> 404
                            └──┬─────────┬──┘
       /api*, /ws*, /docs*,    │         │  everything else (pages,
       /redoc, /openapi.json   │         │  dev HMR /_next/webpack-hmr)
                      ┌────────▼───┐ ┌───▼─────────┐
                      │corridorkey │ │corridorkey  │
                      │    -api    │ │    -web     │
                      │  FastAPI   │ │ Next.js     │
                      │ :3443 mTLS │ │ standalone  │
                      │ :3001 int. │ │   :3000     │
                      └─────┬──────┘ └─────────────┘
                ┌───────────▼──────────┐
                │ supabase-db  (:5432) │
                │ supabase-auth(:9999) │
                └──────────────────────┘
```

- **caddy-edge**: Caddy 2 reverse proxy built from `web/Dockerfile.web` (`target: edge`) with `deploy/Caddyfile`, `.next/static` (copied into `/srv/static-image/_next/static` and synced into the `edge-static` volume at startup), and `public/` baked in. It serves `/_next/static/*` (immutable cache) and brand assets (1d + 7d SWR) directly, returns `404` for `/metrics`, and authenticates to `corridorkey-api:3443` with mTLS over the internal `api-proxy` network.
- **corridorkey-web**: Next.js standalone server on internal port 3000 (no published ports, no full `node_modules`). Renders pages only; API calls, uploads, WebSockets, and static assets never pass through Node.
- **corridorkey-api**: FastAPI served by `web/api/serve.py` with an mTLS edge listener on `:3443` and a plain-HTTP internal listener on `:3001` (healthcheck and Prometheus `/metrics`). Owns GPU access, Projects and model-weight mounts, and API environment settings.
- **supabase-db**: Postgres 15 with Supabase extensions. Stores auth users and CK app state.
- **supabase-auth**: GoTrue — handles login, signup, JWT issuance.

In `deploy/docker-compose.reload.yml` and `develop/compose.yaml`, `caddy-edge` runs stock `caddy:2-alpine` with `CK_EDGE_STATIC=false` so `/_next/static/*` and HMR (`/_next/webpack-hmr`) pass through to `next dev`.

## Docker Compose Files

| File                               | Purpose                                        |
| ---------------------------------- | ---------------------------------------------- |
| `docker-compose.dev.yml`           | Full stack: CK + Supabase + `caddy-edge` (builds from source) |
| `docker-compose.reload.yml`        | Full stack with `next dev` hot reload behind `caddy-edge` |
| `docker-compose.web.yml`           | Split `caddy-edge`, Next.js standalone web, FastAPI API, Redis and Postgres (`supabase-db`) services |
| `docker-compose.node.yml`          | Render farm node agent with persistent v2 weights, foundation models, and HF cache |
| `docker-compose.node-hardened.yml` | Hardened node (read-only, dropped caps)        |
| `docker-compose.monitoring.yml`    | Prometheus + Grafana + Loki                    |
| `docker-compose.caddy.yml`         | Public TLS overlay for `caddy-edge` (ports 80/443 + `CK_DOMAIN`) |
| `docker-compose.supabase.yml`      | Supabase stack only (no CK)                    |

Compose files are **composable**:

```bash
# Dev + monitoring
docker compose -f docker-compose.dev.yml -f docker-compose.monitoring.yml --env-file .env up -d

# Production: pre-built images + public Let's Encrypt TLS on ports 80/443
docker compose -f docker-compose.supabase.yml -f docker-compose.web.yml \
  -f docker-compose.caddy.yml --env-file .env up -d
```

## Breaking change: Postgres-only storage

CorridorKey no longer has a JSON file storage backend. Postgres is required in every mode, including `CK_AUTH_ENABLED=false`, and the API refuses to start when:

- `CK_DATABASE_URL` is missing or cannot connect (the error names the user and host, never the password), or
- `corridorkey_server_state.json` (old JSON state) or a `corridorkey_server_state.json.importing.<id>` file (an interrupted migration) is in the Projects directory. The error tells you to run the migration below.

Nothing is migrated automatically. Do these steps in order **before** starting the new version:

1. **Migrate the JSON state (first step).** Stop the API, then back up the file, keeping its timestamp (the migration uses it):

   ```bash
   cp -p <projects-dir>/corridorkey_server_state.json ~/corridorkey_server_state.json.bak
   ```

   Dev and reload stacks with an existing database volume also need the `postgres` role password set once. It was never set, which is why those stacks had been quietly running on the JSON file:

   ```bash
   docker compose exec supabase-db psql -U supabase_admin -d corridorkey \
     -c "ALTER USER postgres WITH PASSWORD '<POSTGRES_PASSWORD>'"
   ```

   Then run the migration with the new image (add your `-f` compose files and `--env-file`). It runs the database migrations, copies the file into Postgres and renames it to `corridorkey_server_state.json.imported`:

   ```bash
   docker compose run --rm corridorkey-api /app/.venv/bin/python -m web.api.legacy_state_import
   ```

   From source: `CK_DATABASE_URL=... CK_CLIPS_DIR=<projects-dir> uv run python -m web.api.legacy_state_import`.

2. **Start the new version** as usual and check users, orgs, node tokens and settings.
3. **Delete the `.imported` file and your backup** once you have checked the data: they contain node tokens and webhook URLs.

How the migration treats existing data: data already in Postgres is never overwritten. Once a run succeeds it records `legacy_state_imported` in `ck.settings`, and later runs refuse to import another file unless `--force` is passed (which skips the marker check and leaves the existing marker unchanged). If the file is newer than the last write to `ck.settings` (or that table is empty), the deployment was running on the file, so rows it has and Postgres lacks are added. An older file is treated as a leftover and only fills keys that have neither a `ck.settings` entry nor any rows in their own table; the others are listed in a summary at the end of the run. If you know such a file is newer than the database, rename the `.imported` file back, `touch` it and run the migration again with `--force`; this also restores entries deleted from Postgres since the file was written. Installs migrated before the marker existed have no `legacy_state_imported` entry, so the timestamp and empty-table checks still apply. If the migration is interrupted it leaves `corridorkey_server_state.json.importing.<id>`: rename it back to `corridorkey_server_state.json` and run it again.

**If the migration stops on a conflict** it exits 1, keeps the file in place and names the key, table and constraint (keys before it may already be imported; rerunning is safe): fix the clashing rows in Postgres and run it again. For `orgs` / `orgs_one_personal_per_owner`, Postgres already has a personal org for an owner whose personal org in the file has a different ID; list them with `SELECT org_id, owner_id, created_at FROM ck.orgs WHERE personal`, check that nothing is stored under `<projects-dir>/<org_id>` for the database's one, then delete that row so the file's org (which owns the existing clips) can be imported.

Fresh installs with no JSON file skip step 1 (apart from having Postgres).

## Breaking change: per-node tokens required

With `CK_AUTH_ENABLED=true`, every node request needs a per-node token. The server rejects the shared `CK_AUTH_TOKEN` secret and requests without a token with a 401, and logs a warning at startup if `CK_AUTH_TOKEN` is still set on the API. With auth disabled nothing changes.

### Updating to this release

Do these in order:

1. **If sign-in is on, give every node that uses the shared secret its own token.** Open **Nodes → Add Node**, generate one token per node, set it as `CK_AUTH_TOKEN` in that node's own environment (`node.env`, compose file or `.env`) and restart the node. The current server already accepts per-node tokens, so you can do one node at a time. Stop a node for a minute before switching it: the server does not let a token take over a node ID that is still online under the shared secret. Then remove `CK_AUTH_TOKEN` from the server's `.env`.
2. **Back up the database.**
3. **Docker Swarm: set the API service's update failure action to `pause`, not `rollback`.** The old image cannot start on the new database schema, so an automatic rollback leaves the API down. In the stack file set `deploy.update_config.failure_action: pause` on `corridorkey-api`, or run `docker service update --update-failure-action pause <stack>_corridorkey-api`.
4. **Turn on maintenance mode and wait for running jobs to finish.** In the web UI open **Admin → System**, and under **Maintenance mode** leave both times empty and choose **Enable**. This stops new submissions and stops nodes from taking jobs. Jobs already queued can still start on the server's own GPU, so wait until no job is running.
5. **Update** the server. Nodes show errors for a minute or two while old and new replicas run side by side, then recover by themselves. Update the nodes as well: older agents can lose a job that is running during a later update.
6. **Turn maintenance mode off** (**Admin → System → Maintenance mode → Disable**).

**Tokens are now stored as hashes.** Migration 021 replaces each stored token with its SHA-256 hash and an 8-character preview. Existing tokens keep working, but:

- Once the migration has run, replicas still on the old version answer every node request with an error.
- The migration cannot be reversed while any token exists. To roll back, restore the backup from step 2.
- Database backups and WAL archives from before the upgrade still contain raw tokens, as do any `corridorkey_server_state.json.imported*` files. Delete them when you no longer need them, or revoke and reissue the tokens.
- A database first set up before node tokens had their own table may still hold old raw tokens on disk in `ck.settings`. Run `VACUUM FULL ck.settings;` once after the update to remove them. It locks that table for a moment.

### Node token lifetime

A node token works until someone revokes or re-rolls it. It does not expire, and a node whose container or volumes were deleted can register again with the same token.

- **Revoke** stops the token at once.
- **Re-roll** stops the token at once and shows a new one with the same label and organization. Set it as `CK_AUTH_TOKEN` on the node and restart it. With the same `CK_NODE_NAME` the node keeps its name, schedule and visibility. The new token also works for a renamed node. Wait until the node is idle: a running job is started again elsewhere.

People can do both for the tokens they created, as long as they belong to the organization. Organization admins can also revoke all tokens of their organization, and platform admins all tokens. They cannot re-roll someone else's token, because the new one would still count as its creator's. A node belongs to the person whose token it uses. To use its name with your own token, first revoke the old token and remove the node on the **Nodes** page. Both actions write an audit entry (`node_token.revoked`, `node_token.rerolled`).

When someone leaves an organization or is removed from it, the node tokens they created for it are revoked and their nodes are removed. A job running on such a node goes back to the queue. Deleting a user does the same for all their tokens and nodes. Removing a node also deletes its saved settings (paused, sharing, schedule, job types).

### New-address alerts

The server knows up to 20 addresses for each token (IPv6 by /64 network). When a token is used from an address it has not seen before, its owner gets an alert on the site and an email. The token keeps working.

- The first address of a token never alerts, and neither does an address that is already known. Migration 022 starts with the last address of each token.
- The alert lists up to 5 new addresses, always including the first one, and how many more there were. They stay new until someone confirms them.
- **This was me** closes the alert and makes the listed addresses known. If another new address was added in the meantime, the alert stays open. Only the token's creator can close it.
- At most one email per token per day, and at most 5 per person per day. A later or failed one is delayed, not lost: it goes out with a request of the node once it is allowed, if the alert is still open. A failed one is tried again after an hour. Without SMTP there is only the alert on the site.
- The email goes to the person who created the token. Its link uses `CK_SITE_URL` (or `SITE_URL`).
- The alert also says when the old and the new address are both in use, which usually means two machines share the token.
- Each new address writes a `node_token.ip_changed` audit entry, at most one per hour per token.
- Addresses are shown to the token's creator and to platform admins, not to other organization admins.

The address is only the node's real one when the API can see client addresses (the mTLS edge listener, or nodes connecting directly). Behind any other proxy it is the proxy's address, and copied tokens are not detected.

## Upgrading from the `server.js` layout

`corridorkey-web` now runs Next.js standalone on internal port 3000 (pages only), and `corridorkey-edge` (`caddy-edge`) owns all public ports, static assets, and API/WebSocket proxying. Upgrade an existing split deployment like this:

1. Back up: `deploy/backup.sh` and `deploy/backup-db.sh`.
2. Update your compose files to the current `deploy/docker-compose.web.yml` (and `deploy/docker-compose.caddy.yml` if using public TLS). Remove any `ports:` published by `corridorkey-web` and remove the old `caddy` service / `ck-edge` network.
3. Update `.env` from `deploy/.env.example`: remove `CK_API_PROXY`, `CK_TRUSTED_PROXIES`, `CK_API_PROXY_TIMEOUT_MS`, `CK_PROXY_TIMEOUT_MS`, `CK_REQUEST_TIMEOUT_MS`, `CK_HEADERS_TIMEOUT_MS`, `CK_CADDY_IP`, `CK_WEB_EDGE_IP`, `CK_API_WEB_IP`, `CK_EDGE_SUBNET`, `CK_API_UPSTREAM`, `FORWARDED_ALLOW_IPS`, `CK_EDGE_API_IP`, `CK_API_PROXY_SUBNET`, and `CK_API_PROXY_IP_RANGE`. Set `CK_EDGE_TRUSTED_PROXIES` only if an outer proxy (e.g. Traefik) sits in front of `caddy-edge`. Generate edge mTLS certs with `./scripts/gen-edge-certs.sh` (or let `prod-up.sh` create them on first start).
4. Pull all three images: `docker compose -f docker-compose.supabase.yml -f docker-compose.web.yml --env-file .env pull`.
5. `docker compose -f docker-compose.supabase.yml -f docker-compose.web.yml --env-file .env up -d --remove-orphans`.
6. Verify: `curl -fsS http://localhost:${CK_PORT:-3000}/api/health` and confirm `/metrics` returns `404` at the edge.

Note: `deploy/Caddyfile` no longer forwards `/auth/*` or `/rest/*` to Supabase because `/auth/confirm` is a Next.js page. The backend talks to GoTrue/PostgREST internally.

Unchanged: browser and render-node URLs (host port 3000, or 80/443 with TLS), the Projects data, and the database. To roll back, pin `corridorkey-web` and `corridorkey-api` to the previous tag/digest and restore the old compose files. If the newer release added a database migration, the older API still serves requests, but `/api/health` returns 503 ("Can't locate revision"), so an orchestrator may treat it as failed.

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

## Releasing

This is for the hosted site, corridorkey.cloud. The site and the nodes share one version number.
Merge everything into `main`, then start **Actions → Release → Run workflow** with a new version, or:

```bash
gh workflow run deploy.yml -f tag=v2.1.0
```

It builds the latest commit of `main`, tags it, deploys the site, and publishes the nodes once the site is healthy. Do not push version tags yourself.

| Version | Site | Docker nodes | Windows nodes |
|---|---|---|---|
| New, `v2.1.0` | Deployed | `corridorkey-node:v2.1.0-nvidia` and `-amd`; `:nvidia` and `:amd` move to it | Downloaded by the app; the owner chooses **Update & Restart** |
| Pre-release, `v2.1.0-beta.1` | Deployed | Only `corridorkey-node:v2.1.0-beta.1-nvidia` and `-amd` | Not built |
| Existing, `v2.0.0` | Deployed again | Not changed | Not changed |

- If a build or the deploy fails, nodes are not changed. Fix the cause and choose **Re-run failed jobs**, so that the nodes are still published.
- If the release notes ask for maintenance mode, turn it on and wait for running jobs before you start the release.

## Node Release Signing

The Windows node auto-updater (`web/node/updater.py`) only installs a release
that verifies against a public key built into the node
(`RELEASE_PUBLIC_KEYS` in `web/node/release_signing.py`). Hugging Face only
mirrors the files, so someone who takes over the Hugging Face account or the
`HF_TOKEN` secret still can't push code to nodes.

For each new final version, the Release workflow (`.github/workflows/deploy.yml`) writes
`release.json` (tag `node-v<version>`, plus SHA-256 and size of every file) and signs it with
Ed25519. It uploads `release.json` and `release.json.sig` after the binaries.
The node checks that:

- the signature verifies;
- the manifest's tag matches the folder;
- the version is newer than the running one;
- the archive matches the listed size and hash.

It checks the archive again right before applying it, and refuses archive
paths that leave the install folder.

**Setup (once):** store the Ed25519 private key (PEM) as the
`NODE_RELEASE_SIGNING_KEY` Actions secret. The release job fails if the secret
is missing or doesn't match a key in `RELEASE_PUBLIC_KEYS`. Keep an offline
backup of the private key: losing it means shipping a new public key, which
nodes can only receive through a manual reinstall or an update signed with the
old key.

```bash
openssl genpkey -algorithm ed25519 -out node-release-signing.pem
openssl pkey -in node-release-signing.pem -pubout -outform DER | tail -c 32 | base64   # goes in RELEASE_PUBLIC_KEYS
gh secret set NODE_RELEASE_SIGNING_KEY < node-release-signing.pem
```

**Rotating the key:** add the new public key to `RELEASE_PUBLIC_KEYS` and ship
a release signed with the old key. Then switch the secret, and remove the old
key in a later release.

Nodes installed before signing was added still run the old updater, so they
take one more update without checking it; that update installs the check.
Docker nodes update through Watchtower from the image registry, and image
signing is not covered here.

## CDN

The origin sends its own `Cache-Control`; a CDN should follow it.

| Path | CDN | Origin `Cache-Control` |
| ---- | --- | ---------------------- |
| `/api/*`, `/ws*` | **Bypass** (highest priority) | `private, no-store` unless the route sets its own |
| `/_next/static/*` | Cache | `public, max-age=31536000, immutable` |
| Page HTML | Cache | `public, max-age=0, s-maxage=60, stale-while-revalidate=86400` |
| `/Corridor_Digital_Logo.svg`, `/favicon.svg`, `/og-image.png` | Cache | `public, max-age=86400, stale-while-revalidate=604800` |

- Only the pages listed in `CACHED_PAGES` (`web/frontend/cache-policy.ts`) are
  shared-cacheable. Everything else the web server answers, including
  `/auth/*`, errors and unknown paths, is `private, no-store`. Add new pages to
  the list; `npm run check:cache-headers` fails until you do.
- Page and brand values live in `web/frontend/cache-policy.ts`; the edge's
  static and brand values are in `deploy/Caddyfile`. Change both together.
- Cloudflare does not cache HTML by default: add a Cache Rule that makes page
  paths eligible and respects the origin TTL. Do not override origin TTLs.
- Keep the query string in the cache key, and **bypass requests carrying an
  `RSC` header** (client-side navigation). The origin marks those
  `private, no-store`, but a cache that ignores `Vary` could otherwise answer
  them with cached HTML.
- No purge is needed on deploy: shared caches refetch after 60 seconds. A page
  nobody has requested for a while can be served stale once (up to a day) and
  point at chunks the new edge image no longer has; reloading fixes it. Purge
  page HTML after a deploy to avoid that.
- To use a long `s-maxage` instead, set `PAGE_CACHE_CONTROL` to
  `public, max-age=0, s-maxage=31536000`, rebuild the web image, and purge
  page HTML after every deploy.
- `npm run check:static-routes` (run in CI after the build) fails when a page
  stops being prerendered, since it would then bypass the CDN.

### Why the API must bypass

- Every `/api` response is per-user. Authenticated responses are sent with
  `Cache-Control: private` and must never be stored on a shared cache.
  Bypassing `/api/*` at the edge guarantees this even if an origin header is
  wrong or changes later.
- The web app signs in with HttpOnly cookies (see
  [Session cookies](#session-cookies)), also for previews and downloads
  (`/api/preview/*`). The URL itself carries no credential, so a
  cache that keys only on the URL would serve one user's clip to anyone who
  requests the same path, including users in other orgs. Never enable
  **Cache Everything** on `/api/preview/*`, and never strip cookies or ignore
  the query string on any `/api` rule.
- WebSocket connections (`/ws`) use the session cookie too. Scripts send their
  token as the first message, so it is never part of the URL.

### Redact `token` from logs

Current releases do not put session tokens in URLs: `/ws`, previews and
downloads use the session cookie.
Log files written by older releases may still contain credentials. When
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
3. Rebuild the web and edge images. Compose passes `CKWEB_FILE_BASE` as the
   `NEXT_PUBLIC_CKWEB_FILE_BASE` build argument, which Next.js bakes into the
   client bundle at `npm run build` time. Rebuild both whenever you change
   `CKWEB_FILE_BASE`.
   Pulling `ghcr.io/jamesnyevrguy/corridorkey-web:latest` and
   `ghcr.io/jamesnyevrguy/corridorkey-edge:latest` gets images built with the
   CI default (`files.corridorkey.cloud`); any other hostname requires a local
   build.
4. Restart `caddy-edge`. The provided `Caddyfile` adds a second vhost for
   `{$CKWEB_FILE_BASE}` that proxies `/api/upload/*`, `/api/preview/*` and
   `/api/auth/media-cookie` (plus `/api/auth/media-cookie/clear`) directly to
   the API upstream and returns `404` on every other path. If you use your own
   proxy for this host, pass the same paths, or previews and downloads fail.

### Behavior after enabling

- The Next.js frontend issues uploads and preview/download requests directly to the
  file host (cross-origin). The main page still loads from the primary
  host.
- CORS is handled automatically at startup: the file origin is appended
  to `allow_origins` so preflights succeed without extra config.
- Uploads, previews and downloads on the file host use the access cookie that
  the browser got when signing in on the main site. The cookie's domain must
  therefore cover both hosts. That is automatic when the file host is a
  subdomain of the site (`files.example.com` for `example.com`); otherwise set
  `CK_COOKIE_DOMAIN`. See [Session cookies](#session-cookies).
- Open the site on its own address (`SITE_URL`). On another one, such as a LAN
  address, sign-in works, but the cookie does not reach the file host, so
  uploads and previews fail.
- The `/api/auth/media-cookie` paths are only used by browser tabs that were
  opened before the site was updated.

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

## Untrusted Media Sandbox

Node owners can run modified agents and users can upload anything, so the API
never decodes their files itself. Before any decoder runs, the file's magic
bytes must match its extension and the dimensions in its header must be within
limits. Decoding, preview rendering, ffmpeg and ffprobe then run in a confined
child process:

- an environment with no database, Redis, JWT, GoTrue, SMTP or storage secrets;
- a seccomp filter that denies sockets (no network), new processes, ptrace and
  signals to other processes;
- Landlock rules that allow reading only the system libraries and the files of
  that job, and writing only an ffmpeg job's own output directory;
- limits on memory, CPU time, wall-clock time, file size and open files.

No extra container privileges are needed. `unshare(CLONE_NEWNET)` is refused
under Docker's default seccomp profile, which is why the network is blocked
with a seccomp filter instead. Landlock needs Linux 5.13 or newer; on an older
kernel the API logs a warning and the file restriction is absent (the API
process is then made non-dumpable so the child cannot read its environment).

### Local GPU jobs

GPU jobs that run inside the API container (local processing) do not decode in
the API process either. Each GPU has one worker process:

- its environment is an allowlist (system paths, `CUDA_*`, `NVIDIA_*`, ROCm
  settings, `CK_WEIGHTS_DIR`, `CK_VMS_DIR`, media limits), so it holds no
  database, Redis, JWT, GoTrue, SMTP, storage, webhook or Hugging Face secret;
- Landlock limits it to one clip (with sign-in off, the whole clips folder),
  the model weights, the Python and system libraries, the GPU devices and a
  private scratch directory. It
  cannot create symlinks or special files among the clips, and it may execute
  only `ffmpeg`;
- a seccomp filter denies every socket family except creating Unix stream and
  seqpacket sockets (which CUDA needs), denies `connect`, and blocks new
  namespaces, ptrace, access to other processes' memory and leaving the
  worker's process group;
- input headers are checked (type, dimensions, size) before the engine opens a
  file.

The worker keeps the model loaded for following jobs it is allowed to serve.
With sign-in on, that means jobs on the same clip (retries, pipeline steps,
shards). A job on another clip gets a new process, so that an upload which takes
over a worker through a decoder flaw can touch only its own clip. A failed or
stopped job also replaces the worker. With sign-in off there is one trust
domain, and one worker serves every clip.

The cost is loading the model once per clip: about 15 seconds on an RTX 4070,
longer from a slow disk. At 1.5 seconds per frame that adds about 3% to a
300-frame clip, and much more to very short clips.

`CK_LOCAL_GPU_SCOPE=org` lets one worker serve all of an organization's clips,
and replaces it only when a job belongs to another organization. It is faster,
but a malicious upload can then read and change every clip in that organization,
including later jobs of other users. A job with no organization is still limited
to its own clip.

Limits of this protection:

- Do not mount the Docker socket or other control sockets into the API
  container. The seccomp filter blocks `connect` and Unix datagram sockets
  (so NVIDIA MPS, which connects to a control daemon, requires
  `CK_LOCAL_GPU_SANDBOX=off`).
- The worker shares the GPU and its driver with the host, and may read `/sys`.
- GPU memory, disk use and the number of processes are not limited. There is no
  separate CPU time limit; the time limit below covers it.
- The memory limit below counts process memory. It does not see files held in
  memory (`memfd`, tmpfs). Give the API container a memory limit (`mem_limit`
  in compose) to cover those too.
- Without Landlock (Linux older than 5.13) the file restrictions are absent and
  a warning is logged.
- Clips must be real files below the folder the worker may read (see above).
  Projects that reference a video elsewhere (`original_path`) cannot run while
  the sandbox is on.
- The clip that carried the exploit, and later jobs on it, are not protected.
- Worker log lines go to the container log, not the admin log viewer.

A sandboxed job always ends. The API kills its worker, and starts a new one for
the next job, when:

- the worker has not stopped 30 seconds after a cancel;
- the job runs longer than 1800 seconds plus `CK_LOCAL_GPU_SECONDS_PER_FRAME`
  for each frame, at most 24 hours;
- the worker and its child processes together hold more host memory, including
  swap, than `CK_LOCAL_GPU_MEMORY_MB`. It is checked once a second;
- the worker or a child process lowers its `oom_score_adj`. The worker is the
  kernel OOM killer's first choice.

`CK_LOCAL_GPU_SANDBOX=off` runs GPU jobs as before, with the API's secrets
within reach of a decoder exploit and without these limits. A warning is logged.

| Variable | Default | Meaning |
| --- | --- | --- |
| `CK_MEDIA_SANDBOX` | `on` | `off` decodes in the API process. Local development and tests only. |
| `CK_LOCAL_GPU_SANDBOX` | `on` | `off` runs local GPU jobs unconfined. |
| `CK_LOCAL_GPU_SCOPE` | `clip` | What a local GPU worker can touch with sign-in on. `org` reuses it across an organization's clips. Any other value means `clip`. |
| `CK_LOCAL_GPU_SECONDS_PER_FRAME` | `30` | Time allowed per frame of a local GPU job, on top of 1800 seconds. `0` turns the limit off. |
| `CK_LOCAL_GPU_MEMORY_MB` | `0` | Host memory for a local GPU job. `0` means 75% of the host or container limit, divided by the number of local GPUs. |
| `CK_MEDIA_SANDBOX_WORKERS` | `4` | Concurrent decode workers per API process. |
| `CK_MEDIA_SANDBOX_MEMORY_MB` | `8192` | Address space limit per decode or ffmpeg run. |
| `CK_MEDIA_SANDBOX_TIMEOUT` | `60` | Seconds allowed per image. |
| `CK_MEDIA_MAX_FILE_MB` | `1024` | Largest image file that is decoded. |
| `CK_MEDIA_MAX_DIMENSION` | `16384` | Largest width or height, images and video. |
| `CK_MEDIA_MAX_PIXELS` | `200000000` | Largest pixel count. |

A file whose content does not match its extension (for example a JPEG saved as
`.png`) is now rejected, even though OpenCV used to open it.

## Checking Results From Untrusted Nodes

A node owner can run a modified agent that returns altered frames. The server
therefore renders a random share of jobs a second time, on a node with a
different owner and organization, and compares a few random frames. The nodes
can't tell a check from a normal job.

- Only jobs finished by untrusted nodes are checked. An organization's own nodes
  and platform admins' nodes are trusted.
- Checks follow the same rules as normal jobs: organizations that opted out of
  shared nodes stay opted out. The second node sees the same footage as the first.
- A check renders the whole job again. The organization isn't charged; the node
  that does the work earns its usual credits.
- Results are at `GET /api/admin/verifications` (platform admins), optionally
  with `?status=failed`. `failed` means the two nodes disagree, not which one is
  wrong. It is also logged as a warning. No node is paused or penalized for it.
- `inconclusive` means there was nothing fair to compare: the inputs changed, the
  second render failed, or no other node was available.
- Honest nodes don't match exactly: the engine sizes its frame window to the
  GPU's free memory. The default threshold allows for that, so it catches wrong,
  blank, swapped or degraded frames, but not a small or subtle edit. Look at
  `worst_psnr` in passed checks before raising it.

| Variable | Default | Meaning |
| --- | --- | --- |
| `CK_VERIFY_PERCENT` | `5` | Share of eligible jobs to check. `0` turns it off. |
| `CK_VERIFY_FRAMES` | `8` | Frames compared per output pass. |
| `CK_VERIFY_PSNR_THRESHOLD` | `30` | Lowest PSNR (dB) that still counts as a match. |
| `CK_VERIFY_MAX_WAIT_HOURS` | `24` | Give up when no other node takes the check. |

## Custom Domain and CORS

`SITE_URL` drives most of the "what is my site's URL" logic (password
reset links, invite emails, OAuth redirects). Set it once in `.env`:

```
SITE_URL=https://vfx.mystudio.com
```

The compose files pass it to the API as `CK_SITE_URL`. Setting `CK_SITE_URL` in
`.env` has no effect.

The CORS origin list is derived from `SITE_URL` automatically, plus
`http://localhost:3000` and `http://127.0.0.1:3000` for local dev. If you
need a different allow-list, set `CK_CORS_ORIGINS` explicitly as a
comma-separated list; it overrides the derived default. The
`CKWEB_FILE_BASE` value is always appended if set.

Avoid `CK_CORS_ORIGINS=*`. Any site can then call the API, but without cookies,
so previews on a separate file host stop loading. The API logs a warning.

### Session cookies

The API supports two sign-in styles:

- **Cookies**, for browsers. A client that sends `X-CK-Session: cookie` gets its
  session in HttpOnly cookies, and no token in the response body. The web app
  signs in this way.
- **Bearer tokens**, for scripts. Without that header, `/api/auth/login` returns
  the tokens in the body and sets no cookie.

| Cookie | Holds | Lasts | Sent to |
| ------ | ----- | ----- | ------- |
| `ck_access_<id>` | Access token | Until the token expires (1 hour by default) | The site, and its subdomains when a domain applies |
| `ck_refresh_<id>` | Refresh token | 30 days, renewed on each refresh | `/api/auth` on the site's own host only |

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `CK_COOKIE_SECURE` | empty | `true` or `false` forces the `Secure` flag. Empty sets it on https and not on http |
| `CK_COOKIE_DOMAIN` | empty | Domain that receives the access cookie, for example `example.com`. Empty uses the `CK_SITE_URL` host when the `CKWEB_FILE_BASE` host is a subdomain of it, and no domain otherwise |
| `CK_MEDIA_COOKIE_SECURE` | empty | Like `CK_COOKIE_SECURE`, used only when that one is empty |

- `<id>` is a short hash of the `CK_SITE_URL` host. It keeps a second deployment
  on a subdomain, such as `beta.example.com`, apart from the main one. Give each
  deployment its own site URL, and all replicas of one deployment the same one.
  Changing the host signs everyone out once.
- With a domain, **every service on that domain and its subdomains receives the
  access token**. Use one only if you control all of them.
- If the file host is not a subdomain of the site (`files.example.com` and
  `www.example.com`), set `CK_COOKIE_DOMAIN=example.com`. The API logs a warning
  at startup when no domain covers both hosts, or when `CK_COOKIE_DOMAIN` does
  not contain the site.
- On a host outside the domain, such as a LAN address, the cookies are limited
  to that host, so sign-in still works there. With a separate file host, uploads
  and previews do not.
- Do not set `CK_COOKIE_SECURE=true` if people open the site on plain http. The
  browser drops the cookies, and signing in leads back to the login page.
- Behind another HTTPS proxy, such as Traefik, set `CK_EDGE_TRUSTED_PROXIES`.
  Without it the API sees plain http and sets the cookies without `Secure`.
- A request that changes something and uses a cookie must come from the site
  itself or from an origin in the CORS list. Otherwise the API answers 403
  `bad_origin`. If every such request fails, a proxy is changing the `Host`
  header: pass the original one on, or add the site to `CK_CORS_ORIGINS`.
- Cookies ignore the port, so two local stacks on `localhost` sign each other
  out. Open one of them on `127.0.0.1`.

## Docker Swarm Deployment

Swarm deployments run the same three services as `docker-compose.web.yml`:
`corridorkey-api` (GPU), `corridorkey-web` (Next.js standalone on internal port
3000), and `caddy-edge` (publishing port 3000 or fronted by a Swarm ingress
proxy such as Traefik).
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

Each Swarm node has its own local `edge-static` volume. Files from previous builds are kept per node, so if a client fetches a cached page from one node and an old chunk from another node that never ran that build, it can still get a `404`.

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
    ALTER ROLE postgres WITH PASSWORD 'YOUR_POSTGRES_PASSWORD';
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
      CK_API_MTLS: "on"
      CK_API_TLS_PORT: "3443"
      CK_API_INTERNAL_BIND: "127.0.0.1"
      CK_API_INTERNAL_PORT: "3001"
      CK_API_TLS_CERT: /certs/api-server.crt
      CK_API_TLS_KEY: /certs/api-server.key
      CK_API_TLS_CA: /certs/ca.crt
      CK_PUBLIC_URL: ${CK_PUBLIC_URL:-${SITE_URL:-http://localhost:3000}}
    secrets:
      - source: ck_edge_ca_crt
        target: /certs/ca.crt
      - source: ck_api_server_crt
        target: /certs/api-server.crt
      - source: ck_api_server_key
        target: /certs/api-server.key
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
      - default
      - api-proxy

  corridorkey-web:
    image: ghcr.io/jamesnyevrguy/corridorkey-web:cloud
    environment:
      NODE_ENV: production
      PORT: "3000"
      HOSTNAME: "0.0.0.0"
    networks:
      - default
    deploy:
      restart_policy:
        condition: any

  caddy-edge:
    image: ghcr.io/jamesnyevrguy/corridorkey-edge:cloud
    environment:
      CK_SITE_ADDRESS: ":80"
      CK_API_UPSTREAM_HOST: corridorkey-api
      CK_API_TLS_PORT: "3443"
      CK_WEB_UPSTREAM: corridorkey-web:3000
      CK_EDGE_STATIC: "true"
      CK_EDGE_STATIC_KEEP_HOURS: "48"
      CK_EDGE_TRUSTED_PROXIES: ""
    volumes:
      - edge-static:/srv/static/_next/static
    secrets:
      - source: ck_edge_ca_crt
        target: /certs/ca.crt
      - source: ck_edge_client_crt
        target: /certs/edge-client.crt
      - source: ck_edge_client_key
        target: /certs/edge-client.key
    ports:
      - "3000:80"
    networks:
      - default
      - api-proxy
    deploy:
      restart_policy:
        condition: any

secrets:
  ck_edge_ca_crt:
    external: true
  ck_edge_client_crt:
    external: true
  ck_edge_client_key:
    external: true
  ck_api_server_crt:
    external: true
  ck_api_server_key:
    external: true

volumes:
  supabase-db-data:
    driver: local
  redis-data:
    driver: local
  edge-static:
    driver: local
  projects:
networks:
  default:
    driver: overlay
  api-proxy:
    driver: overlay
    internal: true
```

## Monitoring Setup

### With the bundled stack

```bash
docker compose -f docker-compose.dev.yml -f docker-compose.monitoring.yml --env-file .env up -d
```

Set `CK_METRICS_ENABLED=true` and `CK_API_INTERNAL_BIND=0.0.0.0` in `.env` (keep port `3001` unpublished so only Prometheus on the internal network can scrape it). Access:

- Grafana: `http://localhost:3001` (admin/admin — change in `.env`)
- Prometheus: `http://localhost:9090`

### With an external Prometheus

Add to your existing `prometheus.yml`:

```yaml
- job_name: corridorkey
  metrics_path: /metrics
  scrape_interval: 15s
  static_configs:
    - targets: ["YOUR_CK_IP:3001"]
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
