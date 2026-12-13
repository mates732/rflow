#!/bin/bash
set -euo pipefail

# Discover the newest VALID backup pair (read-only). A pair is valid only if
# the .db and its sibling .sha256 (same base name) exist, are non-empty, the
# checksum verifies, integrity is ok, and the schema version is supported.
# Never selects a checksum independently. Never modifies or deletes anything.
# Usage: discover-latest-backup.sh [backup_dir] [expected_version]

DIR="${1:-/opt/rflow/backups/db/sqlite}"
VER="${2:-52}"
HERE="$(cd "$(dirname "$0")" && pwd)"

mapfile -t DBS < <(find "$DIR" -maxdepth 1 -type f -name 'rflow-*.db' -printf '%T@ %p\n' 2>/dev/null | sort -rn | awk '{print $2}')

for db in "${DBS[@]}"; do
    if bash "$HERE/verify-backup.sh" "$db" "$VER" >/dev/null 2>&1; then
        echo "$db"
        exit 0
    fi
done

echo "NO_VALID_BACKUP_PAIR" >&2
exit 1