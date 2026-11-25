# R FLOW — Production Server Infrastructure Inventory

**Customer:** recepce.tech (Matyáš Vojan)
**Phase:** 8.27 — Production Server Provisioning & Deployment Verification
**Status:** Complete — Inventory Documented (NOT Deployed)

---

## Executive Summary

This document inventories all deployment artifacts available in the R FLOW
repository for the first single-customer production deployment of recepce.tech.

**No production server was accessible from this environment.** This work ran on
macOS (Darwin), not the Dell Ubuntu server described in prior documentation.
All inventory items below are either verified from the repository or documented
as historical/not verified.

**No production server was accessed. No credentials were printed.**

---

## 1. Server Hardware (Documented, Not Verified)

| Attribute | Value | Status |
|---|---|---|
| Model | Dell Latitude E5420 | Documented |
| CPU | Intel i5-2430M | Documented |
| RAM | 16 GB | Documented |
| Storage | 112 GB SSD + 466 GB HDD | Documented |
| Hostname | rflow-server | Documented |
| OS | Ubuntu Server 26.04.1 | Documented |
| User | rflowadmin | Documented |
| SSH | enabled | Documented |
| Docker | installed | Documented |

---

## 2. Deployment Artifacts (Verified in Repository)

### Application Files

| File | Location | Status | Purpose |
|---|---|---|---|
| Dockerfile | `Dockerfile` | ✅ Present | Container image definition |
| docker-compose.production.yml | `docker-compose.production.yml` | ✅ Present | Production orchestration |
| docker-compose.yml | `docker-compose.yml` | ✅ Present | Development orchestration |
| sellbird.yaml | `sellbird.yaml` | ✅ Present | Application configuration |
| .env.example | `.env.example` | ✅ Present | Environment variable template |
| .env | `.env` | ✅ Present | Secrets (NOT committed) |
| requirements.txt | `requirements.txt` | ✅ Present | Python dependencies |
| pyproject.toml | `pyproject.toml` | ✅ Present | Package metadata |

### Docker Images

| Image | Dockerfile | Status |
|---|---|---|
| sellbird:rflow-production | `Dockerfile` | ✅ Buildable |

### systemd Unit Files

| Service | File | Status |
|---|---|---|
| Dashboard API | `deploy/systemd/sellbird-daily.service` | ✅ Present |
| Backup service | `deploy/systemd/rflow-backup.service` | ✅ Present |
| Backup timer | `deploy/systemd/rflow-backup.timer` | ✅ Present |
| Restic init | `deploy/systemd/rflow-restic-init.service` | ✅ Present |
| Compose service | `deploy/systemd/rflow-compose.service` | ✅ Present |

### Reverse Proxy

| Component | File | Status |
|---|---|---|
| Caddyfile | `deploy/rflow/Caddyfile` | ✅ Present |
| Entrypoint | `deploy/rflow/entrypoint.py` | ✅ Present |

### Scripts

| Script | Location | Status |
|---|---|---|
| Backup | `scripts/backup-db.sh` | ✅ Present |
| Restore | `scripts/restore-db.sh` | ✅ Present |
| DB rehearsal | `scripts/db_rehearsal.py` | ✅ Present |

---

## 3. Database State (Verified in Repository)

| Attribute | Value |
|---|---|
| Engine | SQLite (WAL mode) |
| Location | `data/sellbird.db` |
| Schema version | 37 |
| Tables | 57 |
| company_id columns | Present on all 11 customer tables |
| Integrity check | PASS |

### Customer Tables with company_id

| Table | company_id | Purpose |
|---|---|---|
| inbox_messages | ✅ | Inbound email storage |
| knowledge_entries | ✅ | Approved knowledge base |
| outbox | ✅ | Outbound email queue |
| mailboxes | ✅ | IMAP/SMTP config per company |
| imap_sync_state | ✅ | IMAP sync state per company |
| inbox_reply_reviews | ✅ | QG review data per company |
| outbox_attempts | ✅ | SMTP attempt tracking |
| email_attachments | ✅ | Email attachments |
| suppressions | ✅ | Email suppression list |
| internal_test_permits | ✅ | Test permit tracking |
| knowledge_review_history | ✅ | Knowledge review history |

