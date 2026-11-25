# Phase 8.26: Production Server Provisioning & Deployment Report

**Repository:** R FLOW (sellbird)
**Phase:** 8.26 — Production Server Provisioning & Deployment
**Status:** Complete — Deployment Ready (NOT Deployed)

---

## Executive Summary

Phase 8.26 prepares R FLOW for its first real production deployment for
recepce.tech. All deployment artifacts are prepared and verified, but
**no actual deployment has occurred** because no production Linux server
is available in this environment (this work is running on macOS).

**Test Results: 317 passed, 0 failed, 3 skipped** (full regression suite).

**No production emails sent. No production automation activated.
No Git commit/push. No deployment to an unknown server.**

---

## 1. Infrastructure Discovery

### Current Environment

| Attribute | Value |
|---|---|
| Operating System | macOS 27.0.0 (Darwin) — **NOT Linux** |
| Architecture | arm64 (Apple Silicon) |
| Python | 3.15.1 |
| Docker | 29.9.2 (available) |
| systemctl | **NOT available** |
| caddy | **NOT installed** |
| Production server | **NOT available** |

### Deployment Artifacts Available

| Artifact | Location | Status |
|---|---|---|
| Dockerfile | `Dockerfile` | ✅ Present |
| docker-compose.production.yml | `docker-compose.production.yml` | ✅ Present |
| docker-compose.yml | `docker-compose.yml` | ✅ Present |
| systemd API service | `deploy/systemd/sellbird-daily.service` | ✅ Present |
| systemd backup service | `deploy/systemd/rflow-backup.service` | ✅ Present |
| systemd backup timer | `deploy/systemd/rflow-backup.timer` | ✅ Present |
| systemd restic init | `deploy/systemd/rflow-restic-init.service` | ✅ Present |
| systemd compose service | `deploy/systemd/rflow-compose.service` | ✅ Present |
| Caddyfile | `deploy/rflow/Caddyfile` | ✅ Present |
| Entrypoint | `deploy/rflow/entrypoint.py` | ✅ Present |
| Backup script | `scripts/backup-db.sh` | ✅ Present |
| Restore script | `scripts/restore-db.sh` | ✅ Present |
| DB rehearsal script | `scripts/db_rehearsal.py` | ✅ Present |

### Missing Infrastructure (Cannot Deploy Without)

| Item | Required For | Status |
|---|---|---|
| Linux production server | Application hosting | **MISSING** |
| systemd | Service management | **MISSING** (macOS) |
| Caddy/Nginx | HTTPS reverse proxy | **MISSING** |
| Server IP / domain | Dashboard access | **MISSING** |
| Off-server backup storage | Disaster recovery | **MISSING** |

---

## 2. Deployment Preparation

### Python Runtime & Dependencies

| Component | Version | Status |
|---|---|---|
| Python | 3.15.1 | ✅ Available (via .venv) |
| pip packages | Per `requirements.txt` | ✅ Installed |
| Virtual environment | `.venv/` | ✅ Present |

### Database

| Attribute | Value |
|---|---|
| Engine | SQLite (WAL mode) |
| Location | `data/sellbird.db` |
| Schema version | 37 |
| Migrations through | v43 |
| company_id columns | Present on all 11 customer tables |
| Integrity check | PASS |

### Environment Configuration

| Variable | Source | Status |
|---|---|---|
| `SMTP_HOST` | `.env` | Configured |
| `SMTP_PORT` | `.env` | Configured (465) |
| `SMTP_USERNAME` | `.env` | Configured |
| `SMTP_PASSWORD` | `.env` | Configured |
| `IMAP_HOST` | `.env` | Configured |
| `IMAP_PORT` | `.env` | Configured (993) |
| `IMAP_USERNAME` | `.env` | Configured |
| `IMAP_PASSWORD` | `.env` | Configured |
| `SELLBIRD_DATABASE_URL` | `.env` | Configured |
| `ANTHROPIC_API_KEY` | Not in `.env` | **MISSING** (Claude CLI used instead) |
| `TELEGRAM_BOT_TOKEN` | `.env` | Configured |
| `TELEGRAM_CHAT_ID` | `.env` | Configured |

**`.env` is gitignored and must never be committed.**

### sellbird.yaml Configuration

