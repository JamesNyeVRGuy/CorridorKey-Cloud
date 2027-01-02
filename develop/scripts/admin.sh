#!/bin/bash
# Create the initial platform admin user (Supabase GoTrue).
# Requires the auth stack to be running: ./scripts/up.sh --auth
#
# Usage: ./admin.sh <email> <password>
# If run in a terminal, omitting the password prompts for it without echo.
#
# Adapted from deploy/create-admin.sh: reads develop/.env and reaches the
# database through docker compose (no container-name guessing).

set -e
cd "$(dirname "$0")/.."

usage() { echo "Usage: ./admin.sh <email> <password>" >&2; }
if [ "$#" -lt 1 ]; then usage; exit 2; fi
EMAIL="$1"
PASSWORD="${2:-}"
if [ -z "$PASSWORD" ]; then
  if [ ! -t 0 ]; then usage; exit 2; fi
  IFS= read -r -s -p "Password: " PASSWORD; echo >&2
  IFS= read -r -s -p "Confirm password: " PASSWORD_CONFIRM; echo >&2
  if [ "$PASSWORD" != "$PASSWORD_CONFIRM" ]; then
    echo "Passwords do not match." >&2
    exit 2
  fi
fi
if [ -z "$PASSWORD" ]; then usage; exit 2; fi
# Same minimum as the site. The admin API of the sign-in service does not check it.
if [ "${#PASSWORD}" -lt 8 ]; then
  echo "Password must be at least 8 characters." >&2
  exit 2
fi

# Load env
source .env 2>/dev/null || true

GOTRUE_PORT="${GOTRUE_PORT:-54324}"
DB="${POSTGRES_DB:-corridorkey}"

echo "Creating admin user: $EMAIL"

# The GoTrue admin API is required for user creation — fail early if the
# auth stack is not up.
if ! curl -s -o /dev/null --max-time 5 "http://localhost:${GOTRUE_PORT}/health"; then
    echo "Error: cannot reach GoTrue at http://localhost:${GOTRUE_PORT}." >&2
    echo "Start the auth stack first: ./scripts/up.sh --auth" >&2
    exit 1
fi

# Step 1: Create user via GoTrue admin API (works even with DISABLE_SIGNUP=true)
if [ -n "$SERVICE_ROLE_KEY" ]; then
  echo "Using GoTrue admin API (service role key)..."
  RESPONSE=$(EMAIL="$EMAIL" PASSWORD="$PASSWORD" python3 -c 'import json, os; print(json.dumps({"email": os.environ["EMAIL"], "password": os.environ["PASSWORD"], "email_confirm": True, "app_metadata": {"tier": "platform_admin"}}))' \
    | curl -s -X POST "http://localhost:${GOTRUE_PORT}/admin/users" \
      -H "Content-Type: application/json" \
      -H "Authorization: Bearer ${SERVICE_ROLE_KEY}" \
      -d @-)

  if echo "$RESPONSE" | grep -q '"id"'; then
    USER_ID=$(echo "$RESPONSE" | python3 -c "import sys,json; print(json.load(sys.stdin)['id'])")
    echo "User created with admin API: $USER_ID"
    echo ""
    echo "Admin user ready:"
    echo "  Email:    $EMAIL"
    echo "  Tier:     platform_admin"
    echo ""
    echo "Change your password after first login!"
    exit 0
  elif echo "$RESPONSE" | grep -q "email_exists"; then
    echo "User already exists — updating tier via admin API..."
    # Get user ID by listing users
    USER_ID=$(curl -s "http://localhost:${GOTRUE_PORT}/admin/users" \
      -H "Authorization: Bearer ${SERVICE_ROLE_KEY}" \
      | EMAIL="$EMAIL" python3 -c '
import json, os, sys
data = json.load(sys.stdin)
users = data.get("users", data) if isinstance(data, dict) else data
for u in users:
    if (u.get("email") or "").lower() == os.environ["EMAIL"].lower():
        print(u["id"])
        break
' 2>/dev/null) || true
    if [ -n "$USER_ID" ]; then
      curl -s -X PUT "http://localhost:${GOTRUE_PORT}/admin/users/${USER_ID}" \
        -H "Content-Type: application/json" \
        -H "Authorization: Bearer ${SERVICE_ROLE_KEY}" \
        -d "{\"app_metadata\":{\"tier\":\"platform_admin\"}}" > /dev/null
      echo "Updated user $USER_ID to platform_admin"
      echo ""
      echo "Admin user ready:"
      echo "  Email:    $EMAIL"
      echo "  Tier:     platform_admin"
      echo ""
      exit 0
    fi
    echo "Could not find user ID — falling back to SQL..."
  else
    echo "Admin API failed: $RESPONSE"
    echo "Falling back to signup + SQL..."
  fi
fi

# Fallback: direct signup + SQL tier update
RESPONSE=$(EMAIL="$EMAIL" PASSWORD="$PASSWORD" python3 -c 'import json, os; print(json.dumps({"email": os.environ["EMAIL"], "password": os.environ["PASSWORD"]}))' \
  | curl -s -X POST "http://localhost:${GOTRUE_PORT}/signup" \
    -H "Content-Type: application/json" \
    -d @-)

if echo "$RESPONSE" | grep -q "access_token"; then
  USER_ID=$(echo "$RESPONSE" | python3 -c "import sys,json; print(json.load(sys.stdin)['user']['id'])")
  echo "User created via signup: $USER_ID"
else
  echo "Signup response: $RESPONSE"
  echo "If the user already exists, setting tier via SQL..."
fi

# Set platform_admin tier via SQL (through compose). psql quotes the e-mail itself (:'email').
docker compose exec -T db env PGPASSWORD="$POSTGRES_PASSWORD" \
  psql -U supabase_admin -d "$DB" -v ON_ERROR_STOP=1 -v email="$EMAIL" 2>&1 <<'SQL'
UPDATE auth.users SET raw_app_meta_data = raw_app_meta_data || '{"tier": "platform_admin"}'::jsonb WHERE lower(email) = lower(:'email');
SQL

echo ""
echo "Admin user ready:"
echo "  Email:    $EMAIL"
echo "  Tier:     platform_admin"
echo ""
echo "Change your password after first login!"