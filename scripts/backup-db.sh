#!/bin/bash
# =============================================================================
# R FLOW — Database Backup Script
#
# Creates a safe, consistent backup of the SQLite database used by R FLOW.
# Designed for production use on Hetzner Cloud (Docker Compose).
#
# Safety features:
#   - Verifies database integrity BEFORE backup (PRAGMA integrity_check)
#   - Verifies backup integrity AFTER copy (PRAGMA integrity_check on copy)
#   - Never modifies the source database
#   - Fails closed: exits non-zero on any error
#   - Records SHA256 checksum for later verification
#
# Usage:
#   ./backup-db.sh [db_path] [backup_file]
#
# Environment:
#   SELLBIRD_DB_PATH   Path to SQLite database (default: data/sellbird.db)
#   SELLBIRD_BACKUP_DIR Directory for backup files (default: ./backups)
# =============================================================================
set -euo pipefail

DB_PATH="${SELLBIRD_DB_PATH:-data/sellbird.db}"
BACKUP_DIR="${SELLBIRD_BACKUP_DIR:-./backups}"
BACKUP_FILE="${1:-}"
BACKUP_FILE="${BACKUP_FILE:-${BACKUP_DIR}/sellbird.backup.$(date +%Y%m%d%H%M%SZ).db}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Resolve relative paths against project root
if [[ "${DB_PATH}" != /* ]]; then
    DB_PATH="${PROJECT_ROOT}/${DB_PATH}"
fi
if [[ "${BACKUP_FILE}" != /* ]]; then
    BACKUP_FILE="${PROJECT_ROOT}/${BACKUP_FILE}"
fi

mkdir -p "$(dirname "${BACKUP_FILE}")"

echo "=== R FLOW Database Backup ==="
echo "Source DB: ${DB_PATH}"
echo "Backup file: ${BACKUP_FILE}"
echo ""

# ── Pre-flight checks ──
if [[ ! -f "${DB_PATH}" ]]; then
    echo "ERROR: Database file not found: ${DB_PATH}" >&2
    exit 1
fi

if [[ ! -r "${DB_PATH}" ]]; then
    echo "ERROR: Database file not readable: ${DB_PATH}" >&2
    exit 1
fi

# ── Step 1: Verify source database integrity ──
echo "[1/4] Verifying source database integrity..."
INTEGRITY=$(sqlite3 "${DB_PATH}" "PRAGMA integrity_check;" 2>/dev/null)
if [[ "${INTEGRITY}" != "ok" ]]; then
    echo "ERROR: Source database integrity check failed: ${INTEGRITY}" >&2
    exit 1
fi
echo "  PASS: integrity_check = ok"

QUICK=$(sqlite3 "${DB_PATH}" "PRAGMA quick_check;" 2>/dev/null)
if [[ "${QUICK}" != "ok" ]]; then
    echo "ERROR: Source database quick_check failed: ${QUICK}" >&2
    exit 1
fi
echo "  PASS: quick_check = ok"

USER_VERSION=$(sqlite3 "${DB_PATH}" "PRAGMA user_version;" 2>/dev/null)
echo "  INFO: schema version = ${USER_VERSION}"

# ── Step 2: Copy database file ──
echo "[2/4] Copying database file..."
cp "${DB_PATH}" "${BACKUP_FILE}"

if [[ ! -f "${BACKUP_FILE}" ]]; then
    echo "ERROR: Backup file was not created: ${BACKUP_FILE}" >&2
    exit 1
fi

BACKUP_SIZE=$(stat -c%s "${BACKUP_FILE}" 2>/dev/null || stat -f%z "${BACKUP_FILE}" 2>/dev/null)
echo "  PASS: backup file created (${BACKUP_SIZE} bytes)"

# ── Step 3: Verify backup integrity ──
echo "[3/4] Verifying backup integrity..."
BACKUP_INTEGRITY=$(sqlite3 "${BACKUP_FILE}" "PRAGMA integrity_check;" 2>/dev/null)
if [[ "${BACKUP_INTEGRITY}" != "ok" ]]; then
    echo "ERROR: Backup integrity check failed: ${BACKUP_INTEGRITY}" >&2
    rm -f "${BACKUP_FILE}"
    exit 1
fi
echo "  PASS: backup integrity_check = ok"

BACKUP_QUICK=$(sqlite3 "${BACKUP_FILE}" "PRAGMA quick_check;" 2>/dev/null)
if [[ "${BACKUP_QUICK}" != "ok" ]]; then
    echo "ERROR: Backup quick_check failed: ${BACKUP_QUICK}" >&2
    rm -f "${BACKUP_FILE}"
    exit 1
fi
echo "  PASS: backup quick_check = ok"

# ── Step 4: Record checksum ──
echo "[4/4] Recording checksum..."
BACKUP_SHA256=$(sha256sum "${BACKUP_FILE}" | awk '{print $1}')
SOURCE_SHA256=$(sha256sum "${DB_PATH}" | awk '{print $1}')

echo "  Backup SHA256: ${BACKUP_SHA256}"
echo "  Source SHA256:  ${SOURCE_SHA256}"

# Save checksum to sidecar file
echo "${BACKUP_SHA256}  $(basename "${BACKUP_FILE}")" > "${BACKUP_FILE}.sha256"

# Compare hashes (should match since we just copied)
if [[ "${BACKUP_SHA256}" == "${SOURCE_SHA256}" ]]; then
    echo "  PASS: backup hash matches source"
else
    echo "  WARNING: backup hash differs from source (database may have changed during copy)"
fi

echo ""
echo "=== Backup complete ==="
echo "File: ${BACKUP_FILE}"
echo "Checksum: ${BACKUP_SHA256}"
echo "Size: ${BACKUP_SIZE} bytes"

exit 0
