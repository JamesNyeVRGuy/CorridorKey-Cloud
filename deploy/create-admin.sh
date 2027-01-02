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

# Load env (supports both unified .env and legacy .env.supabase)
source .env 2>/dev/null || true
source .env.supabase 2>/dev/null || true

GOTRUE_PORT="${GOTRUE_PORT:-54324}"
POSTGRES_PORT="${POSTGRES_PORT:-54322}"
DB="${POSTGRES_DB:-corridorkey}"

# The sign-in service is published on SUPABASE_BIND_ADDR.
HOST="${SUPABASE_BIND_ADDR:-}"
HOST="${HOST%$'\r'}"
HOST="${HOST#\[}"
HOST="${HOST%\]}"
case "$HOST" in
  "" | 0.0.0.0) HOST="127.0.0.1" ;;
  ::) HOST="[::1]" ;;
  *:*) HOST="[$HOST]" ;;
esac
GOTRUE_URL="http://${HOST}:${GOTRUE_PORT}"

echo "Creating admin user: $EMAIL"

# curl with the service key. The key is read from a pipe so "ps" cannot show it.
service_curl() {
  curl -sS -H @<(printf 'Authorization: Bearer %s\n' "$SERVICE_ROLE_KEY") "$@"
}

# Show why the sign-in service refused. Prints only its error code and message.
show_error() {
  printf '%s' "$2" | PASSWORD="$PASSWORD" python3 -c '
import json, os, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    data = {}
if not isinstance(data, dict):
    data = {}
text = ": ".join(str(data[k]) for k in ("error_code", "msg") if data.get(k)) or "no error message in the reply"
print(sys.argv[1] + ": " + text.replace(os.environ["PASSWORD"], "***"), file=sys.stderr)
' "$1"
}

# Generate JSON using Python's encoder and pass it to curl over stdin, so quotes,
# backslashes and shell metacharacters in the credentials are handled safely.
admin_request() {
  export EMAIL PASSWORD
  python3 -c 'import json, os; print(json.dumps({"email": os.environ["EMAIL"], "password": os.environ["PASSWORD"], "email_confirm": True, "app_metadata": {"tier": "platform_admin"}}))' \
    | service_curl -X POST "${GOTRUE_URL}/admin/users" \
      -H "Content-Type: application/json" \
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
    USER_ID=$(service_curl "${GOTRUE_URL}/admin/users" \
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
      UPDATED=$(service_curl -X PUT "${GOTRUE_URL}/admin/users/${USER_ID}" \
        -H "Content-Type: application/json" \
        -d '{"app_metadata":{"tier":"platform_admin"}}')
      if echo "$UPDATED" | grep -q '"id"'; then
        echo "Updated user $USER_ID to platform_admin"
        echo ""
        echo "Admin user ready:"
        echo "  Email:    $EMAIL"
        echo "  Tier:     platform_admin"
        echo ""
        exit 0
      fi
      show_error "Could not update the user" "$UPDATED"
    else
      echo "Could not find user ID."
    fi
    echo "Falling back to SQL..."
  else
    show_error "Admin API failed" "$RESPONSE"
    echo "Falling back to signup + SQL..."
  fi
fi

# Fallback: direct signup + SQL tier update
RESPONSE=$(export EMAIL PASSWORD; python3 -c 'import json, os; print(json.dumps({"email": os.environ["EMAIL"], "password": os.environ["PASSWORD"]}))' \
  | curl -sS -X POST "${GOTRUE_URL}/signup" \
    -H "Content-Type: application/json" -d @-)

if echo "$RESPONSE" | grep -q "access_token"; then
  USER_ID=$(echo "$RESPONSE" | python3 -c "import sys,json; print(json.load(sys.stdin)['user']['id'])")
  echo "User created via signup: $USER_ID"
else
  show_error "Signup failed" "$RESPONSE"
  echo "If the user already exists, setting tier via SQL..."
fi

# Set platform_admin tier via SQL. psql quotes the e-mail itself (:'email'), and
# takes the password from the environment so "ps" cannot show it.
RESULT=$(PGPASSWORD="$POSTGRES_PASSWORD" docker exec -i -e PGPASSWORD deploy-supabase-db-1 \
  psql -U supabase_admin -d "$DB" -v ON_ERROR_STOP=1 -v email="$EMAIL" 2>&1 <<'SQL'
UPDATE auth.users SET raw_app_meta_data = raw_app_meta_data || '{"tier": "platform_admin"}'::jsonb WHERE lower(email) = lower(:'email');
SQL
) || { printf '%s\n' "$RESULT" >&2; echo "No admin user was set up." >&2; exit 1; }
if ! printf '%s\n' "$RESULT" | grep -q '^UPDATE [1-9]'; then
  echo "No admin user was set up: there is no account for $EMAIL." >&2
  exit 1
fi

echo ""
echo "Admin user ready:"
echo "  Email:    $EMAIL"
echo "  Tier:     platform_admin"
echo ""
echo "Change your password after first login!"
