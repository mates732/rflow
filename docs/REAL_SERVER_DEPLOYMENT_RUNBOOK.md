# R FLOW — Production Deployment Runbook

**Customer:** recepce.tech (Matyáš Vojan)
**Phase:** 8.27 — Production Server Provisioning & Deployment Verification
**Status:** Deployment Ready (NOT Deployed)

---

## Executive Summary

This runbook prepares R FLOW for its first real production deployment for
recepce.tech. All deployment artifacts are prepared and verified, but **no
actual deployment has occurred** because no production server is accessible in
this environment.

**No production emails sent. No production automation activated. No Git commit/push.
No server accessed. No server modified.**

---

## 1. Server Provisioning Checklist

Complete all items before deploying:

| # | Action | Command/Location | Status |
|---|---|---|---|
| 1 | Provision Linux server | Ubuntu Server 26.04.1, 2 vCPU, 4GB RAM, 50GB SSD | ☐ |
| 2 | Install OS updates | `apt update && apt upgrade -y` | ☐ |
| 3 | Install Python 3.11+ | `apt install python3.11 python3.11-venv` | ☐ |
| 4 | Create sellbird user | `useradd -r -m -s /bin/bash sellbird` | ☐ |
| 5 | Clone repository | `git clone <repo> /opt/sellbird` | ☐ |
| 6 | Install dependencies | `python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt` | ☐ |
| 7 | Copy configuration | `cp .env.example .env && cp sellbird.yaml sellbird.yaml` | ☐ |
| 8 | Configure secrets | Edit `.env` with SMTP/IMAP/Claude credentials | ☐ |
| 9 | Configure sellbird.yaml | Verify `brain.model_id = "sonnet"`, `channels.email.enabled: false` | ☐ |
| 10 | Set file permissions | `chmod 600 .env && chown -R sellbird:sellbird /opt/sellbird` | ☐ |
| 11 | Install systemd services | Copy `deploy/systemd/*` to `/etc/systemd/system/` | ☐ |
| 14 | Configure Caddy/Nginx | Copy `deploy/rflow/Caddyfile`, configure SSL | ☐ |
| 15 | Start services | `systemctl enable --now sellbird-api sellbird-worker` | ☐ |
| 16 | Verify health | `curl -f https://<domain>/healthz` | ☐ |
| 17 | Verify safety state | Dashboard shows Pause All ON, Safety Lock ON | ☐ |
| 18 | Configure backup | `systemctl enable --now sellbird-backup.timer` | ☐ |
| 19 | Test backup/restore | `scripts/backup-db.sh` then `scripts/restore-db.sh` | ☐ |
| 20 | Run acceptance tests | `.venv/bin/pytest tests/test_phase_8_26_production_launch.py` | ☐ |

---

## 2. Deployment Commands (Reference)

```bash
# 1. Stop services (if upgrading)
systemctl stop sellbird-worker sellbird-api

# 2. Backup database
/opt/sellbird/scripts/backup-db.sh

# 3. Deploy new code
git pull
.venv/bin/pip install -r requirements.txt

# 4. Run migrations (automatic on startup)

# 5. Restart services
systemctl start sellbird-api sellbird-worker

# 6. Verify health
curl -f https://<server-domain>/healthz
```

---

## 3. Environment Configuration

### .env.example → .env

Copy `.env.example` to `.env` and fill in:

| Variable | Purpose | Required |
|---|---|---|
| `SMTP_HOST` | Outgoing mail server | Yes |
| `SMTP_PORT` | Outgoing mail port | Yes (465) |
| `SMTP_USERNAME` | SMTP authentication | Yes |
| `SMTP_PASSWORD` | SMTP authentication | Yes |
| `IMAP_HOST` | Incoming mail server | Yes |
| `IMAP_PORT` | Incoming mail port | Yes (993) |
| `IMAP_USERNAME` | IMAP authentication | Yes |
| `IMAP_PASSWORD` | IMAP authentication | Yes |
| `SELLBIRD_DATABASE_URL` | Database connection | Yes |
| `ANTHROPIC_API_KEY` | Claude API authentication | Yes (or use Claude CLI) |
| `TELEGRAM_BOT_TOKEN` | Telegram notifications | Yes |
| `TELEGRAM_CHAT_ID` | Telegram chat ID | Yes |

**Never commit `.env` to version control.** File mode should be `0600`.

### sellbird.yaml

| Setting | Value | Required |
|---|---|---|
| `brain.model_id` | `"sonnet"` | Yes |
| `brain.pricing_verified` | `true` | Yes |
| `channels.email.enabled` | `false` | Yes (until ready for live sends) |
| `channels.email.require_approval` | `true` | Yes |
| `channels.email.max_daily_sends` | `5` | Yes |

---

## 4. Service Management

### systemd Services

