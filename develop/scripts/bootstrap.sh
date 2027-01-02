#!/usr/bin/env bash
# One-time setup for the CorridorKey dev stack:
#   1. create .env from .env.example (if missing)
#   2. generate secrets (JWT keys, anon/service role keys)
#   3. build images and start the stack
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ ! -f .env ]]; then
    echo "Creating .env from .env.example..."
    cp .env.example .env
fi

echo "Generating secrets..."
./scripts/keys.sh --update-env

echo "Building images and starting the stack (first run may take a while)..."
./scripts/up.sh --build

web_port="$(awk -F= '/^WEB_PORT=/ {print $2}' .env | tail -1)"
ck_port="$(awk -F= '/^CK_PORT=/ {print $2}' .env | tail -1)"

echo ""
echo "Dev stack is up."
echo "  Frontend: http://localhost:${web_port:-5173}"
echo "  API:      http://localhost:${ck_port:-3000}"
echo ""
echo "Next steps:"
echo "  - Enable Supabase auth:  set CK_AUTH_ENABLED=true in .env, then ./scripts/up.sh --auth"
echo "  - Create an admin user:  ./scripts/admin.sh you@example.com '<password>'"
echo "  - Follow logs:           ./scripts/logs.sh -f"