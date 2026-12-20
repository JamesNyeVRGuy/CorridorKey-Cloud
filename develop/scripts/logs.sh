#!/usr/bin/env bash
# Follow dev stack logs. Usage: ./logs.sh [-f] [service...]
# All profiles are included so every running service shows up.
set -euo pipefail
cd "$(dirname "$0")/.."

export COMPOSE_PROFILES=auth,node,gpu
docker compose -f compose.yaml -f compose.supabase.yaml \
    -f compose.node.yaml -f compose.gpu.yaml logs "$@"