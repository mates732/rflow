#!/usr/bin/env bash
set -euo pipefail
umask 077

: "${PGSERVICE:?Set PGSERVICE to a protected libpq service-file entry}"
: "${BACKUP_DIR:?Set BACKUP_DIR to a private local staging directory}"
: "${RESTIC_REPOSITORY:?Set RESTIC_REPOSITORY to an encrypted off-host repository}"
: "${RESTIC_PASSWORD_FILE:?Set RESTIC_PASSWORD_FILE to a protected password file}"

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
dump="${BACKUP_DIR%/}/rflow-${stamp}.dump"
PGSERVICE="$PGSERVICE" BACKUP_DIR="$BACKUP_DIR" BACKUP_TIMESTAMP="$stamp" \
    bash "$(dirname "$0")/backup.sh"

restic backup --no-cache --tag rflow "$dump"
restic forget --no-cache --tag rflow \
    --keep-daily 7 --keep-weekly 4 --keep-monthly 12 --prune
rm -- "$dump"
