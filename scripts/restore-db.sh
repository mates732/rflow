#!/bin/bash
set -euo pipefail

BACKUP_FILE="${1:-}"
TARGET_DB="${2:-${RFLOW_DB_PATH:-data/rflow.db}}"
EXPECTED_VERSION="${3:-52}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -z "$BACKUP_FILE" ]]; then
    echo "ERROR: usage: restore-db.sh <verified-backup> <new-target> [schema-version]" >&2
    exit 2
fi

if [[ "$BACKUP_FILE" != /* ]]; then
    BACKUP_FILE="${PROJECT_ROOT}/${BACKUP_FILE}"
fi
if [[ "$TARGET_DB" != /* ]]; then
    TARGET_DB="${PROJECT_ROOT}/${TARGET_DB}"
fi

python3 - "$BACKUP_FILE" "$TARGET_DB" "$EXPECTED_VERSION" <<'PY'
import hashlib
import hmac
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

source = Path(sys.argv[1])
target = Path(sys.argv[2])


def fail(message: str) -> None:
    raise ValueError(message)


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)


def check_database(path: Path, expected_version: int) -> tuple[int, int]:
    with closing(readonly(path)) as database:
        integrity = database.execute("PRAGMA integrity_check").fetchone()[0]
        quick = database.execute("PRAGMA quick_check").fetchone()[0]
        version = database.execute("PRAGMA user_version").fetchone()[0]
        foreign_key_count = sum(
            1 for _ in database.execute("PRAGMA foreign_key_check")
        )
    if integrity != "ok" or quick != "ok":
        fail("database integrity verification failed")
    if version != expected_version:
        fail(f"database schema must be v{expected_version}; found v{version}")
    return version, foreign_key_count


temp_path: Path | None = None
try:
    expected_version = int(sys.argv[3])
    if expected_version < 1:
        fail("schema version must be positive")
    if source.is_symlink() or not source.is_file():
        fail("backup must be an existing regular file")
    if target.is_symlink() or target.exists():
        fail("restore target already exists; choose a new empty target")
    if Path(str(target) + "-wal").exists() or Path(str(target) + "-shm").exists():
        fail("restore target has SQLite sidecars; choose a clean target")
    if Path(str(source) + "-wal").exists() and Path(str(source) + "-wal").stat().st_size:
        fail("backup has an unchecksummed non-empty WAL sidecar")

    checksum_path = Path(str(source) + ".sha256")
    if checksum_path.is_symlink() or not checksum_path.is_file():
        fail("backup SHA-256 sidecar is missing")
    checksum = checksum_path.read_text(encoding="ascii").split()
    if not checksum or not re.fullmatch(r"[0-9a-fA-F]{64}", checksum[0]):
        fail("backup SHA-256 sidecar is invalid")
    source_digest = digest(source)
    if not hmac.compare_digest(source_digest.lower(), checksum[0].lower()):
        fail("backup SHA-256 verification failed")

    check_database(source, expected_version)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=f".{target.name}.restore-", suffix=".tmp", dir=target.parent,
    )
    os.close(fd)
    temp_path = Path(name)

    with closing(readonly(source)) as source_db, closing(
        sqlite3.connect(temp_path)
    ) as restored_db:
        source_db.backup(restored_db)
    os.chmod(temp_path, 0o600)
    schema_version, foreign_key_count = check_database(
        temp_path, expected_version,
    )
    if not hmac.compare_digest(source_digest, digest(source)):
        fail("backup changed during restore")

    with temp_path.open("rb") as restored_file:
        os.fsync(restored_file.fileno())
    os.link(temp_path, target)
    temp_path.unlink()
    temp_path = None
    directory_fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    print(
        f"RESTORE_OK schema=v{schema_version} "
        f"integrity=ok foreign_key_violations={foreign_key_count}"
    )
except (OSError, sqlite3.Error, ValueError, UnicodeError) as error:
    print(f"RESTORE_FAILED ({type(error).__name__}): {error}", file=sys.stderr)
    raise SystemExit(1)
finally:
    if temp_path is not None:
        temp_path.unlink(missing_ok=True)
        Path(str(temp_path) + "-wal").unlink(missing_ok=True)
        Path(str(temp_path) + "-shm").unlink(missing_ok=True)
PY
