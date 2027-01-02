#!/bin/bash
# CorridorKey database restore script (CRKY-29).
#
# Restores a backup created by backup-db.sh or backup.sh.
#
# WARNING: This replaces the application data (ck schema) and all user
# accounts (auth schema) with what is in the backup. Stop the API first.
#
# The ck schema is dropped and created again from the backup. The auth tables
# are kept, because the sign-in service owns them; only their rows are
# replaced. Everything happens in one transaction: if any step fails, the
# database stays as it was.
#
# Usage:
#   docker stop deploy-corridorkey-api-1
#   ./restore-db.sh backups/ck_backup_20260318_030000.sql.gz
#   ./restore-db.sh --yes <file>   # do not ask for confirmation

set -euo pipefail
cd "$(dirname "$0")"

USAGE="Usage: ./restore-db.sh [--yes] <backup-file.sql.gz>"
ASSUME_YES=0
BACKUP_FILE=""
for arg in "$@"; do
  case "$arg" in
    --yes) ASSUME_YES=1 ;;
    -*) echo "$USAGE" >&2; exit 1 ;;
    *)
      [ -z "$BACKUP_FILE" ] || { echo "Give one backup file only. $USAGE" >&2; exit 1; }
      BACKUP_FILE="$arg"
      ;;
  esac
done
[ -n "$BACKUP_FILE" ] || { echo "$USAGE" >&2; exit 1; }

# Check the whole file before touching the database.
if [ ! -f "$BACKUP_FILE" ] || [ ! -r "$BACKUP_FILE" ]; then
  echo "Error: Cannot read file: $BACKUP_FILE" >&2
  exit 1
fi
if ! gzip -t "$BACKUP_FILE"; then
  echo "Error: The backup file is damaged. Nothing was changed." >&2
  exit 1
fi
MARKS="$(gunzip -c "$BACKUP_FILE" | grep -E '^(CREATE SCHEMA [a-z_]+;|-- PostgreSQL database dump complete)' || true)"
for mark in 'CREATE SCHEMA auth;' 'CREATE SCHEMA ck;' '-- PostgreSQL database dump complete'; do
  if ! grep -qxF -- "$mark" <<<"$MARKS"; then
    echo "Error: This is not a complete backup from backup-db.sh or backup.sh. Nothing was changed." >&2
    exit 1
  fi
done
if grep -qxF 'CREATE SCHEMA storage;' <<<"$MARKS"; then
  echo "Error: This is an old full backup. Nothing was changed." >&2
  echo "Make a new backup with ./backup-db.sh or ./backup.sh, or restore this old file by hand into an empty database:" >&2
  echo "  PGPASSWORD=<password> docker exec -e PGPASSWORD <container> psql -U supabase_admin -d postgres -c 'CREATE DATABASE ck_restore;'" >&2
  echo "  gunzip -c '$BACKUP_FILE' | PGPASSWORD=<password> docker exec -i -e PGPASSWORD <container> psql -U supabase_admin -d ck_restore" >&2
  echo "Expect errors from Supabase extensions (pgsodium, vault, graphql_public, pg_net); check ck and auth afterwards." >&2
  exit 1
fi

source scripts/env.sh
load_env POSTGRES_PASSWORD POSTGRES_DB CK_DB_CONTAINER
# A restore must not fall back to a default target when .env names another one.
if [ "${ENV_UNREAD:-}" = 1 ] && { [ -z "${POSTGRES_DB:-}" ] || [ -z "${CK_DB_CONTAINER:-}" ]; }; then
  echo "Error: Fix .env, or also set POSTGRES_DB and CK_DB_CONTAINER in the environment. Nothing was changed." >&2
  exit 1
fi

DB="${POSTGRES_DB:-corridorkey}"
PW="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD not set}"
CONTAINER="${CK_DB_CONTAINER:-deploy-supabase-db-1}"

echo "WARNING: This will replace all application data and user accounts."
echo "Stop the API first, and keep it stopped until the restore has finished."
echo "Backup file: $BACKUP_FILE"
echo "Database:    $DB in container $CONTAINER"
if [ "$ASSUME_YES" != 1 ]; then
  REPLY=""
  read -p "Continue? [y/N] " -n 1 -r || true
  echo
  if [[ ! $REPLY =~ ^[Yy]$ ]]; then
    echo "Aborted."
    exit 1
  fi
fi

