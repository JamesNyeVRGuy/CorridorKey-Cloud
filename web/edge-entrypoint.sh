#!/bin/sh
# Sync the image's Next.js static assets into the shared edge volume while
# keeping recent assets from previous builds so cached pages still load.

set -u

log() {
    printf 'edge-entrypoint: %s\n' "$*" >&2
}

# Compose files from before CK_FILE_SITE_ADDRESS only pass CKWEB_FILE_BASE.
if [ -z "${CK_FILE_SITE_ADDRESS:-}" ]; then
    export CK_FILE_SITE_ADDRESS="${CKWEB_FILE_BASE:-http://files.disabled.invalid}"
fi

if [ "${CK_EDGE_STATIC:-true}" = "false" ]; then
    exec "$@"
fi

src=${CK_EDGE_STATIC_SRC:-/srv/static-image/_next/static}
dest=${CK_EDGE_STATIC_DEST:-/srv/static/_next/static}
while [ "$src" != "/" ] && [ "${src%/}" != "$src" ]; do src=${src%/}; done
while [ "$dest" != "/" ] && [ "${dest%/}" != "$dest" ]; do dest=${dest%/}; done

raw_hours=${CK_EDGE_STATIC_KEEP_HOURS-}
case "$raw_hours" in
    '')
        keep_hours=48
        ;;
    *[!0-9]*)
        log "Invalid CK_EDGE_STATIC_KEEP_HOURS='$raw_hours' (expected digits only); using 48"
        keep_hours=48
        ;;
    *)
        # Strip leading zeros so values like 08 are not parsed as octal.
        keep_hours=$raw_hours
        while [ "${keep_hours#0}" != "$keep_hours" ] && [ "$keep_hours" != "0" ]; do
            keep_hours=${keep_hours#0}
        done
        if [ "${#keep_hours}" -gt 9 ]; then
            log "CK_EDGE_STATIC_KEEP_HOURS='$raw_hours' is too large; using 48"
            keep_hours=48
        fi
        ;;
esac
keep_mins=$((keep_hours * 60))

sync_static() {
    if [ ! -d "$src" ]; then
        log "Source directory not found: $src; skipping static sync"
        return 1
    fi

    if ! mkdir -p "$dest"; then
        log "Cannot create static directory $dest; starting Caddy anyway"
        return 1
    fi

    probe="$dest/.ck-write-probe.${HOSTNAME:-edge}.$$"
    if ! ( : > "$probe" ) 2>/dev/null; then
        log "Static directory $dest is not writable; starting Caddy anyway"
        return 1
    fi
    rm -f -- "$probe"

    # Copy each file via a temp file + rename so concurrent readers never see
    # a truncated file, and refresh mtimes on files belonging to this image.
    if ! find "$src" -type f -exec sh -c '
        src=$1
        dest=$2
        shift 2
        rc=0
        for f in "$@"; do
            rel=${f#"$src"/}
            target="$dest/$rel"
            target_dir=${target%/*}
            if ! mkdir -p "$target_dir"; then
                rc=1
                continue
            fi
            if [ -f "$target" ] && cmp -s -- "$f" "$target"; then
                if ! touch -- "$target"; then
                    rc=1
                fi
            else
                tmp="$target_dir/.ck-tmp.${HOSTNAME:-edge}.$$"  # containers on one volume often share process ids
                if cp -f -- "$f" "$tmp" && touch -- "$tmp" && mv -f -- "$tmp" "$target"; then
                    :
                else
                    rm -f -- "$tmp"
                    rc=1
                fi
            fi
        done
        exit "$rc"
    ' _ "$src" "$dest" {} +; then
        log "Failed to copy one or more static files into $dest; continuing"
    fi

    # Delete expired files (never files from this image), then empty folders.
    if ! find "$dest" -type f -mmin "+$keep_mins" -exec sh -c '
        src=$1
        dest=$2
        shift 2
        rc=0
        for f in "$@"; do
            rel=${f#"$dest"/}
            if [ ! -e "$src/$rel" ]; then
                if ! rm -f -- "$f"; then
                    rc=1
                fi
            fi
        done
        exit "$rc"
    ' _ "$src" "$dest" {} +; then
        log "Failed to delete expired static files in $dest; continuing"
    fi

    if ! find "$dest" -mindepth 1 -type d -empty -delete; then
        log "Failed to remove empty static directories in $dest; continuing"
    fi
}

sync_static || true
exec "$@"
