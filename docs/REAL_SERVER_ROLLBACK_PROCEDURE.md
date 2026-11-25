# R FLOW — Production Server Rollback Procedure

**Customer:** recepce.tech (Matyáš Vojan)
**Phase:** 8.27 — Production Server Provisioning & Deployment Verification
**Status:** Complete

---

## Executive Summary

This runbook covers rollback procedures for the R FLOW production deployment.
Rollback is used when a deployment or update introduces issues that cannot be
quickly fixed forward.

**No production emails sent. No production automation activated.**

---

## 1. When to Rollback

Rollback is appropriate when:

| Condition | Example |
|---|---|
| Application fails to start | Docker container crashes on startup |
| Database migration fails | Schema migration leaves database in inconsistent state |
| Safety controls disabled | Pause All or Safety Lock accidentally turned OFF |
| Data corruption | SQLite database shows integrity check failure |
| Security incident | Credentials leaked or unauthorized access detected |
| Performance degradation | Application becomes unresponsive or extremely slow |

**Do NOT rollback for:**
- Minor UI issues
- Single message delivery failure (handle via dashboard instead)
- Temporary network blips

---

## 2. Rollback Procedure

### Step 1: Stop Services

```bash
# Stop the worker first (prevents new outbound processing)
systemctl stop sellbird-worker

# Then stop the API/dashboard
systemctl stop sellbird-api

# Verify both are stopped
systemctl status sellbird-api sellbird-worker
```

### Step 2: Create Safety Copy

Before restoring, create a safety copy of the current (potentially problematic)
database:

```bash
cp /var/lib/sellbird/sellbird.db /var/lib/sellbird/sellbird.db.pre-rollback.$(date +%Y%m%d%H%M%SZ)
```

### Step 3: Restore from Backup

```bash
# Find the most recent good backup
ls -la /var/backups/sellbird/

# Restore from the last known-good backup
/opt/sellbird/scripts/restore-db.sh \
  /var/backups/sellbird/sellbird.backup.<known-good-timestamp>.db \
  /var/lib/sellbird/sellbird.db
```

The restore script will:
1. Verify backup integrity (PRAGMA integrity_check)
2. Create a safety copy of the existing database
3. Copy the backup to the target location
4. Verify restored database integrity
5. Verify SHA256 checksum match

### Step 4: Verify Restored Database

```bash
# Check schema version
sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA user_version;"
# Expected: >= 37

# Check integrity
sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA integrity_check;"
# Expected: ok

# Verify safety state
sqlite3 /var/lib/sellbird/sellbird.db \
  "SELECT key, value FROM settings WHERE key IN ('operator_center.pause_all','operator_center.safety_lock','sending_paused');"
# Expected: all = "1"
```

### Step 5: Restart Services

```bash
systemctl start sellbird-api
systemctl start sellbird-worker

# Verify health
curl -f https://<server-domain>/healthz
```

### Step 6: Verify Safety State

```bash
# Verify Pause All is ON
sqlite3 /var/lib/sellbird/sellbird.db \
  "SELECT value FROM settings WHERE key='operator_center.pause_all';"
# Expected: "1"

# Verify Safety Lock is ON
sqlite3 /var/lib/sellbird/sellbird.db \
  "SELECT value FROM settings WHERE key='operator_center.safety_lock';"
# Expected: "1"

# Verify Sending Paused is ON
sqlite3 /var/lib/sellbird/sellbird.db \
  "SELECT value FROM settings WHERE key='sending_paused';"
# Expected: "1"
```

---

## 3. Rollback Scenarios

### Scenario A: Application Fails to Start

**Symptoms:** sellbird-api or sellbird-worker service fails repeatedly.

**Procedure:**
1. Stop both services
2. Roll back application code: `git checkout <previous-version>`
3. Reinstall dependencies: `.venv/bin/pip install -r requirements.txt`
4. Restart services
5. Verify health

### Scenario B: Database Migration Fails

**Symptoms:** `PRAGMA user_version` is incorrect or database integrity check fails.

**Procedure:**
1. Stop both services
2. Restore database from last known-good backup
3. Restart services
4. Verify schema version and integrity

### Scenario C: Safety Controls Disabled

**Symptoms:** Pause All or Safety Lock is OFF when it should be ON.

**Procedure:**
1. Stop sellbird-worker (prevents any sending)
2. Restore safety settings:
   ```bash
   sqlite3 /var/lib/sellbird/sellbird.db \
     "UPDATE settings SET value='1' WHERE key IN ('operator_center.pause_all','operator_center.safety_lock','sending_paused');"
   ```
3. Verify settings
4. Restart services

### Scenario D: Unauthorized Data Access Detected

**Symptoms:** Cross-company data access detected in audit log.

**Procedure:**
1. Turn ON Pause All immediately
2. Review audit_log table for unauthorized access
3. Restore database from pre-incident backup
4. Revoke compromised credentials
5. Rotate SMTP/IMAP passwords
6. Restart services with Pause All still ON
7. Investigate and fix the isolation bug before re-enabling

---

## 4. Rollback Verification

After any rollback, verify:

| Check | Command | Expected |
|---|---|---|
| Database integrity | `sqlite3 db "PRAGMA integrity_check;"` | `ok` |
| Schema version | `sqlite3 db "PRAGMA user_version;"` | `>= 37` |
| Pause All | `sqlite3 db "SELECT value FROM settings WHERE key='operator_center.pause_all';"` | `"1"` |
| Safety Lock | `sqlite3 db "SELECT value FROM settings WHERE key='operator_center.safety_lock';"` | `"1"` |
| Sending Paused | `sqlite3 db "SELECT value FROM settings WHERE key='sending_paused';"` | `"1"` |
| Auto-reply OFF | `sqlite3 db "SELECT value FROM settings WHERE key='operator_center.controls';"` | `auto_reply_enabled: false` |
| Cold Outreach OFF | `sqlite3 db "SELECT value FROM settings WHERE key='initial_cold_outreach';"` | `""` or null |
| API health | `curl -f https://<domain>/healthz` | 200 OK |
| Worker running | `systemctl status sellbird-worker` | active (running) |

---

## 5. Post-Rollback Checklist

| # | Action | Status |
|---|---|---|
| 1 | Services restarted | ☐ |
| 2 | Health endpoint responding | ☐ |
| 3 | Safety controls verified | ☐ |
| 4 | No unauthorized sends in outbox | ☐ |
| 5 | Audit log reviewed | ☐ |
| 6 | Operator notified | ☐ |
| 7 | Incident documented | ☐ |

---

## 6. Rollback Limitations

| Limitation | Mitigation |
|---|---|
| Messages sent before rollback cannot be recalled | Add recipient to suppressions list |
| Database changes after backup are lost | Accept data loss for affected period |
| AI budget reservations not rolled back | Budget may be temporarily reduced |
| Outbox items in "sending" state may be lost | Review and recreate if needed |

---

## 7. Emergency Contacts

| Role | Contact | Method |
|---|---|---|
| Operator | Matyáš Vojan | Dashboard → Settings → Operator |
| System Admin | SSH access to server | `ssh sellbird@<server-ip>` |
| Developer | GitHub issue | ethanplusai/sellbird |

---
