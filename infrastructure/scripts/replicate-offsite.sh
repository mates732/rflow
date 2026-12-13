#!/bin/bash
set -euo pipefail

# Idempotent, NON-DESTRUCTIVE offsite replication of verified backup artifacts.
# - Uploads only completed artifacts (never temp/incomplete files).
# - Never deletes local or remote backups; never uses `sync`/mirror.
# - Never overwrites remote backup artifacts (--ignore-existing).
# - Remote SQLite manifest reconciliation is separately opt-in and guarded.
# - Local backup remains the primary recovery source.
# Env:
#   RFLOW_RCLONE_REMOTE   rclone remote target (e.g. "offsite:rflow-backups")
#   RFLOW_RCLONE_BIN      rclone binary (default: rclone)
#   RFLOW_BACKUP_SRC      local backup root (default: /opt/rflow/backups)
#   RFLOW_OFFSITE_LOG     log file
#   RFLOW_OFFSITE_REQUIRED=1  fail if offsite is not configured
#   RFLOW_OFFSITE_SYNC_MANIFEST=1  reconcile a matching stale remote SQLite manifest

SRC="${RFLOW_BACKUP_SRC:-/opt/rflow/backups}"
REMOTE="${RFLOW_RCLONE_REMOTE:-}"
RCLONE="${RFLOW_RCLONE_BIN:-rclone}"
LOG="${RFLOW_OFFSITE_LOG:-/opt/rflow/logs/app/replicate-offsite.log}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG"; }

if [ -z "$REMOTE" ]; then
    log "WARNING: offsite not configured (RFLOW_RCLONE_REMOTE unset); local backups unaffected"
    if [ "${RFLOW_OFFSITE_REQUIRED:-0}" = "1" ]; then
        log "FAILED: offsite required but not configured"
        exit 1
    fi
    exit 0
fi

# Never fall back to the unencrypted upstream remote.
case "$REMOTE" in
    onedrive:|onedrive:*)
        log "FAILED: refusing unencrypted remote '$REMOTE'; use the crypt remote (rflow-crypt:)"
        exit 1
        ;;
esac

if [ ! -x "$RCLONE" ] && ! command -v "$RCLONE" >/dev/null 2>&1; then
    log "FAILED: rclone binary '$RCLONE' not found or not executable"
    exit 1
fi

# Atomically update the offsite state in local manifests (never rewrites history
# that is already verified; only advances pending/uploaded/failed).
set_state() {
    local state="$1"
    local only="${2:-}"
    python3 - "$SRC" "$state" "$only" <<'PY'
import sys, os, json, glob, tempfile
src, state, only = sys.argv[1], sys.argv[2], sys.argv[3]
for mp in glob.glob(os.path.join(src, "db", "sqlite", "rflow-*.db.json")):
    try:
        m = json.load(open(mp))
    except Exception:
        continue
    if only and os.path.basename(mp) != only + ".json":
        continue
    if m.get("offsite") == "verified":
        continue  # never downgrade a verified manifest
    m["offsite"] = state
    d = os.path.dirname(mp)
    fd, tmp = tempfile.mkstemp(dir=d)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(m, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, mp)
PY
}

