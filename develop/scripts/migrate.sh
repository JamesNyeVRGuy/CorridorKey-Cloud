#!/usr/bin/env bash
# Run database migrations manually.
#
# The API also auto-migrates on startup when CK_MIGRATION_URL is set,
# so this is only needed for explicit control (e.g. after editing models).
set -euo pipefail
cd "$(dirname "$0")/.."

docker compose exec -T api /app/.venv/bin/python -m web.api.migrate