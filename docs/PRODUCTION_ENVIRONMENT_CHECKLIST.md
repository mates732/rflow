# R FLOW — Production Environment Checklist

**Customer:** recepce.tech
**Phase:** 8.26 — Production Launch
**Status:** Checklist

---

## Pre-Deployment Checklist

Complete all items before launching the production server.

### Server Provisioning

| # | Action | Command/Location | Status |
|---|---|---|---|
| 1 | Provision Linux server | 2 vCPU, 4GB RAM, 50GB SSD | ☐ |
| 2 | Install OS updates | `apt update && apt upgrade -y` | ☐ |
| 3 | Install Python 3.11+ | `apt install python3.11 python3.11-venv python3-pip` | ☐ |
| 4 | Create sellbird user | `useradd -r -m -s /bin/bash sellbird` | ☐ |
| 5 | Clone repository | `git clone <repo> /opt/sellbird` | ☐ |
| 6 | Create data directory | `mkdir -p /var/lib/sellbird /var/log/sellbird /var/backups/sellbird` | ☐ |
| 7 | Set directory permissions | `chown -R sellbird:sellbird /opt/sellbird /var/lib/sellbird /var/log/sellbird /var/backups/sellbird` | ☐ |

### Configuration

| # | Action | File | Status |
|---|---|---|---|
| 8 | Copy environment template | `cp .env.example .env` | ☐ |
| 9 | Configure SMTP/IMAP credentials | Edit `.env` | ☐ |
| 10 | Configure Claude API key | Edit `.env` | ☐ |
| 11 | Verify sellbird.yaml | `brain.model_id = "sonnet"` | ☐ |
| 12 | Disable email sending | `channels.email.enabled: false` | ☐ |
| 13 | Set file permissions | `chmod 600 .env` | ☐ |
| 14 | Install Python deps | `.venv/bin/pip install -r requirements.txt` | ☐ |

### Database Initialization

| # | Action | Command | Status |
|---|---|---|---|
| 15 | Initialize database | `.venv/bin/python -m sellbird.main` | ☐ |
| 16 | Verify migrations | `sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA user_version"` (expect ≥37) | ☐ |
| 17 | Verify company_id columns | `PRAGMA table_info(inbox_messages)` | ☐ |
| 18 | Verify safety state | `SELECT key, value FROM settings WHERE key LIKE 'operator_center%'` | ☐ |

### Service Installation

| # | Action | Command | Status |
|---|---|---|---|
| 19 | Install systemd units | Copy `deploy/systemd/*` to `/etc/systemd/system/` | ☐ |
| 18 | Enable services | `systemctl enable sellbird-api sellbird-worker sellbird-backup.timer` | ☐ |
| 19 | Start services | `systemctl start sellbird-api sellbird-worker` | ☐ |
| 20 | Configure Caddy/Nginx | Copy `deploy/rflow/Caddyfile`, obtain SSL cert | ☐ |

### Post-Deployment Verification

| # | Action | Command | Status |
|---|---|---|---|
| 21 | Health check | `curl -f https://<domain>/healthz` | ☐ |
| 22 | Verify Pause All | Dashboard → Settings → Operator Center | ☐ |
| 23. | Verify Safety Lock | Dashboard → Settings → Operator Center | ☐ |
| 24. | Verify SMTP blocked | Pause All is ON | ☐ |
| 25. | Run acceptance tests | `.venv/bin/pytest tests/test_phase_8_26_production_launch.py` | ☐ |
| 26. | Run full regression | `.venv/bin/pytest tests/ -m "not integration"` | ☐ |
| 27. | Test backup | `scripts/backup-db.sh` | ☐ |
| 28. | Test restore | `scripts/restore-db.sh` | ☐ |

---

## Deployment Commands (Reference)

```bash
# 1. Stop services (if upgrading)
systemctl stop sellbird-worker sellbird-api

# 2. Backup database
/opt/sellbird/scripts/backup-db.sh

# 3. Deploy new code
git pull
.venv/bin/pip install -r requirements.txt

# 4. Restart services
systemctl start sellbird-api sellbird-worker

# 5. Verify health
curl -f https://<server-domain>/healthz
```

---

## Emergency Contacts

| Role | Contact | Method |
|---|---|---|
| Operator | Matyáš Vojan | Dashboard → Settings → Operator |
| System Admin | SSH access to server | `ssh sellbird@<server-ip>` |
| Developer | GitHub issue | ethanplusai/sellbird |

---
