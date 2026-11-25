# R FLOW — Production Operations Runbook

**Date:** 2026-11-19
**Status:** DESIGNED

---

## OVERVIEW

Daily operational procedures for running R FLOW in production on Hetzner Cloud. Covers startup, shutdown, monitoring, emergency stops, and routine maintenance.

---

## DAILY OPERATIONS

### Morning check

```bash
# 1. Verify dashboard is healthy
curl -f https://<server-ip>/healthz

# 2. Check worker is running
docker ps | grep sellbird-worker

# 3. Review Telegram notifications for overnight activity
#    (check your Telegram chat for R FLOW alerts)

# 4. Review outbox for pending approvals
#    (via dashboard: Outbox → Pending Review)

# 5. Check AI budget status
#    (via dashboard: Settings → AI Budget)
```

### Evening check

```bash
# 1. Verify yesterday's emails were sent
#    (via dashboard: Outbox → Sent)

# 2. Check for any conversations needing human attention
#    (via dashboard: Conversations → Needs Human)

# 3. Verify backup ran successfully
#    (check restic snapshots or backup logs)
```

---

## SERVICE MANAGEMENT

### Start all services

```bash
cd /opt/rflow/app
docker-compose -f docker-compose.production.yml up -d
```

### Stop all services

```bash
cd /opt/rflow/app
docker-compose -f docker-compose.production.yml down
```

### Restart dashboard only

```bash
docker-compose -f docker-compose.production.yml restart sellbird-dashboard
```

### Restart worker only

```bash
docker-compose -f docker-compose.production.yml restart sellbird-worker
```

### View logs

```bash
# Dashboard logs
docker-compose -f docker-compose.production.yml logs -f sellbird-dashboard

# Worker logs
docker-compose -f docker-compose.production.yml logs -f sellbird-worker

# Caddy logs
docker-compose -f docker-compose.production.yml logs -f caddy
```

### Check container status

```bash
docker-compose -f docker-compose.production.yml ps
```

---

## EMERGENCY PROCEDURES

### 1. Suspected incorrect AI response

**Immediate action:**
1. Turn ON Pause All via dashboard (Settings → Operator Center → Pause All)
2. This blocks ALL outbound email sending immediately

**Follow-up:**
1. Review the conversation in dashboard
2. Correct the knowledge base entry if needed
3. Approve or reject the outbound item
4. Turn OFF Pause All when ready

### 2. Accidental duplicate email

**Immediate action:**
1. Cannot recall sent email
2. Add recipient to suppressions via dashboard
3. Send apology follow-up manually if appropriate

**Follow-up:**
1. Review why duplicate was sent (check outbox status)
2. Verify `claim_outbox_item` atomic check is working
3. Adjust send limits if needed

### 3. Customer data exposure

**Immediate action:**
1. Turn ON Pause All via dashboard
2. Review `audit_log` table for operator actions
3. Revoke any compromised credentials
4. Rotate SMTP/IMAP passwords if mailbox compromised

### 4. Compromised mailbox

**Immediate action:**
1. Turn ON Pause All via dashboard
2. Change SMTP/IMAP passwords via Zoho admin console
3. Revoke app passwords
4. Update `.env` / Docker secret with new credentials
5. Restart containers: `docker-compose restart`

### 5. Telegram bot compromise

**Immediate action:**
1. Revoke bot token via @BotFather in Telegram
2. Generate new bot token
3. Update `TELEGRAM_BOT_TOKEN` in Docker secret
4. Restart containers

### 6. AI budget exhaustion

**Immediate action:**
1. Budget auto-blocks (fail-closed) — no AI calls permitted
2. No operator action needed to stop

**Follow-up:**
1. Review usage in dashboard
2. Increase budget via `CostControlManager` if appropriate
3. Reactivate budget: `CostControlManager.activate_budget()`

### 7. Database outage

**Immediate action:**
1. Turn ON Pause All via dashboard
2. Check Docker volume health
3. Restore from backup if needed (see Backup and Recovery Runbook)

### 8. Application outage

**Immediate action:**
1. `docker-compose -f docker-compose.production.yml restart`
2. Verify health check: `curl -f https://<server-ip>/healthz`
3. Check logs: `docker-compose logs -f`

### Immediate stop (all situations)

**Turn ON Pause All via dashboard** — this blocks ALL outbound email sending instantly, regardless of approval status.

---

## MONITORING

### Health checks

| Endpoint | Method | Expected | Source |
|----------|--------|----------|--------|
| `https://<ip>/healthz` | GET | 200 OK | Caddy → dashboard |
| `docker ps` | CLI | Both containers running | Host |

### Logs to monitor

| Log | What to look for |
|-----|-----------------|
| `sellbird-dashboard` | Dashboard errors, auth failures |
| `sellbird-worker` | Heartbeat errors, IMAP failures, AI budget warnings |
| `caddy` | TLS errors, proxy failures |

