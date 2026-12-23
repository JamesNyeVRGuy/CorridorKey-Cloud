#!/usr/bin/env bash
# Generate secrets and write them to .env.
# Based on Supabase's official self-hosting generate-keys.sh:
# https://github.com/supabase/supabase/blob/master/docker/utils/generate-keys.sh
#
# Usage:
#   ./keys.sh              # generate and print keys only
#   ./keys.sh --update-env # print keys and write them to .env
set -euo pipefail
cd "$(dirname "$0")/.."

ENV_FILE=".env"

if ! command -v openssl >/dev/null 2>&1; then
    echo "Error: openssl is required but not found." >&2
    exit 1
fi

if [[ ! -f "$ENV_FILE" ]]; then
    echo "Error: $ENV_FILE not found — run ./scripts/bootstrap.sh first." >&2
    exit 1
fi

gen_hex() {
    openssl rand -hex "$1"
}

gen_base64() {
    openssl rand -base64 "$1"
}

base64_url_encode() {
    openssl enc -base64 -A | tr '+/' '-_' | tr -d '='
}

gen_token() {
    payload=$1
    payload_base64=$(printf %s "$payload" | base64_url_encode)
    header_base64=$(printf %s "$header" | base64_url_encode)
    signed_content="${header_base64}.${payload_base64}"
    signature=$(printf %s "$signed_content" | openssl dgst -binary -sha256 -hmac "$jwt_secret" | base64_url_encode)
    printf '%s' "${signed_content}.${signature}"
}

jwt_secret="$(gen_base64 30)"

# Used by gen_token()
header='{"alg":"HS256","typ":"JWT"}'
iat=$(date +%s)
exp=$((iat + 5 * 3600 * 24 * 365)) # 5 years

anon_payload="{\"role\":\"anon\",\"iss\":\"supabase\",\"iat\":$iat,\"exp\":$exp}"
service_role_payload="{\"role\":\"service_role\",\"iss\":\"supabase\",\"iat\":$iat,\"exp\":$exp}"

anon_key=$(gen_token "$anon_payload")
service_role_key=$(gen_token "$service_role_payload")

postgres_password=$(gen_hex 16)

echo ""
echo "JWT_SECRET=${jwt_secret}"
echo "GOTRUE_JWT_SECRET=${jwt_secret}"
echo ""
echo "ANON_KEY=${anon_key}"
echo "SERVICE_ROLE_KEY=${service_role_key}"
echo ""
echo "POSTGRES_PASSWORD=${postgres_password}"
echo ""

if [[ "${1:-}" != "--update-env" ]]; then
    echo "Keys generated. Pass --update-env to write them to $ENV_FILE."
    exit 0
fi

echo "Updating $ENV_FILE..."

sed -i \
    -e "s|^JWT_SECRET=.*$|JWT_SECRET=${jwt_secret}|" \
    -e "s|^GOTRUE_JWT_SECRET=.*$|GOTRUE_JWT_SECRET=${jwt_secret}|" \
    -e "s|^ANON_KEY=.*$|ANON_KEY=${anon_key}|" \
    -e "s|^SERVICE_ROLE_KEY=.*$|SERVICE_ROLE_KEY=${service_role_key}|" \
    -e "s|^POSTGRES_PASSWORD=.*$|POSTGRES_PASSWORD=${postgres_password}|" \
    "$ENV_FILE"

echo "Done."