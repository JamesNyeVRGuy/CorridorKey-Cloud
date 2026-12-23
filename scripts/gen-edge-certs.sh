#!/bin/sh
# Generate a private CA and leaf certificates for mTLS between caddy-edge and
# the CorridorKey API.
#
# Output directory: ${CK_EDGE_CERT_DIR:-deploy/certs} (override with --dir).
#
# Files created:
#   ca.key / ca.crt                 Private EC P-256 CA (~10 years). Keep ca.key
#                                   offline in production after issuing certs.
#   edge-client.key / .crt          Client cert for caddy-edge (CN=caddy-edge,
#                                   extendedKeyUsage=clientAuth, ~1 year).
#   api-server.key / .crt           Server cert for the API (CN=corridorkey-api,
#                                   SAN=DNS:corridorkey-api,
#                                   extendedKeyUsage=serverAuth, ~1 year).
#
# Usage:
#   ./scripts/gen-edge-certs.sh                 # create certs if missing (idempotent)
#   ./scripts/gen-edge-certs.sh --dir /path     # target directory
#   ./scripts/gen-edge-certs.sh --force         # regenerate leaf certs (reuse CA)
#   ./scripts/gen-edge-certs.sh --force-ca      # regenerate CA and both leaf certs
#
# Environment overrides:
#   CK_EDGE_CERT_DIR   Output directory (default: deploy/certs)
#   CK_EDGE_CA_DAYS    CA lifetime in days (default: 3650)
#   CK_EDGE_LEAF_DAYS  Leaf cert lifetime in days (default: 365)

set -eu

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CERT_DIR="${CK_EDGE_CERT_DIR:-${REPO_ROOT}/deploy/certs}"
CA_DAYS="${CK_EDGE_CA_DAYS:-3650}"
LEAF_DAYS="${CK_EDGE_LEAF_DAYS:-365}"
FORCE_LEAF=0
FORCE_CA=0

usage() {
    cat <<'EOF'
Usage: gen-edge-certs.sh [--dir PATH] [--force] [--force-ca] [-h|--help]

Options:
  --dir PATH   Output directory (default: $CK_EDGE_CERT_DIR or deploy/certs)
  --force      Overwrite existing leaf certs (reuses existing CA if present)
  --force-ca   Overwrite CA and both leaf certs
  -h, --help   Show this help text
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dir)
            if [ "$#" -lt 2 ]; then
                echo "ERROR: --dir requires a path argument" >&2
                exit 1
            fi
            CERT_DIR="$2"
            shift 2
            ;;
        --dir=*)
            CERT_DIR="${1#--dir=}"
            shift
            ;;
        --force)
            FORCE_LEAF=1
            shift
            ;;
        --force-ca)
            FORCE_CA=1
            FORCE_LEAF=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if ! command -v openssl >/dev/null 2>&1; then
    echo "ERROR: openssl is required to generate mTLS certificates" >&2
    exit 1
fi

CA_KEY="${CERT_DIR}/ca.key"
CA_CRT="${CERT_DIR}/ca.crt"
EDGE_KEY="${CERT_DIR}/edge-client.key"
EDGE_CRT="${CERT_DIR}/edge-client.crt"
API_KEY="${CERT_DIR}/api-server.key"
API_CRT="${CERT_DIR}/api-server.crt"

ALL_FILES="$CA_KEY $CA_CRT $EDGE_KEY $EDGE_CRT $API_KEY $API_CRT"

all_exist=1
any_exist=0
for f in $ALL_FILES; do
    if [ -e "$f" ]; then
        any_exist=1
    else
        all_exist=0
    fi
done

if [ "$FORCE_LEAF" -eq 0 ]; then
    if [ "$all_exist" -eq 1 ]; then
        echo "mTLS certificates already exist in ${CERT_DIR}; leaving unchanged (pass --force to rotate leaf certs, --force-ca to rotate the CA)."
        exit 0
    fi
    if [ "$any_exist" -eq 1 ]; then
        echo "ERROR: partial certificate set found in ${CERT_DIR}; refusing to overwrite without --force." >&2
        for f in $ALL_FILES; do
            if [ -e "$f" ]; then
                echo "  present: $(basename "$f")" >&2
            else
                echo "  missing: $(basename "$f")" >&2
            fi
        done
        exit 1
    fi
fi

# When rotating leaf certs only, require both CA files (or neither, so a fresh CA is made).
need_ca=0
if [ "$FORCE_CA" -eq 1 ]; then
    need_ca=1
elif [ ! -e "$CA_KEY" ] && [ ! -e "$CA_CRT" ]; then
    need_ca=1
elif [ ! -e "$CA_KEY" ] || [ ! -e "$CA_CRT" ]; then
    echo "ERROR: incomplete CA in ${CERT_DIR} (need both ca.key and ca.crt, or pass --force-ca to regenerate the CA)." >&2
    exit 1
fi

umask 077
mkdir -p "$CERT_DIR"

