#!/usr/bin/env bash
# Stop the CorridorKey dev stack (containers removed, volumes kept).
#
# Usage: ./down.sh [-v|--volumes] [service...]
#
# All profiles are stopped regardless of how the stack was started.
set -euo pipefail
cd "$(dirname "$0")/.."

args=()
svcs=()
for arg in "$@"; do
    case "$arg" in
        -v|--volumes) args+=(-v) ;;
        *) svcs+=("$arg") ;;
    esac
done

export COMPOSE_PROFILES=auth,node,gpu
docker compose -f compose.yaml -f compose.supabase.yaml -f compose.node.yaml \
    down ${args[@]+"${args[@]}"} ${svcs[@]+"${svcs[@]}"}