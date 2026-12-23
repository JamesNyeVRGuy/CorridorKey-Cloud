#!/usr/bin/env bash
# Start the CorridorKey dev stack.
#
# Usage: ./up.sh [-b|--build] [--gpu] [--auth] [--node] [service...]
#   -b, --build   Force image rebuilds (e.g. after dependency changes)
#   --gpu         Add GPU access for the API (needs WITH_CUDA=true in .env)
#   --auth        Include the Supabase auth stack (set CK_AUTH_ENABLED=true too)
#   --node        Include the node agent (connects to this API)
#   service...    Only start specific services (e.g. ./up.sh api web)
#
# Profiles passed here are merged with COMPOSE_PROFILES from .env.
set -euo pipefail
cd "$(dirname "$0")/.."

files=(-f compose.yaml)
services=()
profiles=()
extra=()

for arg in "$@"; do
    case "$arg" in
        -b|--build) extra+=(--build) ;;
        --gpu) profiles+=(gpu) ;;
        --auth) profiles+=(auth) ;;
        --node) profiles+=(node) ;;
        -h|--help)
            echo "Usage: ./up.sh [-b|--build] [--gpu] [--auth] [--node] [service...]"
            exit 0 ;;
        -*) echo "Unknown option: $arg" >&2; exit 1 ;;
        *) services+=("$arg") ;;
    esac
done

if [[ ! -f .env ]]; then
    echo "No .env found — run ./scripts/bootstrap.sh first." >&2
    exit 1
fi

# Merge CLI profiles with COMPOSE_PROFILES from .env, deduplicated.
env_profiles="$(awk -F= '/^COMPOSE_PROFILES=/ {print $2}' .env | tail -1)"
merged="${env_profiles}"
for p in ${profiles[@]+"${profiles[@]}"}; do
    merged="${merged},${p}"
done
IFS=',' read -ra plist <<< "$merged"
seen=()
active=""
for p in ${plist[@]+"${plist[@]}"}; do
    [[ -z "$p" ]] && continue
    dup=0
    for s in ${seen[@]+"${seen[@]}"}; do
        [[ "$s" == "$p" ]] && dup=1
    done
    (( dup )) && continue
    seen+=("$p")
    active="${active:+$active,}$p"
done
export COMPOSE_PROFILES="$active"

# Include the optional compose files for every active profile.
for p in auth node gpu; do
    case ",${active}," in
        *",$p,"*) files+=(-f "compose.$p.yaml") ;;
    esac
done

# Ensure edge <-> API mTLS certificates exist.
cert_dir="${CK_EDGE_CERT_DIR:-$(awk -F= '/^CK_EDGE_CERT_DIR=/{v=substr($0,index($0,"=")+1); sub(/\r$/,"",v); last=v} END{print last}' .env 2>/dev/null)}"
cert_dir="${cert_dir:-../deploy/certs}"
if [[ ! -f "$cert_dir/ca.crt" || ! -f "$cert_dir/edge-client.crt" || ! -f "$cert_dir/edge-client.key" || ! -f "$cert_dir/api-server.crt" || ! -f "$cert_dir/api-server.key" ]]; then
    ../scripts/gen-edge-certs.sh --dir "$cert_dir"
fi

echo "Starting CorridorKey dev stack (profiles: ${active:-none})..."
docker compose "${files[@]}" up -d --remove-orphans \
    ${extra[@]+"${extra[@]}"} ${services[@]+"${services[@]}"}

echo ""
echo "  Frontend:   http://localhost:${WEB_PORT:-5173}"
echo "  API:        http://localhost:${CK_PORT:-3000}"
echo "  API docs:   http://localhost:${CK_PORT:-3000}/docs"
echo "  API health: http://localhost:${CK_PORT:-3000}/api/health"
echo ""

case ",${active}," in
    *,auth,*)
        if ! grep -Eq '^CK_AUTH_ENABLED=true' .env; then
            echo "Note: the auth stack is running, but CK_AUTH_ENABLED is not set to true."
            echo "      Set CK_AUTH_ENABLED=true in .env, then: ./scripts/up.sh api"
            echo ""
        fi ;;
esac

case ",${active}," in
    *,gpu,*)
        if ! grep -Eq '^WITH_CUDA=true' .env; then
            echo "Note: GPU access is on, but WITH_CUDA is not true — torch will be CPU-only."
            echo "      Set WITH_CUDA=true in .env, then: ./scripts/up.sh --build"
            echo ""
        fi ;;
esac