Install to `/etc/systemd/system/`:

| Service | File | Purpose |
|---|---|---|
| sellbird-api | `deploy/systemd/sellbird-daily.service` | Dashboard + API |
| sellbird-worker | `deploy/systemd/rflow-compose.service` | Background worker |
| sellbird-backup | `deploy/systemd/rflow-backup.service` | Daily backup |
| sellbird-backup.timer | `deploy/systemd/rflow-backup.timer` | Daily backup schedule |

```bash
# Install
sudo cp deploy/systemd/*.service /etc/systemd/system/
sudo cp deploy/systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sellbird-api sellbird-worker sellbird-backup.timer

# Check status
systemctl status sellbird-api sellbird-worker

# View logs
journalctl -u sellbird-api -f
journalctl -u sellbird-worker -f
```

### Docker Compose (Alternative)

```bash
docker compose -f docker-compose.production.yml up -d
docker compose -f docker-compose.production.yml logs -f
docker compose -f docker-compose.production.yml down
```

---

## 5. Health Checks

```bash
# Application health
curl -f https://<server-domain>/healthz

# Service status
systemctl status sellbird-api sellbird-worker

# Database integrity
sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA integrity_check;"
# Expected: ok

# Schema version
sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA user_version;"
# Expected: >= 37
```

---

## 6. Backup & Restore

### Create Backup

```bash
./scripts/backup-db.sh \
  /var/lib/sellbird/sellbird.db \
  /var/backups/sellbird/sellbird.backup.$(date +%Y%m%d%H%M%SZ).db
```

### Verify Backup

```bash
sqlite3 /var/backups/sellbird/sellbird.backup.*.db "PRAGMA integrity_check;"
# Expected: ok
```

### Restore Database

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

## 7. First Production Operating Mode

### Required Safety State

| Setting | Key | Value |
|---|---|---|
| Pause All | `operator_center.pause_all` | `"1"` |
| Safety Lock | `operator_center.safety_lock` | `"1"` |
| Auto-reply | `controls.auto_reply_enabled` | `false` |
| Cold Outreach | `initial_cold_outreach` | `""` |
| Reply Mode | `controls` | `manual_review` |
| Email Channel | `channels.email.enabled` | `false` |
| SMTP Sending | Pause All blocks all | Blocked |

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

### Transition to Live Sending

When the operator is explicitly ready:

1. Review all staged drafts in dashboard Outbox
2. Approve individual drafts via `POST /api/outbox/{id}/approve`
3. Set `channels.email.enabled: true` in `sellbird.yaml`
4. Restart API service: `systemctl restart sellbird-api`
5. Set Pause All: OFF via dashboard
6. Monitor first sends closely

---

## 8. Emergency Stop

**Pause All** — Blocks all outbound email sending immediately:

```bash
# Via dashboard: Settings → Operator Center → Pause All toggle
# Or via API: PATCH /api/settings/operator_center.pause_all with value "1"
```

**Safety Lock** — Absolute block:

```bash
# Via dashboard: Settings → Operator Center → Safety Lock toggle
```

---

## 9. Remaining Manual Operator Actions

| # | Action | Details |
|---|---|---|
| 1 | Provision Linux server | Ubuntu Server 26.04.1, 2 vCPU, 4GB RAM, 50GB SSD |
| 2 | Install OS updates | `apt update && apt upgrade` |
| 3 | Install Python 3.11+ | `apt install python3.11 python3.11-venv` |
| 4 | Create sellbird user | `useradd -r -m -s /bin/bash sellbird` |
| 5 | Clone repository | `git clone <repo> /opt/sellbird` |
| 6 | Install dependencies | `python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt` |
| 7 | Copy configuration | `cp .env.example .env && cp sellbird.yaml sellbird.yaml` |
| 8 | Configure secrets | Edit `.env` with SMTP/IMAP/Claude credentials |
| 9 | Configure sellbird.yaml | Verify `brain.model_id = "sonnet"`, `channels.email.enabled: false` |
| 10 | Set file permissions | `chmod 600 .env && chown -R sellbird:sellbird /opt/sellbird` |
| 11 | Install systemd services | Copy `deploy/systemd/*` to `/etc/systemd/system/` |
| 12 | Configure reverse proxy | Caddy with HTTPS |
| 13 | Start services | `systemctl enable --now sellbird-api sellbird-worker` |
| 14 | Verify health | `curl -f https://<domain>/healthz` |
| 15 | Verify safety state | Dashboard shows Pause All ON, Safety Lock ON |
| 16 | Configure backup | `systemctl enable --now sellbird-backup.timer` |
| 17 | Test backup/restore | `scripts/backup-db.sh` then `scripts/restore-db.sh` |
| 18 | Run acceptance tests | `.venv/bin/pytest tests/test_phase_8_26_production_launch.py` |

---
