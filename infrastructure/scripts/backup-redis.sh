#!/bin/bash
set -euo pipefail

# R FLOW Redis Backup (hardened, atomic, never overwrites)
# Usage: backup-redis.sh
# Env overrides (for tests): RFLOW_REDIS_CONTAINER, RFLOW_DOCKER_BIN,
#   RFLOW_REDIS_BACKUP_DIR, RFLOW_REDIS_LOG, RFLOW_REDIS_LOCK

CONTAINER="${RFLOW_REDIS_CONTAINER:-rflow-redis}"
DOCKER="${RFLOW_DOCKER_BIN:-docker}"
BACKUP_DIR="${RFLOW_REDIS_BACKUP_DIR:-/opt/rflow/backups/db/redis}"
LOG_FILE="${RFLOW_REDIS_LOG:-/opt/rflow/logs/app/backup-redis.log}"
LOCK_FILE="${RFLOW_REDIS_LOCK:-/tmp/rflow-backup-redis.lock}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"; }
fail() { log "ERROR: $1"; echo "ERROR: $1" >&2; exit 1; }

exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "ERROR: Another Redis backup process is already running" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"

log "Starting Redis backup (container=${CONTAINER})"

# 1. Container running and healthy.
state="$("$DOCKER" inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null)" \
    || fail "Redis container '$CONTAINER' not found"
[ "$state" = "running" ] || fail "Redis container not running (state=${state})"
health="$("$DOCKER" inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER" 2>/dev/null || echo none)"
[ "$health" = "healthy" ] || [ "$health" = "none" ] || fail "Redis container unhealthy (health=${health})"

# 2. Trigger BGSAVE and confirm it is accepted.
"$DOCKER" exec "$CONTAINER" redis-cli BGSAVE >/dev/null 2>&1 || fail "BGSAVE command failed"

# 3. Wait for background save to finish (max 60s).
RDB_IN_PROGRESS=1
for _ in $(seq 1 60); do
    RDB_IN_PROGRESS="$("$DOCKER" exec "$CONTAINER" redis-cli INFO persistence 2>/dev/null \
        | grep 'rdb_bgsave_in_progress' | cut -d: -f2 | tr -d '\r' || echo 1)"
    [ "$RDB_IN_PROGRESS" = "0" ] && break
    sleep 1
done
[ "$RDB_IN_PROGRESS" = "0" ] || fail "BGSAVE did not complete within 60 seconds"

# 4. Source RDB must exist inside the container.
"$DOCKER" exec "$CONTAINER" test -f /data/dump.rdb || fail "source /data/dump.rdb missing"

# 5. Native RDB integrity validation (read-only, inside container).
"$DOCKER" exec "$CONTAINER" redis-check-rdb /data/dump.rdb >/dev/null 2>&1 \
    || fail "redis-check-rdb reported an invalid RDB"

TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
TMP="${BACKUP_DIR}/.redis-${TIMESTAMP}.tmp.rdb"
CS_TMP="${BACKUP_DIR}/.redis-${TIMESTAMP}.cs.tmp"
FINAL="${BACKUP_DIR}/redis_${TIMESTAMP}.rdb"
CHECKSUM_FILE="${FINAL}.sha256"

# 6. Copy out, then validate the copied artifact is a non-empty regular file.
"$DOCKER" cp "${CONTAINER}:/data/dump.rdb" "$TMP" 2>/dev/null \
    || { rm -f "$TMP"; fail "could not copy RDB from container"; }
[ -f "$TMP" ] || { rm -f "$TMP"; fail "copied RDB is not a regular file"; }
[ -s "$TMP" ] || { rm -f "$TMP"; fail "copied RDB is empty"; }

# Optional AOF (best-effort, never fatal).
AOF_TMP="${BACKUP_DIR}/.redis-${TIMESTAMP}.tmp.aof"
if "$DOCKER" exec "$CONTAINER" test -f /data/appendonly.aof 2>/dev/null; then
    "$DOCKER" cp "${CONTAINER}:/data/appendonly.aof" "$AOF_TMP" 2>/dev/null || rm -f "$AOF_TMP"
fi

# 7. Publish atomically; never overwrite an existing backup.
chmod 600 "$TMP"
n=1
while ! ln "$TMP" "$FINAL" 2>/dev/null; do
    if [ -e "$FINAL" ]; then
        FINAL="${BACKUP_DIR}/redis_${TIMESTAMP}-${n}.rdb"; n=$((n + 1))
        [ "$n" -gt 1000 ] && { rm -f "$TMP"; fail "could not find a unique backup filename"; }
    else
        rm -f "$TMP"; fail "failed to publish backup atomically"
    fi
done
rm -f "$TMP"
[ -f "$AOF_TMP" ] && { AOF_FINAL="${FINAL%.rdb}.aof"; ln "$AOF_TMP" "$AOF_FINAL" 2>/dev/null || rm -f "$AOF_TMP"; rm -f "$AOF_TMP"; }

# 8. Checksum (exclusive create) and verify it.
sha256sum "$FINAL" > "$CS_TMP"; chmod 600 "$CS_TMP"
ln "$CS_TMP" "$CHECKSUM_FILE" 2>/dev/null || { rm -f "$CS_TMP"; fail "could not create checksum for ${FINAL}"; }
rm -f "$CS_TMP"; chmod 600 "$CHECKSUM_FILE"
sha256sum -c "$CHECKSUM_FILE" >/dev/null 2>&1 || fail "checksum verification failed for ${FINAL}"

log "Redis backup completed and verified: ${FINAL} ($(du -h "$FINAL" | cut -f1))"
exit 0