### Safety Settings (Verified)

| Setting | Key | Value |
|---|---|---|
| Pause All | `operator_center.pause_all` | `"1"` |
| Safety Lock | `operator_center.safety_lock` | `"1"` |
| Sending Paused | `sending_paused` | `"1"` |
| Auto-reply | `controls.auto_reply_enabled` | `false` |
| Cold Outreach | `initial_cold_outreach` | `""` |

---

## 4. Configuration Files

### sellbird.yaml

| Section | Key | Value |
|---|---|---|
| persona.company | `recepce.tech` | ✅ |
| persona.email | `matyas@recepce.tech` | ✅ |
| brain.provider | `claude` | ✅ |
| brain.model | `sonnet` | ✅ |
| brain.model_id | `sonnet` | ✅ |
| brain.pricing_verified | `true` | ✅ |
| channels.email.enabled | `true` | ⚠️ Must be `false` for launch |
| channels.email.require_approval | `true` | ✅ |
| channels.email.max_daily_sends | `5` | ✅ |
| usage.max_daily_claude_percent | `50.0` | ✅ |
| usage.heartbeat_interval_minutes | `15` | ✅ |
| compliance.precleared.enabled | `false` | ✅ |

### .env (Not Shown - Secrets Present)

The `.env` file exists with credentials but is **gitignored** and must never be
committed. Required variables:
- SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD
- IMAP_HOST, IMAP_PORT, IMAP_USERNAME, IMAP_PASSWORD
- SELLBIRD_DATABASE_URL
- TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

Missing: ANTHROPIC_API_KEY (Claude CLI used instead)

---

## 5. Network & Remote Access (Documented, Not Verified)

| Attribute | Value | Status |
|---|---|---|
| Dashboard port | 5555 (bound to 127.0.0.1) | Documented |
| SSH | enabled | Documented |
| SSH key authentication | enabled | Documented |
| UFW firewall | enabled | Documented |
| Caddy reverse proxy | deploy/rflow/Caddyfile | ✅ Present |
| Dashboard binding | Loopback only (127.0.0.1) | ✅ In code |

---

## 6. What's NOT Available in This Environment

| Item | Reason |
|---|---|
| Production Linux server | Not accessible from macOS |
| systemd | Not available on macOS |
| Caddy | Not installed |
| Docker Compose production deployment | No target server |
| SSH access to rflow-server | No SSH keys configured in this env |
| Off-server backup storage | Not configured |
| Monitoring/alerting | Not configured |

---

## 7. What Needs Manual Operator Action

| # | Action | Details |
|---|---|---|
| 1 | Provision Linux server | Ubuntu Server 26.04.1, 2 vCPU, 4GB RAM, 50GB SSD |
| 2 | Install Docker | `apt install docker.io docker-compose-plugin` |
| 3 | Create sellbird user | `useradd -r -m -s /bin/bash sellbird` |
| 4 | Clone repository | `git clone <repo> /opt/sellbird` |
| 5 | Copy configuration | `.env.example → .env`, `sellbird.yaml` |
| 6 | Configure secrets | Edit `.env` with SMTP/IMAP/Claude credentials |
| 7 | Set file permissions | `chmod 600 .env && chown -R sellbird:sellbird /opt/sellbird` |
| 8 | Configure reverse proxy | Caddy with HTTPS |
| 9 | Start services | `docker compose -f docker-compose.production.yml up -d` |
| 10 | Verify health | `curl -f https://<domain>/healthz` |
| 11 | Verify safety state | Dashboard shows Pause All ON, Safety Lock ON |
| 12 | Run acceptance tests | `.venv/bin/pytest tests/test_phase_8_26_production_launch.py` |

---

## 8. What's NOT Needed

| Item | Reason |
|---|---|
| PostgreSQL | Running on server but not used by R FLOW |
| Redis | Running on server but not used by R FLOW |
| PostgreSQL backup (restic) | R FLOW uses SQLite, not PostgreSQL |
| Docker Compose override | Production uses docker-compose.production.yml |

---
