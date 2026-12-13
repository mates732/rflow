#!/bin/bash
set -euo pipefail

# Verify a single backup artifact (read-only). Never modifies the file.
# Usage: verify-backup.sh <database> [expected_schema_version]
# Env: RFLOW_VERIFY_LOG (optional)

DB="${1:?usage: verify-backup.sh <database> [expected_version]}"
VER="${2:-52}"

[ -s "$DB" ] || { echo "MISSING_OR_EMPTY: $DB" >&2; exit 1; }
CS="${DB}.sha256"
[ -s "$CS" ] || { echo "NO_CHECKSUM: $CS" >&2; exit 1; }

if ! sha256sum -c "$CS" >/dev/null 2>&1; then
    echo "CHECKSUM_FAIL: $DB" >&2
    exit 1
fi

python3 - "$DB" "$VER" <<'PY'
import sys, sqlite3
path, exp = sys.argv[1], int(sys.argv[2])
try:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c = db.cursor()
    ok = c.execute("pragma integrity_check").fetchone()[0] == "ok"
    uv = c.execute("pragma user_version").fetchone()[0]
    db.close()
except Exception as e:
    print(f"CORRUPT_DB: {type(e).__name__}", file=sys.stderr)
    sys.exit(1)
if not ok:
    print("INTEGRITY_FAIL", file=sys.stderr); sys.exit(1)
if uv != exp:
    print(f"VERSION_MISMATCH: {uv} != {exp}", file=sys.stderr); sys.exit(1)
print("OK")
PY