#!/usr/bin/env bash
# DANGER: stop the stack and DELETE all volume data (database, redis,
# web node_modules cache). Host-mounted Projects/ and weights/ are NOT
# touched.
#
# Usage: ./reset.sh [--yes]
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "${1:-}" != --yes ]]; then
    echo "This deletes ALL database and volume data in the corridorkey-dev project."
    read -r -p "Type 'yes' to continue: " reply
    [[ "$reply" == "yes" ]] || { echo "Aborted."; exit 1; }
fi

export COMPOSE_PROFILES=auth,node,gpu
docker compose -f compose.yaml -f compose.supabase.yaml -f compose.node.yaml down -v

echo ""
echo "Stack removed, volumes deleted."
echo "Host-mounted Projects/ and weights/ directories were NOT touched."