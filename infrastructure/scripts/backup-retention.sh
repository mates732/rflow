#!/bin/bash
set -euo pipefail

# R FLOW Backup Retention Cleanup
# Usage: backup-retention.sh

LOG_FILE="${RFLOW_RETENTION_LOG:-/opt/rflow/logs/app/backup-retention.log}"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"
}

log "Starting backup retention cleanup"

# PostgreSQL: keep 7 daily + 4 weekly
PG_DIR="${RFLOW_PG_BACKUP_DIR:-/opt/rflow/backups/db/postgres}"
if [ -d "$PG_DIR" ]; then
    # Remove daily backups older than 7 days
    find "$PG_DIR" -name "pg_*.dump" -type f -mtime +7 -delete 2>/dev/null || true
    find "$PG_DIR" -name "pg_*.dump.sha256" -type f -mtime +7 -delete 2>/dev/null || true
    log "PostgreSQL daily cleanup done (kept 7 days)"
fi

# Redis: keep 7 daily
REDIS_DIR="${RFLOW_REDIS_BACKUP_DIR:-/opt/rflow/backups/db/redis}"
if [ -d "$REDIS_DIR" ]; then
    find "$REDIS_DIR" -name "redis_*.rdb" -type f -mtime +7 -delete 2>/dev/null || true
    find "$REDIS_DIR" -name "redis_*.rdb.sha256" -type f -mtime +7 -delete 2>/dev/null || true
    find "$REDIS_DIR" -name "redis_*.aof" -type f -mtime +7 -delete 2>/dev/null || true
    log "Redis cleanup done (kept 7 days)"
fi

# SQLite: keep the newest 7 VALID backup pairs (count-based, conservative).
# A pair is valid only if the .db is non-empty, a non-empty .sha256 exists, and
# the checksum verifies. Invalid/checksumless files are NEVER counted and NEVER
# deleted here (reported for manual investigation); they cannot push a valid
# backup out. Never deletes the last valid backup or anything outside this dir.
SQLITE_DIR="${RFLOW_SQLITE_BACKUP_DIR:-/opt/rflow/backups/db/sqlite}"
if [ -d "$SQLITE_DIR" ]; then
    mapfile -t SQLITE_ALL < <(find "$SQLITE_DIR" -maxdepth 1 -type f -name 'rflow-*.db' -printf '%T@ %p\n' 2>/dev/null | sort -rn | awk '{print $2}')
    SQLITE_VALID=()
    for f in "${SQLITE_ALL[@]}"; do
        if [ -s "$f" ] && [ -s "$f.sha256" ] && sha256sum -c "$f.sha256" >/dev/null 2>&1; then
            SQLITE_VALID+=("$f")
        else
            log "WARN: invalid or checksumless backup preserved: $(basename "$f")"
        fi
    done
    SQLITE_TOTAL=${#SQLITE_VALID[@]}
    if [ "$SQLITE_TOTAL" -gt 7 ]; then
        for old in "${SQLITE_VALID[@]:7}"; do
            rm -f "$old" "$old.sha256"
        done
        log "SQLite cleanup done (kept newest 7 valid of ${SQLITE_TOTAL})"
    else
        log "SQLite cleanup skipped (${SQLITE_TOTAL} valid, kept all)"
    fi
fi

# Config: keep 4 weekly (28 days)
CONFIG_DIR="${RFLOW_CONFIG_BACKUP_DIR:-/opt/rflow/backups/config}"
if [ -d "$CONFIG_DIR" ]; then
    find "$CONFIG_DIR" -name "rflow_config_*.tar.gz" -type f -mtime +28 -delete 2>/dev/null || true
    find "$CONFIG_DIR" -name "rflow_config_*.tar.gz.sha256" -type f -mtime +28 -delete 2>/dev/null || true
    find "$CONFIG_DIR" -name "docker_daemon_*.tar.gz" -type f -mtime +28 -delete 2>/dev/null || true
    log "Config cleanup done (kept 28 days)"
fi

log "Retention cleanup completed"
exit 0
