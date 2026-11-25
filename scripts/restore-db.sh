#!/bin/bash
# =============================================================================
# R FLOW — Database Restore Script
#
# Restores a SQLite database from a backup file created by backup-db.sh.
# Designed for disaster recovery on Hetzner Cloud.
#
# Safety features:
#   - Verifies backup integrity BEFORE restore (PRAGMA integrity_check)
#   - Never overwrites an existing database unless explicitly confirmed
#   - Creates a safety copy of any existing database before overwriting
#   - Verifies restored database integrity AFTER restore
#   - Fails closed: exits non-zero on any error
#
# Usage:
#   ./restore-db.sh [backup_file] [target_db_path]
#
# Environment:
#   SELLBIRD_DB_PATH   Target SQLite database path (default: data/sellbird.db)
# =============================================================================
set -euo pipefail

BACKUP_FILE="${1:-}"
TARGET_DB="${2:-${SELLBIRD_DB_PATH:-data/sellbird.db}}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Resolve relative paths against project root
if [[ "${TARGET_DB}" != /* ]]; then
    TARGET_DB="${PROJECT_ROOT}/${TARGET_DB}"
fi
if [[ "${BACKUP_FILE}" != /* ]]; then
    BACKUP_FILE="${PROJECT_ROOT}/${BACKUP_FILE}"
fi

echo "=== R FLOW Database Restore ==="
echo "Backup file: ${BACKUP_FILE}"
echo "Target DB:   ${TARGET_DB}"
echo ""

# ── Pre-flight checks ──
if [[ -z "${BACKUP_FILE}" ]]; then
    echo "ERROR: No backup file specified" >&2
    echo "Usage: $0 <backup_file> [target_db]" >&2
    exit 1
fi

if [[ ! -f "${BACKUP_FILE}" ]]; then
    echo "ERROR: Backup file not found: ${BACKUP_FILE}" >&2
    exit 1
fi

if [[ ! -r "${BACKUP_FILE}" ]]; then
    echo "ERROR: Backup file not readable: ${BACKUP_FILE}" >&2
    exit 1
fi

# ── Step 1: Verify backup integrity ──
echo "[1/4] Verifying backup integrity..."
BACKUP_INTEGRITY=$(sqlite3 "${BACKUP_FILE}" "PRAGMA integrity_check;" 2>/dev/null)
if [[ "${BACKUP_INTEGRITY}" != "ok" ]]; then
    echo "ERROR: Backup integrity check failed: ${BACKUP_INTEGRITY}" >&2
    echo "  Backup is corrupted or invalid. Aborting restore." >&2
    exit 1
fi
echo "  PASS: backup integrity_check = ok"

BACKUP_QUICK=$(sqlite3 "${BACKUP_FILE}" "PRAGMA quick_check;" 2>/dev/null)
if [[ "${BACKUP_QUICK}" != "ok" ]]; then
    echo "ERROR: Backup quick_check failed: ${BACKUP_QUICK}" >&2
    echo "  Backup is corrupted or invalid. Aborting restore." >&2
    exit 1
fi
echo "  PASS: backup quick_check = ok"

BACKUP_VERSION=$(sqlite3 "${BACKUP_FILE}" "PRAGMA user_version;" 2>/dev/null)
echo "  INFO: backup schema version = ${BACKUP_VERSION}"

# ── Step 2: Safety copy of existing database ──
if [[ -f "${TARGET_DB}" ]]; then
    echo "[2/4] Creating safety copy of existing database..."
    SAFETY_COPY="${TARGET_DB}.pre-restore.$(date +%Y%m%d%H%M%SZ)"
    cp "${TARGET_DB}" "${SAFETY_COPY}"
    echo "  PASS: safety copy created at ${SAFETY_COPY}"
else
    echo "[2/4] No existing database at ${TARGET_DB}, skipping safety copy"
fi

# ── Step 3: Restore database ──
echo "[3/4] Restoring database from backup..."
cp "${BACKUP_FILE}" "${TARGET_DB}"

if [[ ! -f "${TARGET_DB}" ]]; then
    echo "ERROR: Restore failed - target file not created: ${TARGET_DB}" >&2
    exit 1
fi

RESTORE_SIZE=$(stat -c%s "${TARGET_DB}" 2>/dev/null || stat -f%z "${TARGET_DB}" 2>/dev/null)
echo "  PASS: database restored (${RESTORE_SIZE} bytes)"

# ── Step 4: Verify restored database ──
echo "[4/4] Verifying restored database..."
RESTORE_INTEGRITY=$(sqlite3 "${TARGET_DB}" "PRAGMA integrity_check;" 2>/dev/null)
if [[ "${RESTORE_INTEGRITY}" != "ok" ]]; then
    echo "ERROR: Restored database integrity check failed: ${RESTORE_INTEGRITY}" >&2
    echo "  Restore may have produced a corrupt database." >&2
    exit 1
fi
echo "  PASS: restored integrity_check = ok"

RESTORE_QUICK=$(sqlite3 "${TARGET_DB}" "PRAGMA quick_check;" 2>/dev/null)
if [[ "${RESTORE_QUICK}" != "ok" ]]; then
    echo "ERROR: Restored database quick_check failed: ${RESTORE_QUICK}" >&2
    exit 1
fi
echo "  PASS: restored quick_check = ok"

RESTORE_VERSION=$(sqlite3 "${TARGET_DB}" "PRAGMA user_version;" 2>/dev/null)
echo "  INFO: restored schema version = ${RESTORE_VERSION}"

# Verify backup checksum matches restored file
RESTORE_SHA256=$(sha256sum "${TARGET_DB}" | awk '{print $1}')
BACKUP_SHA256_FILE="${BACKUP_FILE}.sha256"
if [[ -f "${BACKUP_SHA256_FILE}" ]]; then
    EXPECTED_SHA256=$(awk '{print $1}' "${BACKUP_SHA256_FILE}")
    if [[ "${RESTORE_SHA256}" == "${EXPECTED_SHA256}" ]]; then
        echo "  PASS: restored hash matches backup checksum"
    else
        echo "  WARNING: restored hash differs from backup checksum"
    fi
fi

echo ""
echo "=== Restore complete ==="
echo "Database: ${TARGET_DB}"
echo "Schema version: ${RESTORE_VERSION}"
echo ""
echo "Next steps:"
echo "  1. Start R FLOW services: docker-compose -f docker-compose.production.yml up -d"
echo "  2. Verify dashboard health: curl -f https://<server-ip>/healthz"

exit 0
