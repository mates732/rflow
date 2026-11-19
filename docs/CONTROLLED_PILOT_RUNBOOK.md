# R FLOW — Controlled Pilot Runbook

## Prerequisites (Operator Must Complete Before Starting)

### 1. Authorize SMTP/IMAP Mailbox Connection
- Provide mailbox credentials (Gmail Workspace, Microsoft 365, or SMTP/IMAP details)
- Configure `channels.email.provider` in `sellbird.yaml` (e.g., `gmail`, `smtp`, `m365`)
- If Gmail: run `sellbird gmail auth` for one-time OAuth login
- If SMTP: configure `smtp_host`, `smtp_port`, `smtp_username`, `smtp_password` in `.env`
- If M365: configure `m365_client_id`, `m365_client_secret` in `.env`
- **Verify**: `.venv/bin/ruff check --select BLE001,F821 .` passes

### 2. Authorize Telegram Bot Connection
- Create Telegram bot via `@BotFather` ( `/newbot` )
- Obtain bot token
- Authorize the bot chat ID (add bot to a test chat, send `/start`)
- Configure `telegram.bot.token` in `sellbird.yaml` or `.env`
- Set `telegram.chat.id` for test notifications
- **Verify**: Test notification sends without errors; no real messages sent to external recipients

### 3. Configure Production DNS and TLS
- Ensure domain DNS A/AAAA records point to Hetzner (or deployment) server IP
- Obtain TLS certificates (Let's Encrypt recommended, or provide self-signed)
- Configure Caddyfile with proper domain and TLS settings
- **Verify**: `caddy validate` passes; `curl https://your-domain.com/healthz` returns 200

### 4. Provision Hetzner (or Equivalent) Server
- Order small server (CX/SX series, ~$6-12/month)
- Install latest Ubuntu or Debian
- Install Docker and Docker Compose
- Clone the sellbird repository to `/app/sellbird`
- Set up `.env` with appropriate values (no real secrets yet)
- **Verify**: `docker compose --env-file /dev/null -f docker-compose.production.yml config --quiet` validates

### 5. Environment Configuration
- **`.env` file**: Set required environment variables (see `.env.example` for reference)
  - Do NOT add real API keys or secrets for production providers yet
  - Set `RFLOW_ENV=production`
  - Configure `ALLOWED_HOSTS` including your domain
- **`sellbird.yaml`**: Configure product knowledge, signals, ICP (ideal customer profile)
- **`sellbird.local.yaml`**: Override any production-specific settings (this file wins over sellbird.yaml)
- **Run**: `source .venv/bin/activate && sellbird setup` to validate configuration

### 6. Database Activation
- Ensure `data/sellbird.db` exists with valid schema (user_version=27 from prior runs)
- If fresh start: `.venv/bin/python -m sellbird.train https://your-website.com` to train product knowledge
- Verify PostgreSQL connection string (if using PostgreSQL): test with disposable cluster
- **Verify**: `.venv/bin/python -m pytest -q tests/test_postgres_integration.py` (with `RUN_ISOLATED_POSTGRES=1`)

### 7. Initial Health Checks
- Start the application: `source .venv/bin/activate && sellbird run`
- Wait for dashboard at `http://127.0.0.1:5555/#token=...` (link printed by command)
- Visit the dashboard URL and verify it loads
- Check `/healthz` endpoint returns HTTP 200
- Verify dashboard shows "Ready" status
- Check that Pause All can be activated via dashboard or API
- **Verify**: All integrations (SMTP, IMAP, Telegram) show configured but not yet active

### 8. Test Company and Test Email
- Create a test company via dashboard or API
- Create a test contact under that company
- Generate a test personalized email sequence
- Verify the email appears in Outbox with "pending_review" status
- **Manually approve** the first cold outreach email via dashboard Outbox
- **Send**: Approve and send the test email through mock SMTP
- **Verify**: Email is sent (or held if deliverability issues); reply detection works through mock IMAP
- **Verify**: Conversation is created and thread resolution works

### 9. Manual Approval Workflow
- Ensure `channels.email.require_approval` is `true` (default, recommended for pilot)
- All outgoing emails wait in Outbox for approval before sending
- Review each email in dashboard Outbox tab before approving
- **Never approve** an email that references facts not verified on the prospect's site
- **Reject** any email that contains incorrect or misleading claims
- **Emergency stop**: Use `sellbird sending pause` to halt all outbound immediately

### 10. Controlled Activation
- Start with `sellbird run` (heartbeat loop)
- First cycle: discover companies (with `--estimate` flag first to check projected spend)
- Second cycle: research companies, generate emails
- Third cycle: emails appear in Outbox; manually approve first batch
- **Monitor**: Dashboard Usage tab for Claude quota usage; Dashboard Outbox for pending sends
- **Stop condition**: Use `sellbird sending pause|resume` to kill/resume all outbound
- **Rollback**: If anything unexpected occurs, use `sellbird sending pause` and investigate

### 11. Monitoring During Pilot
- **Dashboard Today tab**: Anything waiting on a decision (signals, companies, contacts, campaigns)
- **Dashboard Usage tab**: Claude quota gauge (max 80% of daily subscription quota)
- **Dashboard Outbox tab**: Queued emails awaiting approval
- **Dashboard Signals tab**: Confirmed signal cohort and match counts
- **Alert**: If bounce rate exceeds threshold, system trips global kill switch automatically
- **Alert**: If daily send limit exceeded, system pauses sends until next cycle

### 12. Emergency Stop and Rollback
- **Immediate stop**: `sellbird sending pause` — halts all automated outbound instantly
- **Conversation-level pause**: Per-company or per-contact pause via dashboard or API
- **Manual takeover**: Overrides autonomous replies; operator handles all further communication
- **Rollback**: If pilot needs to be stopped completely:
  1. `sellbird sending pause`
  2. Review outbox and cancel any pending sends
  3. Check database for partial/duplicate records
  4. Use `sellbird export` to deliver prospect list if needed
  5. Document what happened in the pilot log

### 13. Pilot Success Criteria
- [ ] At least 1 test company created and configured
- [ ] At least 1 test contact under that company
- [ ] At least 1 cold email generated and approved in Outbox
- [ ] Email send (or hold) completes without error
- [ ] Reply detection works (at least mock reply classified correctly)
- [ ] Conversation thread created and resolvable
- [ ] Global Pause All can stop all outbound
- [ ] Manual takeover prevents autonomous replies
- [ ] No real emails sent to unintended recipients
- [ ] No secrets exposed in log output
- [ ] Claude quota usage within expected bounds (max_daily_claude_percent limit)

### 14. Pilot Completion
- **Success**: All above criteria met; continue to iterative improvement
- **Partial**: Some criteria met; address gaps before expanding
- **Failure**: Any critical safety failure (secrets exposed, unintended sends, etc.)
  - `sellbird sending pause` immediately
  - Document the issue
  - Review and fix before re-attempting

---

## Post-Pilot

### If Pilot Succeeds
1. Expand to more companies and contacts
2. Consider enabling `channels.email.require_approval: false` (autopilot) with caution
3. Add more signal confirmations for better prospect targeting
4. Run full test suite to verify no regressions
5. Plan production deployment (separate from pilot)

### If Pilot Needs Improvement
1. Review failed emails and fix personalization logic
2. Adjust ICP configuration in `sellbird.yaml`
3. Confirm more signals for better cohort targeting
4. Fix any Ruff findings that affect behavior
5. Re-run pilot with adjustments

---

## Important Safety Rules (During Pilot)

- **Never send real emails** to unintended recipients until operator explicitly approves
- **Pause All** must always be respectable (tested in step 10)
- **Manual takeover** must prevent autonomous replies (tested in step 10)
- **Logs must not reveal** passwords, API keys, tokens, or private email content
- **Claude quota** must not exceed `max_daily_claude_percent` (default: 80%)
- **Daily send limit** must not be exceeded (default: 50 sends per day)
- **No paid API calls** during pilot unless operator explicitly authorizes
- **No production DNS/TLS** changes until explicitly authorized

---

## Test Commands (Run After Each Session)

```bash
# Verify Ruff BLE001 (0 findings)
.venv/bin/ruff check --select BLE001 .

# Verify Ruff F821 (0 findings)
.venv/bin/ruff check --select F821 .

# Run focused test suite (may take ~45 minutes)
.venv/bin/python -m pytest -q

# Docker validation
docker build --tag sellbird:rflow-preflight .
docker compose --env-file /dev/null -f docker-compose.production.yml config --quiet

# Health check
curl http://127.0.0.1:5555/healthz

# Check pause status
.venv/bin/python -c "
from sellbird.operator_center import scope_pause_status
import asyncio
async def check():
    state = ...  # get state
    print(await scope_pause_status(state, 'global', ''))
asyncio.run(check())
"
```