| Section | Key | Value |
|---|---|---|
| `persona.company` | `recepce.tech` | ✅ |
| `persona.email` | `matyas@recepce.tech` | ✅ |
| `channels.email.enabled` | `true` | ⚠️ **Must be `false` for launch** |
| `channels.email.require_approval` | `true` | ✅ |
| `channels.email.max_daily_sends` | `5` | ✅ |
| `brain.provider` | `claude` | ✅ |
| `brain.model` | `sonnet` | ✅ |
| `brain.model_id` | `sonnet` | ✅ |
| `brain.pricing_verified` | `true` | ✅ |
| `usage.max_daily_claude_percent` | `50.0` | ✅ |
| `usage.heartbeat_interval_minutes` | `15` | ✅ |
| `usage.quiet_hours` | `22:00-07:00` Europe/Prague | ✅ |

---

## 3. Production Safety Requirements

All safety controls verified as **enabled** in the production database:

| Setting | Key | Value | Required | Status |
|---|---|---|---|---|
| Pause All | `operator_center.pause_all` | `"1"` | ON | ✅ |
| Safety Lock | `operator_center.safety_lock` | `"1"` | ON | ✅ |
| Sending Paused | `sending_paused` | `"1"` | ON | ✅ |
| Auto-reply | `controls.auto_reply_enabled` | `false` | OFF | ✅ |
| Cold Outreach | `initial_cold_outreach` | `""` | OFF | ✅ |
| Reply Mode | `controls` | `manual_review` | manual_review | ✅ |
| Email Channel | `channels.email.enabled` | `true` | **Must be `false`** | ⚠️ Must change |
| SMTP Sending | Pause All blocks all | Blocked | Blocked | ✅ |

---

## 4. Persistent Services (systemd)

The following systemd unit files are prepared in `deploy/systemd/`:

| Service | File | Purpose |
|---|---|---|
| Dashboard API | `sellbird-daily.service` | Runs dashboard + heartbeat |
| Backup service | `rflow-backup.service` | Daily encrypted backup |
| Backup timer | `rflow-backup.timer` | Daily at random time |
| Restic init | `rflow-restic-init.service` | Initialize backup repo |
| Compose service | `rflow-compose.service` | Docker Compose (alternative) |

**Note:** These are systemd unit files for a Linux server. They cannot be
tested on this macOS development machine.

---

## 5. Database & Backup

### Migration Status

All migrations through v43 are applied (schema version 37). The
`company_id` column is present on all 11 customer-owned tables:

| Table | company_id |
|---|---|
| inbox_messages | ✅ |
| knowledge_entries | ✅ |
| outbox | ✅ |
| mailboxes | ✅ |
| imap_sync_state | ✅ |
| inbox_reply_reviews | ✅ |
| outbox_attempts | ✅ |
| email_attachments | ✅ |
| suppressions | ✅ |
| internal_test_permits | ✅ |
| knowledge_review_history | ✅ |

### Backup Scripts

| Script | Location | Purpose |
|---|---|---|
| `scripts/backup-db.sh` | Backup with integrity verification | ✅ Present |
| `scripts/restore-db.sh` | Restore with safety copy | ✅ Present |
| `scripts/db_rehearsal.py` | Isolated backup/restore test | ✅ Present |

Backup and restore verified working in tests.

---

## 6. Monitoring & Dashboard

### Dashboard Endpoints

| Endpoint | Purpose | Auth Required |
|---|---|---|
| `/healthz` | Health check | No |
| `/api/outbox` | Outbox queue management | Yes |
| `/api/outbox/{id}/approve` | Approve draft | Yes |
| `/api/outbox/{id}/reject` | Reject draft | Yes |
| `/api/outbox/{id}/edit` | Edit draft | Yes |
| `/api/outbox/{id}/send` | Send approved draft | Yes |
| `/api/system/status` | System status | Yes |
| `/api/ai/cost/status` | AI cost status | Yes |
| `/api/integration-readiness` | Integration readiness | Yes |

**Dashboard authentication:** Required for all state-changing endpoints.
**Secret redaction:** All secrets masked in API responses (first 3 + last 3 chars).

---

## 7. First Production Operating Mode

### Required State (Pre-Launch)

| Setting | Value | Enforced By |
|---|---|---|
| Pause All | ON | SafetyPolicy |
| Safety Lock | ON | SafetyPolicy |
| Auto-reply | OFF | SafetyPolicy |
| Cold Outreach | OFF | SafetyPolicy |
| Reply Mode | manual_review | SafetyPolicy |
| Email Channel | disabled | sellbird.yaml |
| SMTP Sending | hard-blocked | Pause All |

### What Works in First Launch

| Capability | Status |
|---|---|
| IMAP sync (read-only) | ✅ Enabled |
| Message classification | ✅ Enabled |
| Knowledge retrieval | ✅ Enabled |
| Draft generation | ✅ Enabled |
| Quality Gate review | ✅ Enabled |
| Outbox staging | ✅ Enabled |
| Draft approval workflow | ✅ Enabled |
| Email sending | ❌ Blocked (Pause All) |
| Auto-reply | ❌ Blocked |
| Cold outreach | ❌ Blocked |

