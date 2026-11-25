#!/bin/bash
# =============================================================================
# R FLOW — Server Diagnostics Script
#
# Read-only diagnostic script for the R FLOW production server.
# Safe to run over SSH. No secrets in output. No configuration changes.
# No package installation. No database writes.
#
# Usage:
#   ./scripts/server-diagnostics.sh              (run locally)
#   ssh user@server 'bash -s' < scripts/server-diagnostics.sh  (run over SSH)
#
# Exit status:
#   0 - All diagnostics passed
#   1 - One or more diagnostic checks failed
# =============================================================================
set -euo pipefail

# =============================================================================
# Output helpers
# =============================================================================
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

FAIL_COUNT=0

pass() {
    echo -e "${GREEN}[PASS]${NC} $1"
}

fail() {
    echo -e "${RED}[FAIL]${NC} $1"
    FAIL_COUNT=$((FAIL_COUNT + 1))
}

info() {
    echo -e "${YELLOW}[INFO]${NC} $1"
}

section() {
    echo ""
    echo "========================================================================"
    echo " $1"
    echo "========================================================================"
}

# =============================================================================
# Section 1: System Information
# =============================================================================
section "System Information"

info "OS: $(cat /etc/os-release 2>/dev/null | grep PRETTY_NAME | cut -d= -f2 | tr -d '"' || echo 'unavailable')"
info "Hostname: $(hostname 2>/dev/null || echo 'unavailable')"
info "Kernel: $(uname -r 2>/dev/null || echo 'unavailable')"
info "Uptime: $(uptime 2>/dev/null || echo 'unavailable')"
info "Date: $(date 2>/dev/null || echo 'unavailable')"

# =============================================================================
# Section 2: CPU and Memory
# =============================================================================
section "CPU and Memory"

if command -v nproc >/dev/null 2>&1; then
    info "CPU cores: $(nproc)"
else
    fail "nproc command not available"
fi

if command -v free >/dev/null 2>&1; then
    info "Memory: $(free -h 2>/dev/null | head -2)"
else
    fail "free command not available"
fi

if command -v lscpu >/dev/null 2>&1; then
    info "CPU model: $(lscpu 2>/dev/null | grep 'Model name' | head -1 | sed 's/Model name: *//' || echo 'unavailable')"
else
    info "CPU model: $(uname -m 2>/dev/null || echo 'unavailable')"
fi

# =============================================================================
# Section 3: Disk Usage
# =============================================================================
section "Disk Usage"

if command -v df >/dev/null 2>&1; then
    info "Disk usage:"
    df -h 2>/dev/null || fail "df command failed"
else
    fail "df command not available"
fi

# =============================================================================
# Section 4: Docker and Container Status
# =============================================================================
section "Docker and Container Status"

if command -v docker >/dev/null 2>&1; then
    info "Docker version: $(docker --version 2>/dev/null || echo 'unavailable')"
    if docker info >/dev/null 2>&1; then
        info "Docker daemon: running"
        info "Running containers:"
        docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}" 2>/dev/null || fail "docker ps failed"
        info "Docker volumes:"
        docker volume ls 2>/dev/null || fail "docker volume ls failed"
    else
        fail "Docker daemon not running"
    fi
else
    fail "docker command not available"
fi

if command -v docker-compose >/dev/null 2>&1 || command -v docker >/dev/null 2>&1; then
    if docker compose version >/dev/null 2>&1; then
        info "Docker Compose version: $(docker compose version 2>/dev/null || echo 'unavailable')"
    else
        info "Docker Compose: not available as plugin"
    fi
else
    info "Docker Compose: not available"
fi

# =============================================================================
# Section 5: R FLOW Application Status
# =============================================================================
section "R FLOW Application Status"

# Check for R FLOW application directory
RFLOW_DIRS=("/opt/sellbird" "/opt/rflow/app" "/home/sellbird/sellbird" "/home/rflowadmin/sellbird" "./sellbird")
RFLOW_DIR=""
for d in "${RFLOW_DIRS[@]}"; do
    if [ -d "$d" ]; then
        RFLOW_DIR="$d"
        info "R FLOW directory found: $d"
        break
    fi
done

if [ -z "$RFLOW_DIR" ]; then
    fail "R FLOW application directory not found in common locations"
fi

