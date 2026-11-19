# R FLOW — FIRST CUSTOMER PILOT CHECKLIST

**Purpose:** Exact steps an operator must perform before enabling the first real customer.
**Verdict:** READY WITH EXPLICIT CONDITIONS — do not enable sending until every box is checked.
**Companion docs:** `docs/FIRST_CUSTOMER_ONBOARDING_RUNBOOK.md` (detailed onboarding), `docs/PILOT_PREFLIGHT_REPORT.md` (preflight conditions & results), `docs/FINAL_PILOT_READINESS_AUDIT.md` (full audit).

---

## PHASE 0: PREFLIGHT CHECK (REQUIRED BEFORE ALL OTHER PHASES)

Run `sellbird pilot preflight` and verify the result. All checks must be PASS or acceptable WARNING before proceeding.

```
sellbird pilot preflight
```

- [ ] Preflight result is `READY FOR PILOT` or `READY WITH WARNINGS` (no BLOCKED checks)
- [ ] No BLOCKED checks in any category
- [ ] Telegram allowlist WARNING is acceptable only if operator accepts unrestricted chat access

> The preflight is read-only: it never prints secrets, never mutates configuration, never sends messages.

---

## PHASE 1: INFRASTRUCTURE & CREDENTIALS

### 1.1 Telegram Bot Credentials (REQUIRED — dashboard won't start without these)

- [ ] Edit `.env` and uncomment/fill:
  - `TELEGRAM_BOT_TOKEN` — bot token from @BotFather
  - `TELEGRAM_CHAT_ID` — numeric chat ID of the operator
  - `TELEGRAM_ALLOWED_CHAT_IDS` — comma-separated list of authorized chat IDs (optional; if omitted, any configured chat is allowed)
- [ ] Verify bot can receive messages: send `/start` to your bot in Telegram
- [ ] Verify delivery: run a test notification and confirm receipt on your phone

> **Security:** Never commit `.env` to version control. Never print token or chat ID in logs.

### 1.2 Email Mailbox Credentials (REQUIRED — no sending/receiving without these)

- [ ] Edit `.env`:
  - `SMTP_PASSWORD` — SMTP account password
  - `IMAP_PASSWORD` — IMAP account password
- [ ] Verify SMTP connectivity: `sellbird smtp test` (or equivalent)
- [ ] Verify IMAP connectivity: connect to `imappro.zoho.eu:993`
- [ ] Connect mailbox via dashboard (Inboxes page)

### 1.3 Domain Authentication

- [ ] Confirm SPF, DKIM, DMARC are configured for the sending domain
- [ ] Send a test email to yourself and verify it lands in Inbox (not Spam)

---

## PHASE 2: AI BUDGET (REQUIRED for AI-generated replies)

Paid AI calls are **fail-closed blocked** until a budget is explicitly configured and activated.

### 2.1 Configure Pricing

- [ ] Set pricing for the AI model (e.g., Claude sonnet) via `CostControlManager.set_pricing()`
- [ ] Verify pricing row exists in `ai_model_pricing` table

### 2.2 Configure Budget

- [ ] Set daily budget (USD)
- [ ] Set monthly budget (USD)
- [ ] Set max cost per job (USD)
- [ ] Set max output tokens
- [ ] Enable `strict_cost_policy = true`

### 2.3 Activate Budget

- [ ] Call `CostControlManager.activate_budget()` — must return `(True, None)`
- [ ] Verify activation state is `ACTIVE` (not `DISABLED`, `AWAITING`, `EXHAUSTED`, or `BLOCKED`)

> **Without this, all Claude calls will be blocked and no AI responses will be generated.**

---

## PHASE 3: COMPANY & KNOWLEDGE SETUP

### 3.1 Create Workspace

- [ ] Run `sellbird setup` interactive wizard
- [ ] Verify `.env`, `sellbird.yaml`, `sellbird.local.yaml` are created

### 3.2 Business Identity

- [ ] Company name, description, contact info configured
- [ ] Email signature/logo configured (`signature_problem()` must return None)

### 3.3 Approved Company Knowledge (REQUIRED for AI responses)

- [ ] Add at least one approved knowledge entry via dashboard Knowledge Review
- [ ] Entry must be `approved=1`, `review_status='approved'`, `verification_status='operator_verified'`
- [ ] Knowledge must be relevant to expected customer inquiries

> **Without approved knowledge, AI response generation returns empty (no hallucinated replies).**

---

## PHASE 4: AUTOMATION & SAFETY CONTROLS

### 4.1 Reply Mode

- [ ] Default: `manual_review` (safest for first customer)
- [ ] Optional: `first_five` (5-message pilot with explicit approval after)
- [ ] Optional: `guarded_automation` (requires typing `GUARDED AUTOMATION` to confirm)

### 4.2 Automation Flags

