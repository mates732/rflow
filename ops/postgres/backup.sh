#!/usr/bin/env bash
set -euo pipefail
umask 077

: "${PGSERVICE:?Set PGSERVICE to a protected libpq service-file entry}"
: "${BACKUP_DIR:?Set BACKUP_DIR to a private, off-repository backup directory}"

mkdir -p -m 700 -- "$BACKUP_DIR"
stamp="${BACKUP_TIMESTAMP:-$(date -u +%Y%m%dT%H%M%SZ)}"
if [[ ! "$stamp" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
    printf 'BACKUP_TIMESTAMP must use UTC YYYYMMDDTHHMMSSZ format\n' >&2
    exit 1
fi
destination="${BACKUP_DIR%/}/rflow-${stamp}.dump"
if [[ -e "$destination" ]]; then
    printf 'Refusing to overwrite existing backup: %s\n' "$destination" >&2
    exit 1
fi

temporary="$(mktemp "${BACKUP_DIR%/}/.rflow-backup.XXXXXX")"
trap 'rm -f -- "$temporary"' EXIT

pg_dump --format=custom --file="$temporary" "service=${PGSERVICE}"
pg_restore --list "$temporary" >/dev/null
if ! ln "$temporary" "$destination"; then
    printf 'Could not publish backup without overwriting: %s\n' "$destination" >&2
    exit 1
fi
rm -- "$temporary"
trap - EXIT
chmod 600 "$destination"
if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$destination"
else
    shasum -a 256 "$destination"
fi
