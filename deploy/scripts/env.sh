# Sourced by the backup and restore scripts. Run them from the deploy folder.
#
# load_env NAME...: set the named variables the way docker compose reads them:
# the environment wins over .env, which wins over the older .env.supabase.
# The files are not run as shell code and no value is printed.
# ENV_UNREAD is set to 1 when the files could not be read.
load_env() {
  local files=() f all line name
  for f in .env.supabase .env; do
    if [ -f "$f" ]; then files+=(--env-file "$f"); fi
  done
  [ "${#files[@]}" -gt 0 ] || return 0
  # Compose warnings can quote parts of a password, so they are not shown.
  if ! all="$(echo 'services: {}' | docker compose -f - "${files[@]}" config --environment 2>/dev/null)"; then
    if [ -n "${POSTGRES_PASSWORD:-}" ]; then
      ENV_UNREAD=1
      echo "Warning: docker compose could not read .env. Using only the environment and the defaults for: $*" >&2
      return 0
    fi
    echo "Error: docker compose could not read .env. Check the file, and that Docker Compose is up to date." >&2
    return 1
  fi
  for name in "$@"; do
    while IFS= read -r line; do
      case "$line" in "$name="*) printf -v "$name" '%s' "${line#*=}" ;; esac
    done <<<"$all"
  done
}
