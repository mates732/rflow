#!/bin/bash
set -euo pipefail

BACKUP_DIR="/opt/rflow/backups/config"
LOG_FILE="/opt/rflow/logs/app/backup-config.log"
LOCK_FILE="/tmp/rflow-backup-config.lock"
TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
ARCHIVE_NAME="rflow_config_${TIMESTAMP}.tar.gz"
ARCHIVE_PATH="${BACKUP_DIR}/${ARCHIVE_NAME}"
CHECKSUM_FILE="${ARCHIVE_PATH}.sha256"

exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "ERROR: Another config backup process is already running" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"
}

log "Starting configuration backup"

tar czf "${ARCHIVE_PATH}" \
    -C /opt/rflow \
    infrastructure/docker/compose/base.yml \
    infrastructure/docker/compose/dev.yml \
    infrastructure/docker/compose/staging.yml \
    infrastructure/docker/compose/.env.example \
    infrastructure/docker/compose/.gitignore \
    infrastructure/scripts/ \
    infrastructure/docker/configs/ \
    2>/dev/null

# Docker daemon config backup (copy readable file, not tar from /etc)
if [ -r /etc/docker/daemon.json ]; then
    cp /etc/docker/daemon.json "${BACKUP_DIR}/daemon.json.${TIMESTAMP}" 2>/dev/null || true
fi

sha256sum "${ARCHIVE_PATH}" > "${CHECKSUM_FILE}"

ARCHIVE_SIZE=$(du -h "${ARCHIVE_PATH}" | cut -f1)
log "Config backup completed: ${ARCHIVE_PATH} (${ARCHIVE_SIZE})"

exit 0
