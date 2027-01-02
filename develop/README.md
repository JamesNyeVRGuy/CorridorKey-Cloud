# CorridorKey dev stack (`develop/`)

A self-contained development environment for CorridorKey-Cloud: Postgres,
Redis, the FastAPI server, and the web frontend — all with hot reload, plus
optional Supabase auth, GPU access, and a node agent.

This stack is independent of the production deployment in `deploy/` and of
the legacy dev scripts there; nothing in `develop/` touches them.

## Quickstart

```bash
cd develop
./scripts/bootstrap.sh   # creates .env, generates secrets, builds, starts
```

Then open <http://localhost:5173>. Once `.env` exists, `./scripts/up.sh`
starts everything without rebuilding.

## Layout

| Path | Purpose |
| --- | --- |
| `compose.yaml` | Core stack: db, redis, api, web |
| `compose.supabase.yaml` | Optional auth stack (profile `auth`) |
| `compose.gpu.yaml` | GPU access for the API (profile `gpu`) |
| `compose.node.yaml` | Node agent (profile `node`) |
| `Dockerfile.api` | API dev image (source bind-mounted for hot reload) |
| `.env.example` | Environment template — copy to `.env` |
| `scripts/` | Lifecycle scripts (see below) |
| `scripts/db/` | Postgres init scripts (roles, passwords, schema) |

## Scripts

| Script | What it does |
| --- | --- |
| `bootstrap.sh` | One-time setup: `.env` + secrets + build + up |
| `up.sh` | Start the stack (`--build`, `--gpu`, `--auth`, `--node`) |
| `down.sh` | Stop the stack (`-v` also deletes volumes) |
| `reset.sh` | Stop the stack and delete all volume data |
| `logs.sh` | Follow logs (`./scripts/logs.sh api` for one service) |
| `keys.sh` | Generate secrets into `.env` |
| `admin.sh` | Create a platform admin user (needs the auth stack) |
| `migrate.sh` | Run database migrations manually |
| `test.sh` | Run the repo test suite (delegates to root `test.sh`) |
| `lint.sh` | ruff check + format check |

Every script is also available through the Makefile (`make help`), run from
this directory.

## Profiles

| Profile | Enable with | Adds |
| --- | --- | --- |
| `auth` | `./scripts/up.sh --auth` | GoTrue, PostgREST, Studio, postgres-meta |
| `gpu` | `./scripts/up.sh --gpu` | NVIDIA GPU access for the API |
| `node` | `./scripts/up.sh --node` | CorridorKey node agent |

Profiles can also be set permanently with `COMPOSE_PROFILES=auth,node` in
`.env`; `up.sh` merges CLI flags with that value.

## Ports

| Service | Host port | Variable |
| --- | --- | --- |
| Web frontend | 5173 | `WEB_PORT` |
| API | 3000 | `CK_PORT` |
| PostgreSQL | 54322 | `POSTGRES_PORT` |
| Redis | 6379 | `REDIS_PORT` |
| GoTrue | 54324 | `GOTRUE_PORT` |
| PostgREST | 54321 | `POSTGREST_PORT` |
| Supabase Studio | 54323 | `STUDIO_PORT` |

## Daily development

**Code changes** — nothing to do. `web/` is bind-mounted into the API
container (uvicorn `--reload`) and the frontend source is bind-mounted into
the Vite dev server; both pick changes up automatically.

**Dependency changes** (`pyproject.toml`, `uv.lock`, `package.json`) —
dependencies are baked into the images, so rebuild:

```bash
./scripts/up.sh --build    # rebuild API + web images
make web-install           # just refresh frontend node_modules
```

**Database migrations** — the API migrates automatically on startup. For
manual control: `./scripts/migrate.sh`.

**Tests** — `./scripts/test.sh` runs the repo suite from the root
(`--no-gpu` skips GPU tests). Lint: `./scripts/lint.sh`.

## Auth

Auth is off by default. To turn it on:

1. Set `CK_AUTH_ENABLED=true` in `.env`
2. `./scripts/up.sh --auth`
3. `./scripts/admin.sh you@example.com '<password>'` to create the first admin user (omit the password in a terminal to be asked for it twice without echo)

The frontend talks to GoTrue through the API server (proxied `/api/auth/*`),
so no frontend changes are needed.

## GPU

```bash
# in .env
WITH_CUDA=true
```

```bash
./scripts/up.sh --gpu --build
```

`--gpu` adds the NVIDIA device reservation to the API container; `--build`
reinstalls torch with CUDA support. Without it the API runs CPU-only.

## Troubleshooting

- **Port already in use** — change `CK_PORT` / `WEB_PORT` / `POSTGRES_PORT`
  in `.env`.
- **Permission denied on `Projects/` or `weights/`** — the API runs as your
  host UID/GID (`${UID:-1000}` / `${GID:-1000}`). If they differ, export
  `UID` and `GID` before running `./scripts/up.sh`.
- **Node can't reach the API** — the node uses `CK_MAIN_URL` (default
  `http://caddy-edge`, compose-network only). For a remote main server, set it
  to a URL reachable from the node.
- **Everything is broken** — `./scripts/reset.sh` deletes the database and
  volumes (host-mounted `Projects/` and `weights/` survive), then
  `./scripts/up.sh --build` to start fresh.

## Relationship to `deploy/`

`deploy/` remains the production deployment (GHCR images, node scaling,
TLS). The legacy dev scripts there (`dev-up.sh`, `dev-down.sh`,
`node-up.sh`, `docker-compose.reload.yml`, the compose variants) are
superseded by this stack and are kept only for reference.