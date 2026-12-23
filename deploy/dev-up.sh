#!/bin/bash
# Start the full CorridorKey dev stack (Supabase + Web Server)
# Run from the deploy/ directory.
#
# Usage:
#   ./dev-up.sh              # rebuild and restart everything
#   ./dev-up.sh --no-build   # restart without rebuilding

set -e
cd "$(dirname "$0")"

# Single .env file contains all config (CK + Supabase).
# Legacy: also loads .env.supabase if it exists for backward compat.
if [ -f .env.supabase ]; then
  COMPOSE="docker compose -f docker-compose.dev.yml --env-file .env --env-file .env.supabase"
else
  COMPOSE="docker compose -f docker-compose.dev.yml --env-file .env"
fi

if [ ! -f .env ]; then
  echo "ERROR: .env not found in $(pwd). Copy .env.example and edit it:  cp .env.example .env" >&2
  exit 1
fi

# The web container runs as ${UID}:${GID} with rw host mounts; as root that would be uid 0.
if [ "$(id -u)" = 0 ]; then
  echo "ERROR: don't run dev-up.sh as root/with sudo (the web container would run as root with writable host mounts). Add your user to the docker group instead." >&2
  exit 1
fi

# compose maps the web container to ${UID}:${GID}; shells don't export these by default.
export UID; GID="${GID:-$(id -g)}"; export GID

# List host bind-mount sources of the web container exactly as compose resolves them
# (handles quotes, ~, ${HOME}, inline comments, shell overrides). Runs in a subshell
# via command substitution, so a failure here is reported through its exit status.
bind_sources() {
  local cfg
  cfg="$($COMPOSE config --format json)" || { echo "ERROR: 'docker compose config' failed; check .env" >&2; exit 1; }
  if command -v jq >/dev/null 2>&1; then
    printf '%s\n' "$cfg" | jq -r '.services["corridorkey-web"].volumes[]? | select(.type=="bind") | .source'
  elif command -v python3 >/dev/null 2>&1; then
    printf '%s\n' "$cfg" | python3 -I -c 'import json,sys
for v in json.load(sys.stdin)["services"]["corridorkey-web"].get("volumes") or []:
    if v.get("type") == "bind":
        print(v["source"])'
  else
    echo "WARNING: neither jq nor python3 found; not pre-creating bind-mount dirs (Docker may create them root-owned)" >&2
  fi
}

# Create bind-mount dirs as the current user so Docker doesn't create them root-owned (issue #10).
BIND_SOURCES="$(bind_sources)"
while IFS= read -r d; do
  [ -n "$d" ] || continue
  mkdir -p -- "$d" || { echo "ERROR: could not create $d. Create it yourself (mkdir -p \"$d\") or fix permissions on its parent." >&2; exit 1; }
  [ -w "$d" ] || echo "WARNING: $d is not writable by $(id -un); run: sudo chown -R $(id -u):$(id -g) \"$d\"" >&2
done < <(printf '%s\n' "$BIND_SOURCES")

# Ensure edge <-> API mTLS certificates exist (keeps ca.key out of containers).
cert_dir="${CK_EDGE_CERT_DIR:-$(awk -F= '/^CK_EDGE_CERT_DIR=/{v=substr($0,index($0,"=")+1); sub(/\r$/,"",v); last=v} END{print last}' .env 2>/dev/null)}"
cert_dir="${cert_dir:-./certs}"
if [ ! -f "$cert_dir/ca.crt" ] || [ ! -f "$cert_dir/edge-client.crt" ] || [ ! -f "$cert_dir/edge-client.key" ] || [ ! -f "$cert_dir/api-server.crt" ] || [ ! -f "$cert_dir/api-server.key" ]; then
  ../scripts/gen-edge-certs.sh --dir "$cert_dir"
fi

# Bring down existing containers first
$COMPOSE down --remove-orphans 2>/dev/null || true

# Start fresh — pass --build unless user explicitly passes --no-build
if [[ " $* " == *" --no-build "* ]]; then
  $COMPOSE up -d "$@"
else
  $COMPOSE up -d --build "$@"
fi

echo ""
# Print the host ports compose actually published (CK_PORT / STUDIO_PORT).
web_port="$($COMPOSE port caddy-edge 80 2>/dev/null | sed 's/.*://')" || true
studio_port="$($COMPOSE port supabase-studio 3000 2>/dev/null | sed 's/.*://')" || true
echo "CorridorKey:      http://localhost:${web_port:-3000}"
echo "Supabase Studio:  http://localhost:${studio_port:-54323}"
