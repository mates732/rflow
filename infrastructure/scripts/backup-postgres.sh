#!/bin/bash
set -euo pipefail

# R FLOW PostgreSQL Backup Script
# Usage: backup-postgres.sh

ENV_FILE="/opt/rflow/infrastructure/docker/compose/.env"
BACKUP_DIR="/opt/rflow/backups/db/postgres"
LOG_FILE="/opt/rflow/logs/app/backup-postgres.log"
LOCK_FILE="/tmp/rflow-backup-postgres.lock"

# Load environment variables safely
if [ ! -f "$ENV_FILE" ]; then
    echo "ERROR: .env file not found at $ENV_FILE" >&2
    exit 1
fi

# Source only required variables (no secrets in output)
set -a
source "$ENV_FILE"
set +a

if [ -z "${POSTGRES_DB:-}" ] || [ -z "${POSTGRES_USER:-}" ] || [ -z "${POSTGRES_PASSWORD:-}" ]; then
    echo "ERROR: Required PostgreSQL variables not set in .env" >&2
    exit 1
fi

# Concurrency control
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "ERROR: Another backup process is already running" >&2
    exit 1
fi

TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
BACKUP_FILE="${BACKUP_DIR}/pg_${POSTGRES_DB}_${TIMESTAMP}.dump"
CHECKSUM_FILE="${BACKUP_FILE}.sha256"

mkdir -p "$BACKUP_DIR"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"
}

log "Starting PostgreSQL backup for database: ${POSTGRES_DB}"

# Run pg_dump via docker exec
if ! docker exec -e PGPASSWORD="${POSTGRES_PASSWORD}" rflow-postgres \
    pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -Fc > "${BACKUP_FILE}"; then
    log "ERROR: pg_dump failed"
    rm -f "${BACKUP_FILE}"
    exit 1
fi

# Validate backup with pg_restore --list
if ! docker exec -i rflow-postgres pg_restore --list < "${BACKUP_FILE}" > /dev/null 2>&1; then
    log "ERROR: Backup validation (pg_restore --list) failed"
    rm -f "${BACKUP_FILE}"
    exit 1
fi

# Create SHA-256 checksum
sha256sum "${BACKUP_FILE}" > "${CHECKSUM_FILE}"

BACKUP_SIZE=$(du -h "${BACKUP_FILE}" | cut -f1)
log "Backup completed successfully: ${BACKUP_FILE} (${BACKUP_SIZE})"
log "Checksum: $(cat ${CHECKSUM_FILE})"

exit 0
