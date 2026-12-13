#!/bin/bash
set -euo pipefail

# R FLOW Full Backup Orchestration (fail-closed)
# Usage: backup-all.sh
# Env overrides (for tests): RFLOW_BACKUP_SCRIPTS, RFLOW_BACKUP_LOG
# Required local components: SQLite, PostgreSQL, Redis, Config (weekly policy).
# Any required failure -> overall non-zero exit; retention is skipped on failure.

SCRIPTS_DIR="${RFLOW_BACKUP_SCRIPTS:-/opt/rflow/infrastructure/scripts}"
LOG_FILE="${RFLOW_BACKUP_LOG:-/opt/rflow/logs/app/backup-all.log}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"; }

# Persistent failure marker (outside the application DB) + journal alert.
# Never auto-cleared by a later success; an operator clears it after recovery.
MARKER="${RFLOW_FAILURE_MARKER:-/opt/rflow/backups/backup-failure.json}"
record_failure() {
    local comp="$1" reason="$2" ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    logger -t rflow-backup "FAILURE component=${comp} reason=${reason} ts=${ts}" 2>/dev/null || true
    log "ALERT: component=${comp} reason=${reason}"
    python3 - "$MARKER" "$comp" "$reason" "$ts" <<'PY'
import sys, os, json, tempfile
mp, comp, reason, ts = sys.argv[1:5]
d = os.path.dirname(mp)
os.makedirs(d, exist_ok=True)
m = {"component": comp, "reason": reason, "timestamp": ts}
fd, tmp = tempfile.mkstemp(dir=d)
with os.fdopen(fd, "w") as f:
    f.write(json.dumps(m, sort_keys=True) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, mp)
PY
}

# Per-component status: SUCCESS | FAILED | SKIPPED
SQLITE_STATUS="SKIPPED"; PG_STATUS="SKIPPED"; REDIS_STATUS="SKIPPED"; CONFIG_STATUS="SKIPPED"
RETENTION_STATUS="SKIPPED"; OFFSITE_STATUS="SKIPPED"
FAILED=0

log "=== Starting full backup ==="

# 1. SQLite (required)
if "$SCRIPTS_DIR/backup-sqlite.sh"; then SQLITE_STATUS="SUCCESS"; else SQLITE_STATUS="FAILED"; FAILED=1; record_failure sqlite "backup-sqlite.sh failed"; fi

# 2. PostgreSQL (required)
if "$SCRIPTS_DIR/backup-postgres.sh"; then PG_STATUS="SUCCESS"; else PG_STATUS="FAILED"; FAILED=1; record_failure postgres "backup-postgres.sh failed"; fi

# 3. Redis (required)
if "$SCRIPTS_DIR/backup-redis.sh"; then REDIS_STATUS="SUCCESS"; else REDIS_STATUS="FAILED"; FAILED=1; record_failure redis "backup-redis.sh failed"; fi

# 4. Config (required, weekly policy: Sundays only)
if [ "$(date +%u)" = "7" ] || [ "${RFLOW_BACKUP_FORCE_CONFIG:-0}" = "1" ]; then
    if "$SCRIPTS_DIR/backup-config.sh"; then CONFIG_STATUS="SUCCESS"; else CONFIG_STATUS="FAILED"; FAILED=1; record_failure config "backup-config.sh failed"; fi
else
    CONFIG_STATUS="SKIPPED"
fi

# Offsite replication: only after ALL required local components succeed.
# Skipped on any local failure so a bad cycle is never replicated.
if [ "$FAILED" -eq 0 ]; then
    if "$SCRIPTS_DIR/replicate-offsite.sh"; then
        # Offsite verification failure must be observable even when the overall
        # job succeeds (RFLOW_OFFSITE_REQUIRED=0). Inspect the newest manifest.
        if [ -z "${RFLOW_RCLONE_REMOTE:-}" ] \
                && [ "${RFLOW_OFFSITE_REQUIRED:-0}" != "1" ]; then
            OFFSITE_STATUS="SKIPPED"
        else
            NEWEST_JSON="$(ls -t "${RFLOW_BACKUP_SRC:-/opt/rflow/backups}"/db/sqlite/rflow-*.db.json 2>/dev/null | head -n1 || true)"
            if [ -n "$NEWEST_JSON" ]; then
                OFFSTATE="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('offsite',''))" "$NEWEST_JSON" 2>/dev/null || echo unknown)"
                if [ "$OFFSTATE" = "verified" ]; then
                    OFFSITE_STATUS="SUCCESS"
                else
                    OFFSITE_STATUS="FAILED"
                    record_failure offsite-verification "uploaded but not verified (state=${OFFSTATE})"
                    if [ "${RFLOW_OFFSITE_REQUIRED:-0}" = "1" ]; then FAILED=1; fi
                fi
            else
                OFFSITE_STATUS="FAILED"
                record_failure offsite-verification "latest SQLite backup manifest is missing"
                if [ "${RFLOW_OFFSITE_REQUIRED:-0}" = "1" ]; then FAILED=1; fi
            fi
        fi
    else
        OFFSITE_STATUS="FAILED"
        record_failure offsite "replicate-offsite.sh failed"
        if [ "${RFLOW_OFFSITE_REQUIRED:-0}" = "1" ]; then FAILED=1; fi
    fi
else
    OFFSITE_STATUS="SKIPPED"
    log "Offsite: SKIPPED (local backup cycle failed)"
fi

# Retention can delete older artifacts, so run it only after the latest backup
# has a verified offsite copy. RFLOW_SKIP_RETENTION=1 remains an explicit
# one-run override that performs no cleanup.
if [ "${RFLOW_SKIP_RETENTION:-0}" = "1" ]; then
    RETENTION_STATUS="SKIPPED"
    log "Retention=SKIPPED (explicit override)"
elif [ "$FAILED" -ne 0 ]; then
    RETENTION_STATUS="SKIPPED"
    log "Retention=SKIPPED (backup cycle failed)"
elif [ "$OFFSITE_STATUS" != "SUCCESS" ]; then
    RETENTION_STATUS="SKIPPED"
    log "Retention=SKIPPED (latest backup is not offsite-verified)"
elif "$SCRIPTS_DIR/backup-retention.sh"; then
    RETENTION_STATUS="SUCCESS"
else
    RETENTION_STATUS="FAILED"
    FAILED=1
    record_failure retention "backup-retention.sh failed"
fi

# Summary (non-sensitive)
log "Summary: SQLite=${SQLITE_STATUS} PostgreSQL=${PG_STATUS} Redis=${REDIS_STATUS} Config=${CONFIG_STATUS} Retention=${RETENTION_STATUS} Offsite=${OFFSITE_STATUS}"
if [ "$FAILED" -ne 0 ]; then
    log "Overall: FAILED"
    log "=== Full backup completed with ERRORS ==="
    exit 1
fi
log "Overall: SUCCESS"
log "=== Full backup completed ==="
exit 0