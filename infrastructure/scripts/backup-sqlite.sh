#!/bin/bash
set -euo pipefail

# R FLOW SQLite Backup (WAL-safe online backup, collision-safe publication)
# Usage: backup-sqlite.sh
# Env overrides (for tests): RFLOW_SQLITE_SOURCE, RFLOW_SQLITE_BACKUP_DIR,
#   RFLOW_SQLITE_LOG, RFLOW_SQLITE_LOCK, RFLOW_SQLITE_EXPECTED_VERSION

SOURCE_DB="${RFLOW_SQLITE_SOURCE:-/opt/rflow/data/rflow.db}"
BACKUP_DIR="${RFLOW_SQLITE_BACKUP_DIR:-/opt/rflow/backups/db/sqlite}"
LOG_FILE="${RFLOW_SQLITE_LOG:-/opt/rflow/logs/app/backup-sqlite.log}"
LOCK_FILE="${RFLOW_SQLITE_LOCK:-/tmp/rflow-backup-sqlite.lock}"
EXPECTED_VERSION="${RFLOW_SQLITE_EXPECTED_VERSION:-52}"
CRITICAL_TABLES="companies prospects outbox contacts knowledge_entries observations"

if ! [[ "$EXPECTED_VERSION" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: RFLOW_SQLITE_EXPECTED_VERSION must be a positive integer" >&2
    exit 1
fi

TIMESTAMP=$(date +"%Y%m%d-%H%M%S")
TMP="${BACKUP_DIR}/.rflow-${TIMESTAMP}.tmp.db"
CS_TMP="${BACKUP_DIR}/.rflow-${TIMESTAMP}.cs.tmp"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG_FILE"
}

# Report (never delete) interrupted/partial artifacts from previous runs.
report_artifacts() {
    local d="$BACKUP_DIR" f
    [ -d "$d" ] || return 0
    for f in "$d"/rflow-*.db; do
        [ -e "$f" ] || continue
        [ -s "$f.sha256" ] || log "WARN: orphan .db without checksum: $(basename "$f")"
    done
    for f in "$d"/rflow-*.db.sha256; do
        [ -e "$f" ] || continue
        [ -s "${f%.sha256}" ] || log "WARN: orphan .sha256 without database: $(basename "$f")"
    done
    for f in "$d"/.rflow-*.tmp.db "$d"/.rflow-*.cs.tmp; do
        [ -e "$f" ] || continue
        log "WARN: stale temp file: $(basename "$f")"
    done
}

# Concurrency control
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "ERROR: Another SQLite backup process is already running" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
report_artifacts

# 1. Consistent snapshot via SQLite's online backup API (source read-only).
if ! python3 - "$SOURCE_DB" "$TMP" <<'PY'
import sys, sqlite3
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
d = sqlite3.connect(dst)
try:
    with d:
        s.backup(d)
finally:
    s.close()
    d.close()
PY
then
    log "ERROR: SQLite backup creation failed"
    rm -f "$TMP"
    exit 1
fi

# 2. Verify the snapshot against the live source before publishing.
verify=$(python3 - "$SOURCE_DB" "$TMP" "$EXPECTED_VERSION" $CRITICAL_TABLES <<'PY'
import sys, sqlite3
src, dst, exp = sys.argv[1], sys.argv[2], int(sys.argv[3])
tables = sys.argv[4:]
def counts(path):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c = db.cursor()
    d = {t: c.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables}
    db.close()
    return d
sb = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
c = sb.cursor()
ok = True
if c.execute("pragma integrity_check").fetchone()[0] != "ok":
    ok = False; print("integrity_check failed")
uv = c.execute("pragma user_version").fetchone()[0]
if uv != exp:
    ok = False; print(f"user_version {uv} != {exp}")
have = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
missing = [t for t in tables if t not in have]
if missing:
    ok = False; print("missing tables: " + ",".join(missing))
sb.close()
if ok:
    s = counts(src); d = counts(dst)
    if s != d:
        ok = False; print("row-count mismatch vs source")
print("OK" if ok else "FAIL")
PY
)
if ! grep -q '^OK$' <<<"$verify"; then
    log "ERROR: SQLite backup verification failed: $(tr '\n' ' ' <<<"$verify")"
    rm -f "$TMP"
    exit 1
fi

# 3. Publish atomically WITHOUT ever overwriting an existing backup.
#    `ln` is an atomic exclusive create: it fails if the target exists.
chmod 600 "$TMP"
FINAL="${BACKUP_DIR}/rflow-${TIMESTAMP}.db"
n=1
while ! ln "$TMP" "$FINAL" 2>/dev/null; do
    if [ -e "$FINAL" ]; then
        FINAL="${BACKUP_DIR}/rflow-${TIMESTAMP}-${n}.db"
        n=$((n + 1))
        if [ "$n" -gt 1000 ]; then
            log "ERROR: could not find a unique backup filename"
            rm -f "$TMP"
            exit 1
        fi
    else
        log "ERROR: failed to publish backup atomically"
        rm -f "$TMP"
        exit 1
    fi
done
rm -f "$TMP"

# 4. Checksum for the published file (exclusive create; corresponds to FINAL).
CHECKSUM="${FINAL}.sha256"
sha256sum "$FINAL" > "$CS_TMP"
chmod 600 "$CS_TMP"
if ! ln "$CS_TMP" "$CHECKSUM" 2>/dev/null; then
    log "ERROR: could not create checksum for ${FINAL}"
    rm -f "$CS_TMP"
    exit 1
fi
rm -f "$CS_TMP"
chmod 600 "$CHECKSUM"

# 5. Non-sensitive manifest (no customer data), only after success.
MANIFEST="${FINAL}.json"
python3 - "$FINAL" "$CHECKSUM" "$EXPECTED_VERSION" "$(hostname)" "$MANIFEST" <<'PY'
import sys, os, json
db, cs, ver, host, mp = sys.argv[1:6]
digest = open(cs).read().split()[0]
base = os.path.basename(db)
m = {
    "filename": base,
    "timestamp": base[len("rflow-"):-len(".db")],
    "type": "sqlite",
    "size": os.path.getsize(db),
    "sha256": digest,
    "schema_version": int(ver),
    "verification": "ok",
    "offsite": "pending",
    "host": host,
}
open(mp, "w").write(json.dumps(m, sort_keys=True) + "\n")
PY
chmod 600 "$MANIFEST"

log "SQLite backup completed: ${FINAL}"
log "Verification: OK (schema v${EXPECTED_VERSION}, integrity ok, counts match)"
exit 0