echo "[$(date)] Restoring from $BACKUP_FILE..."

# One explicit transaction: COMMIT is the last line, so a stream that is cut
# short changes nothing. (psql -1 would commit whatever had arrived.)
# set -e does not apply inside this function, because it is called from an
# "if": every step needs its own "|| return 1", or COMMIT is sent after a
# failed read.
restore_sql() {
  cat <<'SQL' || return 1
BEGIN;
SET LOCAL client_min_messages = warning;
DROP SCHEMA IF EXISTS ck CASCADE;
-- Set the live sign-in tables aside, so the backup can load its own copy.
ALTER SCHEMA auth RENAME TO auth_live;
SQL
  gunzip -c "$BACKUP_FILE" || return 1
  cat <<'SQL'
-- Move the rows from the loaded copy into the live tables. Their owners,
-- grants and links from other schemas stay as they are.
SET LOCAL session_replication_role = replica;
DO $restore$
DECLARE
  item record;
  cols text;
  vals text;
  missing text;
  found boolean;
BEGIN
  -- schema_migrations belongs to the installed sign-in service: keep it.
  FOR item IN SELECT tablename AS name FROM pg_catalog.pg_tables
      WHERE schemaname = 'auth_live' AND tablename <> 'schema_migrations' LOOP
    EXECUTE format('DELETE FROM auth_live.%I', item.name);
  END LOOP;

  FOR item IN SELECT tablename AS name FROM pg_catalog.pg_tables
      WHERE schemaname = 'auth' AND tablename <> 'schema_migrations' LOOP
    EXECUTE format('SELECT EXISTS (SELECT 1 FROM auth.%I)', item.name) INTO found;
    CONTINUE WHEN NOT found;

    SELECT string_agg(quote_ident(b.attname), ', ' ORDER BY b.attnum),
           string_agg(format('%I::text::%s', b.attname, format_type(l.atttypid, l.atttypmod)), ', ' ORDER BY b.attnum),
           string_agg(b.attname, ', ') FILTER (WHERE l.attname IS NULL)
      INTO cols, vals, missing
      FROM pg_catalog.pg_attribute b
      LEFT JOIN pg_catalog.pg_attribute l
        ON l.attrelid = to_regclass(format('auth_live.%I', item.name))
       AND l.attname = b.attname AND NOT l.attisdropped
     WHERE b.attrelid = format('auth.%I', item.name)::regclass
       AND b.attnum > 0 AND NOT b.attisdropped AND b.attgenerated = '';

    IF missing IS NOT NULL THEN
      RAISE EXCEPTION 'The database has no place for auth.% (%). Start the sign-in service once, with the same or a newer version than at backup time, then restore again.', item.name, missing;
    END IF;
    EXECUTE format('INSERT INTO auth_live.%I (%s) OVERRIDING SYSTEM VALUE SELECT %s FROM auth.%I', item.name, cols, vals, item.name);
  END LOOP;

  FOR item IN SELECT sequencename AS name FROM pg_catalog.pg_sequences WHERE schemaname = 'auth' LOOP
    CONTINUE WHEN to_regclass(format('auth_live.%I', item.name)) IS NULL;
    EXECUTE format('SELECT setval(%L, last_value, is_called) FROM auth.%I', format('auth_live.%I', item.name), item.name);
  END LOOP;
END
$restore$;
DROP SCHEMA auth CASCADE;
ALTER SCHEMA auth_live RENAME TO auth;

-- The backup has no grants, so set the ones for ck again.
GRANT ALL PRIVILEGES ON SCHEMA ck TO supabase_admin, postgres;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA ck TO supabase_admin, postgres;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA ck TO supabase_admin;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ck TO postgres;
ALTER DEFAULT PRIVILEGES IN SCHEMA ck GRANT ALL ON TABLES TO supabase_admin, postgres;
ALTER DEFAULT PRIVILEGES IN SCHEMA ck GRANT USAGE, SELECT ON SEQUENCES TO supabase_admin, postgres;
COMMIT;
SQL
}

if ! restore_sql | PGPASSWORD="$PW" docker exec -i -e PGPASSWORD "$CONTAINER" \
  psql -U supabase_admin -d "$DB" -v ON_ERROR_STOP=1 -q -o /dev/null; then
  echo "Error: Restore failed. The database was not changed." >&2
  exit 1
fi

echo "[$(date)] Restore complete. Start the API again."