sync_verified_manifest() {
    local name="$1"
    local local_manifest="$SRC/db/sqlite/${name}.json"
    local remote_manifest="$REMOTE/db/sqlite/${name}.json"
    local action

    action="$(python3 - "$RCLONE" "$remote_manifest" "$local_manifest" "$name" <<'PY'
import json, subprocess, sys
rclone, remote_path, local_path, expected_name = sys.argv[1:5]
try:
    with open(local_path) as f:
        local = json.load(f)
    remote_result = subprocess.run(
        [rclone, "cat", remote_path], capture_output=True, text=True, check=True
    )
    remote = json.loads(remote_result.stdout)
except (OSError, ValueError, subprocess.SubprocessError):
    raise SystemExit(1)

if local.get("filename") != expected_name or local.get("offsite") != "verified":
    raise SystemExit(1)
if remote.get("filename") != expected_name:
    raise SystemExit(1)

local_state = local.pop("offsite", None)
remote_state = remote.pop("offsite", None)
if local != remote or local_state != "verified":
    raise SystemExit(1)
if remote_state == "verified":
    print("current")
elif remote_state in {"pending", "uploaded"}:
    print("update")
else:
    raise SystemExit(1)
PY
)" || {
        log "FAILED: remote manifest is missing or differs; no manifest overwrite performed"
        return 1
    }

    case "$action" in
        current)
            return 0
            ;;
        update)
            if ! "$RCLONE" copyto "$local_manifest" "$remote_manifest" >/dev/null 2>&1; then
                log "FAILED: authorized remote manifest reconciliation could not be uploaded"
                return 1
            fi
            if ! "$RCLONE" check "$SRC/db/sqlite" "$REMOTE/db/sqlite" \
                    --include "${name}.json" --one-way --download >/dev/null 2>&1; then
                log "FAILED: reconciled remote manifest did not verify"
                return 1
            fi
            ;;
        *)
            log "FAILED: unexpected remote manifest reconciliation state"
            return 1
            ;;
    esac
}

# Non-destructive copy: only verified artifact types, skip temp/incomplete,
# and never overwrite remote database or checksum artifacts. A verified
# manifest is synchronized only when the explicit reconciliation option is set.
if ! "$RCLONE" copy "$SRC" "$REMOTE" \
        --include "*.db" --include "*.db.sha256" --include "*.db.json" \
        --include "*.dump" --include "*.dump.sha256" \
        --include "*.rdb" --include "*.rdb.sha256" --include "*.aof" \
        --include "*.tar.gz" --include "*.tar.gz.sha256" \
        --exclude ".rflow-*" --exclude "*.tmp" --exclude "*.tmp.db" --exclude "*.cs.tmp" \
        --ignore-existing; then
    set_state failed
    log "FAILED: rclone copy error (local backups intact)"
    exit 1
fi

if [ "${RFLOW_OFFSITE_VERIFY:-0}" = "1" ]; then
    # Verify each uploaded SQLite artifact INDEPENDENTLY with a one-way check:
    # every local source file must exist on the remote, but extra remote-only
    # files/directories (e.g. first-restore-test/) are ignored. This never
    # requires the remote tree to mirror the local tree and is crypt-aware
    # (rclone decrypts both sides before comparing hashes).
    ALL_VERIFIED=1
    PROCESSED=0
    shopt -s nullglob
    # Verify only the NEWEST artifact (the one just uploaded); never rewrite the
    # state of older, historical manifests. Extra remote-only files/directories
    # (e.g. first-restore-test/) are ignored via --one-way.
    DBS=( "$SRC"/db/sqlite/rflow-*.db )
    if [ "${#DBS[@]}" -gt 0 ]; then
        PROCESSED=1
        NEWEST="$(ls -t "${DBS[@]}" | head -n1)"
        name="$(basename "$NEWEST")"
        if "$RCLONE" check "$SRC/db/sqlite" "$REMOTE/db/sqlite" \
                --include "$name" --include "$name.sha256" \
                --one-way >/dev/null 2>&1; then
            set_state verified "$name"
            if [ "${RFLOW_OFFSITE_SYNC_MANIFEST:-0}" = "1" ] \
                    && ! sync_verified_manifest "$name"; then
                exit 1
            fi
        else
            set_state uploaded "$name"
            ALL_VERIFIED=0
        fi
    fi
    if [ "$ALL_VERIFIED" -eq 1 ]; then
        if [ "$PROCESSED" -eq 0 ]; then set_state verified; fi
        log "SUCCESS: offsite replication verified (per-artifact, no overwrite)"
        exit 0
    fi
    log "WARNING: one or more artifacts failed remote verification (state=uploaded)"
    if [ "${RFLOW_OFFSITE_REQUIRED:-0}" = "1" ]; then
        log "FAILED: required offsite verification did not complete"
        exit 1
    fi
    exit 0
fi

set_state uploaded
log "SUCCESS: offsite replication complete (state=uploaded, no overwrite)"
exit 0