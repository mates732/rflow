# R FLOW — Production Incident Recovery

**Customer:** recepce.tech
**Phase:** 8.26 — Production Launch
**Status:** Designed

---

## Overview

This runbook covers incident recovery procedures for the R FLOW production
deployment. All procedures assume the system is running in shadow mode
(manual review, Pause All ON, SMTP blocked) unless explicitly stated
otherwise.

---

## Emergency Stops

### Pause All (Immediate Send Block)

**When:** Any suspected incorrect AI response, data exposure, or
unauthorized sending risk.

**How:**
1. Open dashboard: `https://<server-domain>/`
2. Navigate to Operator Center → Pause All
3. Toggle ON
4. Verify dashboard shows "Pause All: ON"

**Effect:** All outbound email sending is immediately blocked. No new
emails can be sent until Pause All is turned OFF.

### Safety Lock (Absolute Block)

**When:** Pause All alone is insufficient (e.g., suspected dashboard
compromise).

**How:**
1. Dashboard → Operator Center → Safety Lock
2. Toggle ON

**Effect:** Absolute block on all sending. Overrides all other settings.

---

## Database Recovery

### Corruption Detection

```bash
# 1. Stop services
systemctl stop sellbird-worker sellbird-api

# 2. Check integrity
sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA integrity_check;"
# Expected: ok

# 3. If failed, restore from backup
/opt/sellbird/scripts/restore-db.sh \
  /var/backups/sellbird/sellbird.backup.<latest>.db \
  /var/lib/sellbird/sellbird.db
```

### Restore Procedure

```bash
# 1. Stop services
systemctl stop sellbird-worker sellbird-api

# 2. Create safety copy of current (potentially corrupt) DB
cp /var/lib/sellbird/sellbird.db /var/lib/sellbird/sellbird.db.pre-restore.$(date +%Y%m%d%H%M%SZ)

# 3. Restore from backup
/opt/sellbird/scripts/restore-db.sh \
  /var/backups/sellbird/<backup-file>.db \
  /var/lib/sellbird/sellbird.db

# 4. Verify restored database
sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA integrity_check;"
# Expected: ok

# 5. Restart services
systemctl start sellbird-api sellbird-worker
```

### Backup Verification

```bash
# Run backup
/opt/sellbird/scripts/backup-db.sh \
  /var/lib/sellbird/sellbird.db \
  /var/backups/sellbird/sellbird.backup.$(date +%Y%m%d%H%M%SZ).db

# Verify backup
sqlite3 /var/backups/sellbird/<backup-file>.db "PRAGMA integrity_check;"
# Expected: ok

# Verify schema version
sqlite3 /var/backups/sellbird/<backup-file>.db "PRAGMA user_version;"
# Expected: >= 37
```

---

## Service Recovery

### API Service Restart

```bash
systemctl restart sellbird-api
systemctl status sellbird-api
curl -f https://<server-domain>/healthz
```

### Worker Service Restart

```bash
systemctl restart sellbird-worker
systemctl status sellbird-worker
```

### Full Server Reboot

```bash
# 1. Stop services gracefully
systemctl stop sellbird-worker sellbird-api

# 2. Reboot server
reboot

# 3. After reboot, verify services auto-start
systemctl status sellbird-api
systemctl status sellbird-worker
curl -f https://<server-domain>/healthz
```

---

## Credential Rotation

### SMTP/IMAP Password Rotation

**When:** Mailbox compromise suspected.

**How:**
1. Turn ON Pause All via dashboard
2. Change passwords via Zoho admin console
3. Revoke app passwords
4. Update `.env` on the server with new credentials
5. Restart services: `systemctl restart sellbird-api sellbird-worker`
6. Turn OFF Pause All when ready

**Warning:** Never print passwords in logs or reports.

---

## Company Data Isolation Recovery

### Cross-Company Data Leak

**Immediate action:**
1. Turn ON Pause All via dashboard
2. Identify affected company_ids via audit_log
3. Review `audit_log` table for unauthorized access
4. Revoke any compromised operator credentials
5. Rotate SMTP/IMAP passwords if mailbox compromised

**Follow-up:**
1. Verify company_id constraints on all tables
2. Review dashboard company-scoping logic
3. Test cross-company access prevention

---

## AI Budget Recovery

### Budget Exhaustion

**Symptom:** Quality Gate returns BLOCKED or drafts fail to generate.

**Recovery:**
1. Check budget status: Dashboard → Settings → AI Budget
2. If daily budget exhausted: Wait until daily reset or operator increases budget
3. If per-job budget exhausted: Review draft complexity, reduce output tokens
4. Operator activates new budget via CostControlManager (not automatic)

**Warning:** Budget activation is never automatic. Operator must explicitly
authorize any budget changes.

---

## Log Locations

| Log | Location |
|---|---|
| Application | `/var/log/sellbird/sellbird.log` |
| Dashboard | `/var/log/sellbird/dashboard.log` |
| Worker | `/var/log/sellbird/worker.log` |
| Systemd | `journalctl -u sellbird-api` / `journalctl -u sellbird-worker` |
| Backup | `/var/log/sellbird/backup.log` |

---

## Contact Escalation

| Level | Contact | Method |
|---|---|---|
| Level 1 | Operator | Dashboard → Settings → Operator |
| Level 2 | System Admin | SSH access to server |
| Level 3 | Developer | GitHub issue: ethanplusai/sellbird |

---
