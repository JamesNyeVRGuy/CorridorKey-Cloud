#!/bin/bash
# CorridorKey database backup script (CRKY-111)
#
# Usage: ./backup.sh
# Cron:  0 */6 * * * /path/to/backup.sh >> /var/log/ck-backup.log 2>&1
#
# Writes the same backup format as backup-db.sh (ck and auth schemas),
# with this script's defaults: /var/backups/corridorkey (or CK_BACKUP_DIR),
# 7-day retention, and corridorkey_<time>.sql.gz names.

set -euo pipefail

# A relative CK_BACKUP_DIR stays relative to where you run this from.
BACKUP_DIR="${CK_BACKUP_DIR:-/var/backups/corridorkey}"
if [[ "$BACKUP_DIR" != /* ]]; then
  BACKUP_DIR="${PWD%/}/$BACKUP_DIR"
fi

CK_BACKUP_RETAIN_DAYS="${CK_BACKUP_RETAIN_DAYS:-7}" \
  exec bash "$(dirname "$0")/backup-db.sh" --prefix corridorkey "$BACKUP_DIR"