TMPDIR="$(mktemp -d)"
trap 'rm -rf "$TMPDIR"' EXIT INT TERM

if [ "$need_ca" -eq 1 ]; then
    cat >"${TMPDIR}/ca.cnf" <<'EOF'
[req]
distinguished_name = dn
x509_extensions = v3_ca
prompt = no

[dn]
CN = CorridorKey Edge CA

[v3_ca]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
EOF
    openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:prime256v1 \
        -out "${TMPDIR}/ca.key" >/dev/null 2>&1
    openssl req -new -x509 -sha256 -days "$CA_DAYS" \
        -key "${TMPDIR}/ca.key" \
        -config "${TMPDIR}/ca.cnf" \
        -out "${TMPDIR}/ca.crt" >/dev/null 2>&1
    SIGN_CA_KEY="${TMPDIR}/ca.key"
    SIGN_CA_CRT="${TMPDIR}/ca.crt"
else
    SIGN_CA_KEY="$CA_KEY"
    SIGN_CA_CRT="$CA_CRT"
fi

# Client cert for caddy-edge (clientAuth EKU only).
cat >"${TMPDIR}/edge-client.ext" <<'EOF'
basicConstraints = CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = clientAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
EOF
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:prime256v1 \
    -out "${TMPDIR}/edge-client.key" >/dev/null 2>&1
openssl req -new -sha256 \
    -key "${TMPDIR}/edge-client.key" \
    -subj "/CN=caddy-edge" \
    -out "${TMPDIR}/edge-client.csr" >/dev/null 2>&1
openssl x509 -req -sha256 -days "$LEAF_DAYS" \
    -in "${TMPDIR}/edge-client.csr" \
    -CA "$SIGN_CA_CRT" -CAkey "$SIGN_CA_KEY" \
    -CAserial "${TMPDIR}/ca.srl" -CAcreateserial \
    -extfile "${TMPDIR}/edge-client.ext" \
    -out "${TMPDIR}/edge-client.crt" >/dev/null 2>&1

# Server cert for corridorkey-api (serverAuth EKU only).
cat >"${TMPDIR}/api-server.ext" <<'EOF'
basicConstraints = CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:corridorkey-api
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
EOF
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:prime256v1 \
    -out "${TMPDIR}/api-server.key" >/dev/null 2>&1
openssl req -new -sha256 \
    -key "${TMPDIR}/api-server.key" \
    -subj "/CN=corridorkey-api" \
    -out "${TMPDIR}/api-server.csr" >/dev/null 2>&1
openssl x509 -req -sha256 -days "$LEAF_DAYS" \
    -in "${TMPDIR}/api-server.csr" \
    -CA "$SIGN_CA_CRT" -CAkey "$SIGN_CA_KEY" \
    -CAserial "${TMPDIR}/ca.srl" \
    -extfile "${TMPDIR}/api-server.ext" \
    -out "${TMPDIR}/api-server.crt" >/dev/null 2>&1

if [ "$need_ca" -eq 1 ]; then
    mv "${TMPDIR}/ca.key" "$CA_KEY"
    mv "${TMPDIR}/ca.crt" "$CA_CRT"
    chmod 600 "$CA_KEY"
    chmod 644 "$CA_CRT"
fi

mv "${TMPDIR}/edge-client.key" "$EDGE_KEY"
mv "${TMPDIR}/edge-client.crt" "$EDGE_CRT"
mv "${TMPDIR}/api-server.key" "$API_KEY"
mv "${TMPDIR}/api-server.crt" "$API_CRT"
chmod 600 "$EDGE_KEY" "$API_KEY"
chmod 644 "$EDGE_CRT" "$API_CRT"

# The API container runs as uid 1000 (appuser), so its private key must be
# readable by that uid. Caddy runs as root and can read edge-client.key as is.
API_UID="${CK_API_UID:-1000}"
if [ "$(id -u)" -eq 0 ]; then
    chown "${API_UID}:${API_UID}" "$API_KEY"
elif [ "$(id -u)" -ne "$API_UID" ]; then
    echo "WARNING: api-server.key is owned by uid $(id -u), but the API container runs as uid ${API_UID}." >&2
    echo "         Run: sudo chown ${API_UID}:${API_UID} ${API_KEY}  (or re-run this script as root)." >&2
fi

if [ "$need_ca" -eq 1 ]; then
    echo "Generated mTLS CA and leaf certificates in ${CERT_DIR}:"
    echo "  CA:          ca.key (600, keep offline in production), ca.crt (${CA_DAYS}d)"
else
    echo "Rotated mTLS leaf certificates in ${CERT_DIR} using existing CA:"
fi
echo "  Edge client: edge-client.key (600), edge-client.crt (CN=caddy-edge, clientAuth, ${LEAF_DAYS}d)"
echo "  API server:  api-server.key (600), api-server.crt (CN=corridorkey-api, SAN=DNS:corridorkey-api, serverAuth, ${LEAF_DAYS}d)"