if [ -n "$RFLOW_DIR" ]; then
    info "R FLOW directory: $RFLOW_DIR"
    if [ -f "$RFLOW_DIR/sellbird.yaml" ]; then
        info "sellbird.yaml: present"
    else
        fail "sellbird.yaml not found in $RFLOW_DIR"
    fi
    if [ -f "$RFLOW_DIR/.env" ]; then
        info ".env: present (secrets not displayed)"
    else
        info ".env: not found (may be configured elsewhere)"
    fi
    if [ -d "$RFLOW_DIR/sellbird" ]; then
        info "sellbird package: present"
    else
        fail "sellbird package not found in $RFLOW_DIR"
    fi
fi

# Check for virtual environment
if [ -n "$RFLOW_DIR" ] && [ -d "$RFLOW_DIR/.venv" ]; then
    info "Virtual environment: present at $RFLOW_DIR/.venv"
elif [ -n "$RFLOW_DIR" ]; then
    fail "Virtual environment not found at $RFLOW_DIR/.venv"
fi

# =============================================================================
# Section 6: Listening Ports
# =============================================================================
section "Listening Ports"

if command -v ss >/dev/null 2>&1; then
    info "Listening TCP ports:"
    ss -tlnp 2>/dev/null || fail "ss command failed"
elif command -v netstat >/dev/null 2>&1; then
    info "Listening TCP ports:"
    netstat -tlnp 2>/dev/null || fail "netstat command failed"
else
    fail "Neither ss nor netstat command available"
fi

# =============================================================================
# Section 7: Database Status
# =============================================================================
section "Database Status"

if [ -n "$RFLOW_DIR" ] && [ -f "$RFLOW_DIR/data/sellbird.db" ]; then
    DB_PATH="$RFLOW_DIR/data/sellbird.db"
    info "Database file: $DB_PATH"
    if command -v sqlite3 >/dev/null 2>&1; then
        info "Schema version: $(sqlite3 "$DB_PATH" "PRAGMA user_version;" 2>/dev/null || echo 'unavailable')"
        info "Integrity check: $(sqlite3 "$DB_PATH" "PRAGMA integrity_check;" 2>/dev/null || echo 'failed')"
    else
        info "sqlite3 command not available - cannot check database"
    fi
elif [ -n "$RFLOW_DIR" ]; then
    fail "Database file not found at $RFLOW_DIR/data/sellbird.db"
else
    info "Database location: not determined (R FLOW directory not found)"
fi

# =============================================================================
# Section 8: Safety State (from database)
# =============================================================================
section "Safety State"

if [ -n "$RFLOW_DIR" ] && [ -f "$RFLOW_DIR/data/sellbird.db" ] && command -v sqlite3 >/dev/null 2>&1; then
    DB_PATH="$RFLOW_DIR/data/sellbird.db"
    info "Pause All: $(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='operator_center.pause_all';" 2>/dev/null || echo 'unavailable')"
    info "Safety Lock: $(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='operator_center.safety_lock';" 2>/dev/null || echo 'unavailable')"
    info "Sending Paused: $(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='sending_paused';" 2>/dev/null || echo 'unavailable')"
    info "Cold Outreach: $(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='initial_cold_outreach';" 2>/dev/null || echo 'unavailable')"
elif [ -n "$RFLOW_DIR" ]; then
    fail "Cannot check safety state - sqlite3 not available or database not found"
fi

# =============================================================================
# Section 9: Backup Status
# =============================================================================
section "Backup Status"

if [ -n "$RFLOW_DIR" ] && [ -d "$RFLOW_DIR/data/backups" ]; then
    info "Backup directory: $RFLOW_DIR/data/backups"
    ls -lh "$RFLOW_DIR/data/backups/" 2>/dev/null || fail "Cannot list backup directory"
elif [ -n "$RFLOW_DIR" ]; then
    info "Backup directory: not found at $RFLOW_DIR/data/backups"
else
    info "Backup directory: not determined (R FLOW directory not found)"
fi

# =============================================================================
# Section 10: SSH Access
# =============================================================================
section "SSH Access"

if command -v ssh >/dev/null 2>&1; then
    info "SSH client: available"
    if [ -f ~/.ssh/id_ed25519.pub ] || [ -f ~/.ssh/id_rsa.pub ]; then
        info "SSH public key: present"
    else
        info "SSH public key: not found in ~/.ssh/"
    fi
else
    fail "SSH client not available"
fi

# =============================================================================
# Summary
# =============================================================================
section "Summary"

if [ "$FAIL_COUNT" -eq 0 ]; then
    echo -e "${GREEN}All diagnostics passed.${NC}"
    exit 0
else
    echo -e "${RED}$FAIL_COUNT diagnostic check(s) failed.${NC}"
    exit 1
fi