- [ ] `inbox_sync_enabled` — TRUE (to receive replies)
- [ ] `auto_processing_enabled` — as desired
- [ ] `auto_reply_enabled` — FALSE for first customer (manual review only)
- [ ] `approval_categories` — must include all `HUMAN_ONLY` categories (sensitive topics always require human)

### 4.3 Pause All

- [ ] Initially ON (paused) — no sending until explicitly enabled
- [ ] Turn OFF only when ready to send first real email

### 4.4 Sending Limits

- [ ] `max_daily_sends` — set conservative limit for pilot
- [ ] `max_hourly_sends` — set conservative limit
- [ ] `min_send_interval_minutes` — set to avoid burst sending

---

## PHASE 5: VERIFICATION BEFORE FIRST SEND

### 5.1 Test the Full Flow (with your own email address)

- [ ] Create a test campaign/prospect with YOUR email address
- [ ] Stage outbox item → approve → send via SMTP
- [ ] Verify email arrives in your inbox
- [ ] Reply to the email from your mailbox
- [ ] Run IMAP sync → verify reply is thread-matched
- [ ] Verify AI classification runs (if budget active)
- [ ] Verify AI response is staged for approval (if knowledge matches)
- [ ] Approve and send AI response

### 5.2 Verify Safety Controls

- [ ] Pause All blocks all outbound sending
- [ ] Telegram notification fires for `needs_human` conversations
- [ ] Telegram notification fires for `outbox_pending` items
- [ ] Unauthorized chat ID is blocked (if allowlist configured)
- [ ] Content fingerprint prevents tampering after approval

### 5.3 Verify No Regressions

- [ ] Run `pytest tests/test_telegram.py tests/test_notifications.py tests/test_state.py` — all pass
- [ ] Run `pytest tests/test_operator_center.py` — only pre-existing failures (3 known)
- [ ] Verify dashboard starts successfully in production mode

---

## PHASE 6: GO LIVE

### 6.1 Final Checks

- [ ] Dashboard is running and accessible
- [ ] Telegram notifications are being delivered
- [ ] AI budget is ACTIVE (if using AI responses)
- [ ] Pause All is OFF
- [ ] Reply mode is set appropriately
- [ ] Mailbox is connected and syncing

### 6.2 First Customer Send

- [ ] Add first real prospect
- [ ] Create campaign with personalized email
- [ ] Stage → review → approve → send
- [ ] Monitor for replies via IMAP sync
- [ ] Handle replies via dashboard (approve AI responses or write manually)

---

## PHASE 7: ONGOING OPERATIONS

### 7.1 Daily

- [ ] Check dashboard for pending outbox items
- [ ] Check Telegram notifications for conversations needing attention
- [ ] Review AI cost usage vs budget
- [ ] Check audit log for operator actions

### 7.2 Weekly

- [ ] Review cost control reservations vs actual usage
- [ ] Review conversation outcomes (accepted, objected, unsubscribed, escalated)
- [ ] Adjust sending limits based on deliverability
- [ ] Add new approved knowledge as needed

### 7.3 Incident Response

- [ ] If Telegram stops delivering: check bot token, chat ID, network
- [ ] If AI calls are blocked: check budget state (EXHAUSTED/BLOCKED)
- [ ] If sending fails: check SMTP credentials, mailbox connection, Pause All state
- [ ] If dashboard won't start: verify Telegram config in production mode

---

## EMERGENCY STOPS

| Situation | Action |
|-----------|--------|
| Unwanted emails going out | Turn ON Pause All immediately via dashboard |
| AI budget exhausted | Budget auto-blocks; deactivate or increase via `CostControlManager` |
| Telegram compromised | Revoke bot token via @BotFather, generate new one, update `.env` |
| Mailbox compromised | Change SMTP/IMAP passwords, revoke app passwords |
| Data issue | Review `audit_log` table for operator actions |

---

## PHASE 7: FIRST EXTERNAL CUSTOMER (AFTER INTERNAL PILOT COMPLETE)

Before onboarding a real external customer, complete all items in Phases 0–6 plus:

- [ ] `sellbird pilot preflight` — no BLOCKED checks
- [ ] `TELEGRAM_ALLOWED_CHAT_IDS` set in production `.env` (fail-closed)
- [ ] AI budget activated via `CostControlManager.activate_budget()`
- [ ] At least one approved knowledge entry for the external customer
- [ ] External customer's SMTP/IMAP credentials configured
- [ ] Pause All turned OFF only when ready to send first email
- [ ] First outbound email manually approved (operator confirmation)
- [ ] No external emails sent until all above verified

> The internal recepce.tech pilot is recorded separately in `docs/RECEPCE_TECH_INTERNAL_PILOT_REPORT.md`.

---

## SIGN-OFF

Operator name: ____________________  Date: ___________

All items above checked: [ ] Yes  
First customer pilot authorized: [ ] Yes
