#!/bin/bash
# Start CorridorKey in production mode (pre-built images + Supabase auth)
#
# Usage:
#   ./prod-up.sh                    # start all services
#   ./prod-up.sh --with-monitoring  # include Prometheus + Grafana + Loki
#   ./prod-up.sh --with-tls         # include Caddy for HTTPS
#   ./prod-up.sh --with-monitoring --with-tls  # both
#   ./prod-up.sh --no-gpu           # server without an NVIDIA GPU (nodes do the keying)

set -e
cd "$(dirname "$0")"

if [ ! -f .env ]; then
    echo "Error: .env file not found. Copy .env.example and edit it:"
    echo "  cp .env.example .env"
    exit 1
fi

# Base compose files
COMPOSE_FILES="-f docker-compose.supabase.yml -f docker-compose.web.yml"

# Server without an NVIDIA GPU
if [[ " $* " == *" --no-gpu "* ]]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose.no-gpu.yml"
    echo "Starting without a GPU on this server (jobs need nodes)"
fi

# Optional monitoring stack
if [[ " $* " == *" --with-monitoring "* ]]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose.monitoring.yml"
    echo "Including monitoring stack (Prometheus + Grafana + Loki)"
fi

# Optional TLS/HTTPS via Caddy
if [[ " $* " == *" --with-tls "* ]]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose.caddy.yml"
    echo "Including Caddy public TLS (set CK_DOMAIN in .env; binds ports 80 and 443)"
fi

COMPOSE="docker compose $COMPOSE_FILES --env-file .env"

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

# Create bind-mount dirs before compose does so Docker doesn't create them root-owned (issue #10).
# The web container runs as uid 1000 (web/Dockerfile.web), so that must own them.
BIND_SOURCES="$(bind_sources)"
DEPLOY_DIR="$(pwd -P)"
dir_owner() {  # numeric owner uid: GNU stat, falling back to ls parsing (macOS)
  stat -c %u -- "$1" 2>/dev/null || ls -nd -- "$1" | awk '{print $3}'
}
while IFS= read -r d; do
  [ -n "$d" ] || continue
  case "$d" in
    /*) ;;
    *) echo "WARNING: skipping non-absolute bind source: $d" >&2; continue ;;
  esac
  case "$d" in
    *[[:cntrl:]]*) echo "WARNING: skipping bind source containing control characters" >&2; continue ;;
  esac
  # As root, only create/chown inside the deploy dir: .env is user-writable and must not
  # be able to make root create or chown arbitrary paths.
  inside=0
  real="$(realpath -m -- "$d" 2>/dev/null)" || real=""
  case "$real" in "$DEPLOY_DIR"/*) inside=1 ;; esac
  if [ "$(id -u)" = 0 ] && [ "$inside" = 0 ]; then
    echo "WARNING: $d is outside $DEPLOY_DIR; not creating or chowning it as root. Create it manually: mkdir -p \"$d\" && chown 1000:1000 \"$d\"" >&2
    continue
  fi
  existed=0; [ -e "$d" ] && existed=1
  mkdir -p -- "$d" || { echo "ERROR: could not create $d. Create it yourself (mkdir -p \"$d\") or fix permissions on its parent." >&2; exit 1; }
  if [ "$existed" = 0 ] && [ "$(id -u)" = 0 ]; then
    if [ -d "$d" ] && [ ! -L "$d" ]; then
      chown -h 1000:1000 -- "$d" || { echo "ERROR: could not chown $d to 1000:1000 (the web container runs as uid 1000)" >&2; exit 1; }
    else
      echo "WARNING: $d is not a plain directory; not chowning it" >&2
    fi
    continue
  fi
  owner="$(dir_owner "$d")"
  if [ "$owner" != 1000 ]; then
    echo "WARNING: $d is owned by uid $owner but the web container runs as uid 1000; run: sudo chown -R 1000:1000 \"$d\"" >&2
  fi
done < <(printf '%s\n' "$BIND_SOURCES")

# Ensure edge <-> API mTLS certificates exist. Only checks deployed files so
# production hosts can keep ca.key offline after issuing certs.
cert_dir="${CK_EDGE_CERT_DIR:-$(awk -F= '/^CK_EDGE_CERT_DIR=/{v=substr($0,index($0,"=")+1); sub(/\r$/,"",v); last=v} END{print last}' .env 2>/dev/null)}"
cert_dir="${cert_dir:-./certs}"
if [ ! -f "$cert_dir/ca.crt" ] || [ ! -f "$cert_dir/edge-client.crt" ] || [ ! -f "$cert_dir/edge-client.key" ] || [ ! -f "$cert_dir/api-server.crt" ] || [ ! -f "$cert_dir/api-server.key" ]; then
    ../scripts/gen-edge-certs.sh --dir "$cert_dir"
fi

# Pull latest images
echo "Pulling images..."
$COMPOSE pull

# Start
echo "Starting services..."
$COMPOSE up -d

echo ""
echo "CorridorKey:  http://localhost:${CK_PORT:-3000}"
echo ""
echo "First time? Run: ./create-admin.sh"
