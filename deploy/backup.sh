#!/bin/bash
# CorridorKey database backup script (CRKY-111)
#
# Usage: ./backup.sh
# Cron:  0 */6 * * * /path/to/backup.sh >> /var/log/ck-backup.log 2>&1
#
# Backs up Supabase Postgres to a timestamped SQL file.
# Retains the last 7 days of backups. Older files are deleted.

set -euo pipefail

# A relative CK_BACKUP_DIR stays relative to where you run this from.
START_DIR="$PWD"
cd "$(dirname "$0")"
source scripts/env.sh
load_env POSTGRES_PASSWORD POSTGRES_DB CK_DB_CONTAINER
cd "$START_DIR"

BACKUP_DIR="${CK_BACKUP_DIR:-/var/backups/corridorkey}"
RETAIN_DAYS="${CK_BACKUP_RETAIN_DAYS:-7}"
DB_CONTAINER="${CK_DB_CONTAINER:-deploy-supabase-db-1}"
DB="${POSTGRES_DB:-corridorkey}"
PW="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD not set}"

TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="${BACKUP_DIR}/corridorkey_${TIMESTAMP}.sql.gz"

mkdir -p "$BACKUP_DIR"

echo "[$(date)] Starting backup..."

# Write under another name first, so a failed run leaves no file that looks
# like a backup. With set -e it also stops before old backups are deleted.
PARTIAL="${BACKUP_FILE}.partial"
trap 'rm -f "$PARTIAL"' EXIT

# Dump via docker exec (works without exposing Postgres port)
PGPASSWORD="$PW" docker exec -e PGPASSWORD "$DB_CONTAINER" \
  pg_dump -U supabase_admin -d "$DB" --clean --if-exists \
  | gzip > "$PARTIAL"
mv "$PARTIAL" "$BACKUP_FILE"

SIZE=$(du -h "$BACKUP_FILE" | cut -f1)
echo "[$(date)] Backup complete: $BACKUP_FILE ($SIZE)"

# Clean up old backups
find "$BACKUP_DIR" -name "corridorkey_*.sql.gz" -mtime "+$RETAIN_DAYS" -delete
REMAINING=$(find "$BACKUP_DIR" -name "corridorkey_*.sql.gz" | wc -l)
echo "[$(date)] Retained $REMAINING backup(s) (${RETAIN_DAYS}-day retention)"
