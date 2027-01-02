#!/bin/bash
# CorridorKey database backup script (CRKY-29).
#
# Dumps the ck schema and Supabase auth schema to a compressed
# file. Run manually or via cron for scheduled backups.
#
# Usage:
#   ./backup-db.sh                    # backup to deploy/backups/
#   ./backup-db.sh /path/to/backups   # backup to custom directory
#   CK_BACKUP_RETAIN_DAYS=7 ./backup-db.sh  # custom retention
#
# Cron example (daily at 3am):
#   0 3 * * * /path/to/deploy/backup-db.sh >> /var/log/ck-backup.log 2>&1

set -euo pipefail
cd "$(dirname "$0")"

# Load env
source scripts/env.sh
load_env POSTGRES_PASSWORD POSTGRES_DB CK_DB_CONTAINER

# Optional internal override used by backup.sh.
PREFIX="ck_backup"
if [ "${1:-}" = "--prefix" ]; then
  PREFIX="${2:?--prefix needs a value}"
  shift 2
fi

BACKUP_DIR="${1:-./backups}"
RETAIN_DAYS="${CK_BACKUP_RETAIN_DAYS:-30}"
DB="${POSTGRES_DB:-corridorkey}"
PW="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD not set}"
CONTAINER="${CK_DB_CONTAINER:-deploy-supabase-db-1}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="${BACKUP_DIR}/${PREFIX}_${TIMESTAMP}.sql.gz"

mkdir -p "$BACKUP_DIR"

echo "[$(date)] Starting backup..."

# Write under another name first, so a failed run leaves no file that looks
# like a backup. With set -e it also stops before old backups are pruned.
PARTIAL="${BACKUP_FILE}.partial"
trap 'rm -f "$PARTIAL"' EXIT

# Dump the ck schema (app data) and auth schema (user accounts)
PGPASSWORD="$PW" docker exec -e PGPASSWORD "$CONTAINER" \
  pg_dump -U supabase_admin -d "$DB" \
  --strict-names --schema=ck --schema=auth \
  --no-owner --no-privileges \
  | gzip > "$PARTIAL"
mv "$PARTIAL" "$BACKUP_FILE"

SIZE=$(du -h "$BACKUP_FILE" | cut -f1)
echo "[$(date)] Backup complete: $BACKUP_FILE ($SIZE)"

# Prune old backups
PRUNED=0
find "$BACKUP_DIR" -name "${PREFIX}_*.sql.gz" -mtime "+${RETAIN_DAYS}" -delete -print | while read -r f; do
  echo "[$(date)] Pruned old backup: $f"
  PRUNED=$((PRUNED + 1))
done

TOTAL=$(find "$BACKUP_DIR" -name "${PREFIX}_*.sql.gz" | wc -l)
echo "[$(date)] Retained backups: $TOTAL (retention: ${RETAIN_DAYS} days)"