### Telegram notifications

The worker sends Telegram notifications for:
- `needs_human` conversations (AI cannot answer)
- `outbox_pending` items awaiting approval
- `operational_failure` (IMAP sync fails, outbound fails)
- `system_status` changes (Pause All toggled)

---

## ROUTINE MAINTENANCE

### Weekly

- [ ] Verify backup ran successfully (check restic snapshots)
- [ ] Review AI budget usage vs limits
- [ ] Review conversation outcomes (accepted, objected, unsubscribed, escalated)
- [ ] Check Docker disk usage: `docker system df`
- [ ] Prune old Docker images: `docker image prune`

### Monthly

- [ ] Test backup restore (restore to temp, verify DB opens)
- [ ] Review Telegram allowlist (remove old chat IDs)
- [ ] Review suppressions list (add unwanted recipients)
- [ ] Update Docker image: `docker-compose pull && docker-compose up -d`
- [ ] Review audit log for unusual operator actions

### Quarterly

- [ ] Review sending limits (daily/hourly) based on actual volume
- [ ] Review knowledge base for outdated entries
- [ ] Rotate long-lived credentials if any
- [ ] Review Hetzner server resources (CPU, RAM, disk)

---

## CONFIGURATION CHANGES

### Changing SMTP/IMAP credentials

1. Update `/etc/rflow/secrets/sellbird.env`
2. Restart containers: `docker-compose -f docker-compose.production.yml restart`
3. Verify mailbox connection: `sellbird smtp test` (or dashboard test)

### Changing AI budget

1. Run Python script to update budget config
2. Run `CostControlManager.activate_budget()`
3. Verify via dashboard

### Toggling Pause All

1. Via dashboard: Settings → Operator Center → Pause All toggle
2. Takes effect immediately (checked every heartbeat cycle)

---

## FILES

| File | Purpose |
|------|---------|
| `docker-compose.production.yml` | Container definitions |
| `deploy/rflow/Caddyfile` | Caddy reverse proxy config |
| `deploy/rflow/entrypoint.py` | Secret loading + production validation |
| `deploy/systemd/rflow-compose.service` | systemd service for compose |
| `deploy/systemd/rflow-backup.service` | systemd service for backup |
| `deploy/systemd/rflow-backup.timer` | Daily backup timer |
| `docs/BACKUP_AND_RECOVERY_RUNBOOK.md` | Detailed backup procedures |

---

## PHASE 8.26 ADDENDUM — Production Launch for recepce.tech

### Single-Customer Operating Mode

The first production deployment is for recepce.tech (Matyáš Vojan) in
**shadow / manual-review mode**. The following safety state MUST be
maintained:

| Setting | Key | Value |
|---|---|---|
| Pause All | `operator_center.pause_all` | `"1"` |
| Safety Lock | `operator_center.safety_lock` | `"1"` |
| Auto-reply | `controls.auto_reply_enabled` | `false` |
| Cold Outreach | `initial_cold_outreach` | `""` |
| Email Channel | `channels.email.enabled` | `false` |

### Company Configuration

| Item | Value |
|---|---|
| Company ID | `recepce.tech` |
| Company Email | `matyas@recepce.tech` |
| Brain Provider | `claude` |
| Brain Model ID | `sonnet` |
| Daily AI Budget | `$10.00` |
| Per-Job AI Budget | `$1.00` |
| Monthly AI Budget | `$100.00` |

### Deployment Files

| File | Location | Purpose |
|---|---|---|
| Application | `/opt/sellbird/` | Installed application |
| Database | `/var/lib/sellbird/sellbird.db` | SQLite database |
| Config | `/opt/sellbird/sellbird.yaml` | Application configuration |
| Secrets | `/opt/sellbird/.env` | SMTP/IMAP/Claude credentials (mode 0600) |
| Backups | `/var/backups/sellbird/` | Daily database backups |
| Logs | `/var/log/sellbird/` | Application logs |

### First Launch Verification

After starting services:

```bash
# 1. Verify health
curl -f https://<server-domain>/healthz

# 2. Verify safety state
# Dashboard → Settings → Operator Center → Pause All: ON
# Dashboard → Settings → Operator Center → Safety Lock: ON

# 3. Verify outbox is empty (no unsent drafts)
# Dashboard → Outbox → Pending Review: 0 items

# 4. Run acceptance tests
.venv/bin/pytest tests/test_phase_8_26_production_launch.py

# 5. Run full regression
.venv/bin/pytest tests/ -m "not integration"
```

### Transition to Live Sending

When the operator is explicitly ready:

1. Review all staged drafts in dashboard Outbox → Pending Review
2. Approve individual drafts via `POST /api/outbox/{id}/approve`
3. Set `channels.email.enabled: true` in `sellbird.yaml`
4. Restart API service: `systemctl restart sellbird-api`
5. Set Pause All: OFF via dashboard
6. Monitor first sends closely
