#!/bin/bash
# Create the initial platform admin user in Supabase.
# Run from the deploy/ directory after ./dev-up.sh
#
# Usage: ./create-admin.sh <email> <password>
# If run in a terminal, omitting the password prompts for it without echo.

set -e
cd "$(dirname "$0")"

usage() { echo "Usage: ./create-admin.sh <email> <password>" >&2; }
if [ "$#" -lt 1 ]; then usage; exit 2; fi
EMAIL="$1"
PASSWORD="${2:-}"
if [ -z "$PASSWORD" ]; then
  if [ ! -t 0 ]; then usage; exit 2; fi
  read -r -s -p "Password: " PASSWORD; echo >&2
  read -r -s -p "Confirm password: " PASSWORD_CONFIRM; echo >&2
  if [ "$PASSWORD" != "$PASSWORD_CONFIRM" ]; then
    echo "Passwords do not match." >&2
    exit 2
  fi
fi
if [ -z "$PASSWORD" ]; then usage; exit 2; fi

# Load env (supports both unified .env and legacy .env.supabase)
source .env 2>/dev/null || true
source .env.supabase 2>/dev/null || true

GOTRUE_PORT="${GOTRUE_PORT:-54324}"
POSTGRES_PORT="${POSTGRES_PORT:-54322}"
DB="${POSTGRES_DB:-corridorkey}"

echo "Creating admin user: $EMAIL"

# Generate JSON using Python's encoder and pass it to curl over stdin, so quotes,
# backslashes and shell metacharacters in the credentials are handled safely.
admin_request() {
  export EMAIL PASSWORD
  python3 -c 'import json, os; print(json.dumps({"email": os.environ["EMAIL"], "password": os.environ["PASSWORD"], "email_confirm": True, "app_metadata": {"tier": "platform_admin"}}))' \
    | curl -s -X POST "http://127.0.0.1:${GOTRUE_PORT}/admin/users" \
      -H "Content-Type: application/json" \
      -H "Authorization: Bearer ${SERVICE_ROLE_KEY}" \
      -d @-
}

# Step 1: Create user via GoTrue admin API (works even with DISABLE_SIGNUP=true)
if [ -n "$SERVICE_ROLE_KEY" ]; then
  echo "Using GoTrue admin API (service role key)..."
  RESPONSE=$(admin_request)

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
    USER_ID=$(curl -s "http://127.0.0.1:${GOTRUE_PORT}/admin/users" \
      -H "Authorization: Bearer ${SERVICE_ROLE_KEY}" \
      | python3 -c "
import sys, json
data = json.load(sys.stdin)
users = data.get('users', data) if isinstance(data, dict) else data
for u in users:
    if u.get('email') == '${EMAIL}':
        print(u['id'])
        break
" 2>/dev/null)
    if [ -n "$USER_ID" ]; then
      curl -s -X PUT "http://127.0.0.1:${GOTRUE_PORT}/admin/users/${USER_ID}" \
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
    echo "Admin API failed (response omitted)."
    echo "Falling back to signup + SQL..."
  fi
fi

# Fallback: direct signup + SQL tier update
RESPONSE=$(export EMAIL PASSWORD; python3 -c 'import json, os; print(json.dumps({"email": os.environ["EMAIL"], "password": os.environ["PASSWORD"]}))' \
  | curl -s -X POST "http://127.0.0.1:${GOTRUE_PORT}/signup" \
    -H "Content-Type: application/json" -d @-)

if echo "$RESPONSE" | grep -q "access_token"; then
  USER_ID=$(echo "$RESPONSE" | python3 -c "import sys,json; print(json.load(sys.stdin)['user']['id'])")
  echo "User created via signup: $USER_ID"
else
  echo "Signup failed (response omitted)."
  echo "If the user already exists, setting tier via SQL..."
fi

# Set platform_admin tier via SQL
docker exec -e PGPASSWORD="$POSTGRES_PASSWORD" deploy-supabase-db-1 \
  psql -U supabase_admin -d "$DB" -c \
  "UPDATE auth.users SET raw_app_meta_data = raw_app_meta_data || '{\"tier\": \"platform_admin\"}'::jsonb WHERE email = '${EMAIL}';" 2>&1

echo ""
echo "Admin user ready:"
echo "  Email:    $EMAIL"
echo "  Tier:     platform_admin"
echo ""
echo "Change your password after first login!"
