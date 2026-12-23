# Load test

`k6-load.js` holds open live-update sockets and, once they are up, sends a REST
mix (list clips, jobs and projects, poll status) at a fixed rate.

Target: **10,000 sockets** with **REST p95 under 200 ms**.

Run it against a staging stack, never production: it creates synthetic users and
their personal organisations.

## Prerequisites

- [k6](https://grafana.com/docs/k6/latest/set-up/install-k6/) on the load generator.
- A server that authenticates sockets with their first message
  (`{"type": "auth", "token": ...}`) and replies `{"type": "ready"}`. Against an
  older server the `ws_ready` threshold fails.

## Test tokens

```sh
export CK_JWT_SECRET=...   # JWT_SECRET of the stack under test
python deploy/loadtest/mint_tokens.py --users 5000 --hours 2
```

This writes `tokens.json` (git-ignored). Treat it like a password file.

A user may hold 3 sockets per replica, so keep `--users` at a third of
`SOCKETS` or more. With `CK_AUTH_ENABLED=false` no tokens are needed.

## Smoke run

```sh
k6 run -e BASE_URL=https://staging.example.com \
  -e TOKENS=./tokens.json -e SOCKETS=5 -e RAMP=5s -e HOLD=20s -e REST_RPS=2 \
  deploy/loadtest/k6-load.js
```

`TOKENS` is read relative to the script's directory.

## Full run

Server settings first:

| Setting | Why |
| --- | --- |
| `CK_API_REPLICAS` | Match the number of replicas, with `CK_REDIS_URL` set |
| `CK_MAX_WS_CONNECTIONS` | Per replica, default **500**. 10k sockets on 4 replicas needs at least 3000 |
| `ulimit -n` / compose `ulimits.nofile` | Above the per-replica socket count, for the API and the edge |

On each load generator raise `ulimit -n` and widen the ephemeral port range
(`sysctl net.ipv4.ip_local_port_range="1024 65535"`). One source address tops out
near 60k connections to one target.

```sh
k6 run -e BASE_URL=https://staging.example.com -e TOKENS=./tokens.json \
  -e SOCKETS=10000 -e RAMP=5m -e HOLD=15m -e REST_RPS=200 \
  --summary-export=deploy/loadtest/summary.json deploy/loadtest/k6-load.js
```

Variables: `BASE_URL`, `WS_URL` (default `BASE_URL` + `/ws`), `TOKENS`,
`SOCKETS`, `RAMP`, `HOLD`, `REST_RPS`, `TOPICS` (comma-separated topics each socket
subscribes to after `ready`, default `jobs`).

## What to watch

| Signal | Where | Looking for |
| --- | --- | --- |
| API p95 | k6 `http_req_duration`, split by the `name` tag | Under 200 ms for the whole hold |
| Socket health | k6 `ws_ready`, `ws_ready_time`, `ws_close_*` | No auth or limit closes |
| Redis CPU | `docker stats`; `redis-cli info cpu`, `redis-cli --latency` | Well below one core (Redis runs commands on one thread) |
| Redis memory | `redis-cli info memory` | Flat during the hold |
| Memory per replica | `docker stats` | Grows with sockets during the ramp, then flat |
| Errors | API logs (admin logs view merges all replicas) | No 5xx, no lock timeouts |

## Rolling restart

During the hold, restart one replica. Its sockets should close with 1012
(counted in `ws_close_restart`) and reconnect to the others, with no failed
REST requests beyond the threshold.