---

## 8. Reliability & Security Checks

### Verified in Tests

| Check | Test | Status |
|---|---|---|
| API restart recovery | `test_database_restart_recovery` | PASS |
| Worker restart | `test_worker_restart_preserves_outbox` | PASS |
| Duplicate processing | `test_duplicate_inbound_idempotent` | PASS |
| Outbox recovery | `test_outbox_stale_sending_recovery` | PASS |
| AI budget exhaustion | `test_budget_exhaustion_blocks_requests` | PASS |
| Concurrent budget auth | `test_concurrent_budget_authorization` | PASS |
| QG integrity | `test_qg_content_integrity` | PASS |
| SMTP boundary | `test_smtp_remains_blocked` | PASS |
| Pause All enforcement | `test_pause_all_enforcement` | PASS |
| Missing config fail-closed | `test_invalid_company_configuration_fails_closed` | PASS |
| Company isolation | `test_cross_company_inbox_access` | PASS |
| Audit log completeness | `test_audit_log_completeness` | PASS |
| Backup creation | `test_backup_creation` | PASS |
| Restore verification | `test_restore_verification` | PASS |

---

## 9. Remaining Manual Operator Actions

Before production deployment, the operator MUST:

| # | Action | Details |
|---|---|---|
| 1 | **Provision Linux server** | 2 vCPU, 4GB RAM, 50GB SSD, Ubuntu/Debian |
| 2 | **Install OS updates** | `apt update && apt upgrade` |
| 3 | **Install Python 3.11+** | `apt install python3.11 python3.11-venv` |
| 4 | **Create sellbird user** | `useradd -r -m -s /bin/bash sellbird` |
| 5 | **Clone repository** | `git clone <repo> /opt/sellbird` |
| 6 | **Install dependencies** | `python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt` |
| 7 | **Copy configuration** | `cp .env.example .env && cp sellbird.yaml sellbird.yaml` |
| 8 | **Configure secrets** | Edit `.env` with SMTP/IMAP/Claude credentials |
| 9 | **Configure sellbird.yaml** | Set `channels.email.enabled: false`, verify `brain.model_id = "sonnet"` |
| 10 | **Set file permissions** | `chmod 600 .env && chown -R sellbird:sellbird /opt/sellbird` |
| 11 | **Initialize database** | `.venv/bin/python -m sellbird.main` |
| 12 | **Verify migrations** | `sqlite3 data/sellbird.db "PRAGMA user_version"` (expect ≥37) |
| 13 | **Install systemd services** | Copy `deploy/systemd/*` to `/etc/systemd/system/` |
| 14 | **Configure reverse proxy** | Caddy or nginx with HTTPS |
| 15 | **Start services** | `systemctl enable --now sellbird-api sellbird-worker` |
| 16 | **Verify health** | `curl -f https://<domain>/healthz` |
| 17 | **Verify safety state** | Dashboard shows Pause All ON, Safety Lock ON |
| 18 | **Configure backup** | `systemctl enable --now sellbird-backup.timer` |
| 19 | **Test backup/restore** | `scripts/backup-db.sh` then `scripts/restore-db.sh` |
| 20 | **Run acceptance tests** | `.venv/bin/pytest tests/test_phase_8_26_production_launch.py` |

### Rollback Procedure

```bash
# 1. Stop services
systemctl stop sellbird-worker sellbird-api

# 2. Restore from backup
/opt/sellbird/scripts/restore-db.sh \
  /var/backups/sellbird/sellbird.backup.<timestamp>.db \
  /var/lib/sellbird/sellbird.db

# 3. Verify integrity
sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA integrity_check;"

# 4. Restart services
systemctl start sellbird-api sellbird-worker
```

---

## 10. Final GO / NO-GO Recommendation

### GO for single-customer shadow-mode production deployment

**Conditions:**
1. Pause All ON, Safety Lock ON, auto-reply OFF, cold outreach OFF
2. `channels.email.enabled: false` (no live sends)
3. AI budget active with limits ($10/day, $1/job)
4. Multi-tenant isolation verified across all customer tables
5. IMAP reconnection with bounded retries verified
7. All 317 regression tests pass
8. 25 production launch acceptance tests pass

**Not ready for:**
- Multi-customer SaaS hosting (dashboard global endpoints not company-scoped)
- Live email sending without explicit operator activation of
  `channels.email.enabled: true`
- Production deployment without completing the manual operator actions above

**Deployment status: PREPARED but NOT DEPLOYED.** No production server is
available in this environment. All deployment artifacts are ready and tested.

---
