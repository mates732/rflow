# R FLOW — FIRST CUSTOMER ONBOARDING RUNBOOK

**Purpose:** Step-by-step guide for onboarding the first real paying customer.
**Audience:** Operator (performs all actions below).
**Prerequisite:** `docs/FIRST_CUSTOMER_PILOT_CHECKLIST.md` Phase 0 (preflight) complete.
**Status:** READY — no code changes needed; all components implemented.

---

## ROLES

| Role | Who | What they do |
|------|-----|--------------|
| Developer | You (once) | Installs/deploys R FLOW, verifies preflight |
| Operator | Customer's staff | Runs dashboard, approves emails, manages Pause All |
| Customer | The paying customer | Provides business identity, knowledge, email access |

---

## ONBOARDING STEPS

### Step 1: Pre-flight verification (Developer)

Run before any customer-specific configuration:

```bash
sellbird pilot preflight
```

All checks must be PASS or acceptable WARNING. No BLOCKED checks allowed.

**Developer action only.** Customer provides no input.

---

### Step 2: Workspace creation (Operator)

Run the interactive setup wizard:

```bash
sellbird setup
```

The wizard walks through:

1. **Workspace folder** — where `.env`, `sellbird.yaml`, `sellbird.local.yaml` live
2. **Business identity** — company name, description, contact, postal address
3. **AI provider** — Claude (default) or Codex
4. **Email identity** — SMTP/IMAP credentials for the customer's mailbox

**Operator action.** Customer provides: company name, contact info, email credentials.

> Never commit `.env`. Store it securely (e.g., 1Password, encrypted file).

---

### Step 3: Configure AI budget (Operator)

Paid AI calls are **fail-closed blocked** until a budget is explicitly configured and activated.

```python
from sellbird.state import StateManager
from sellbird.ai_cost_control import CostControlManager, BudgetConfig

state = StateManager()
await state.init_db()
cm = CostControlManager(state)

# 1. Set pricing for the configured model (e.g., Claude sonnet)
await cm.set_pricing("claude", "sonnet",
    input_per_1m_usd=3.0, output_per_1m_usd=15.0, currency="USD")

# 2. Set budget limits
await cm.set_budget_config(BudgetConfig(
    daily_budget_usd=10.0,
    monthly_budget_usd=100.0,
    max_cost_per_job_usd=1.0,
    max_output_tokens=4096,
    strict_cost_policy=True,
))

# 3. Activate — must return (True, None)
ok, reason = await cm.activate_budget()
assert ok, reason
```

**Operator action.** Developer can assist with the Python snippet.

> Without activation, all Claude calls return empty and no AI responses are generated.

---

### Step 4: Configure company knowledge (Operator)

AI responses are gated on approved knowledge. Without it, AI responses fail closed.

**Via dashboard (Knowledge Review):**

1. Add knowledge entries: services, prices, policies, FAQs
2. Review each entry: set `review_status = 'approved'`, `verification_status = 'operator_verified'`
3. Verify at least one approved entry exists before enabling AI replies

**Knowledge categories to cover:**

| Category | Example content |
|----------|----------------|
| Services | Virtual assistant setup, email outreach, campaign management |
| Prices | Monthly retainer, per-campaign fees, setup costs |
| Policies | Cancellation, refunds, data retention, SLA |
| FAQs | How onboarding works, expected response times |

**Operator action.** Customer provides: service descriptions, prices, policies.

---

### Step 5: Configure automation & safety (Operator)

**Via dashboard (Operator Center / Automations):**

| Setting | Recommended for first customer |
|---------|-------------------------------|
| Reply mode | `manual_review` (every AI draft needs approval) |
| `inbox_sync_enabled` | TRUE (receive and process replies) |
| `auto_reply_enabled` | FALSE (no autonomous sending) |
| `approval_categories` | Include all HUMAN_ONLY categories |
| Pause All | ON initially; turn OFF only when ready to send |

**Sending limits (conservative for pilot):**

| Setting | Value |
|---------|-------|
| `max_daily_sends` | 10–20 |
| `max_hourly_sends` | 3–5 |
| `min_send_interval_minutes` | 15 |

**Operator action.** Developer can assist.

---

### Step 6: Connect mailbox (Operator)

**Via dashboard (Inboxes):**

1. Add mailbox: SMTP host/port, IMAP host/port, credentials
2. Verify connection: dashboard tests SMTP and IMAP
3. Set as default sending/receiving inbox

**Operator action.** Customer provides: SMTP/IMAP credentials.

> Verify SPF/DKIM/DMARC are configured for the sending domain before sending.

---

### Step 7: Pre-flight re-check (Developer)

After all configuration, run preflight again:

```bash
sellbird pilot preflight
```

All checks PASS or acceptable WARNING. No BLOCKED checks.

**Developer action only.**

---

### Step 8: Pilot activation (Operator)

When ready to send the first real email:

1. Turn OFF Pause All via dashboard
2. Add first prospect/campaign
3. Stage outbox item → review → approve → send
4. Monitor for replies via IMAP sync (dashboard auto-syncs on cycle)
5. Handle replies: approve AI responses or write manually

**Operator action.**

---

## KNOWLEDGE APPROVAL PROCEDURE

Every knowledge entry must go through review before AI can use it:

1. **Draft** — entry created with `review_status = 'pending'`
2. **Review** — operator reads the entry, verifies accuracy
3. **Approve** — set `review_status = 'approved'`, `verification_status = 'operator_verified'`
4. **AI can use** — only approved entries are matched when generating responses

**Rule:** If no approved knowledge matches a customer's question, the AI response fails closed (empty). The conversation is escalated to `needs_human` for operator handling.

---

## ESCALATION CONDITIONS

The following always require human intervention (never auto-replied):

- Legal, contractual, or pricing questions outside approved knowledge
- Complaints or sensitive situations
- Contradictory or insufficient information
- AI confidence below threshold (intent = `escalate` or `unknown`)
- Customer requests discount, refund, or contract changes

These are handled by the `HUMAN_ONLY` approval categories and `needs_human` status.

---

## ROLLBACK & EMERGENCY STOP

| Situation | Action |
|-----------|--------|
| Unwanted emails going out | Turn ON Pause All immediately via dashboard |
| AI budget exhausted | Budget auto-blocks; increase via `CostControlManager` |
| Wrong email sent | Cannot recall — apologize via follow-up, add to suppressions |
| Telegram compromised | Revoke bot token via @BotFather, update `.env` |
| Mailbox compromised | Change SMTP/IMAP passwords, revoke app passwords |
| Data issue | Review `audit_log` table for operator actions |

---

## CUSTOMER-PROVIDED INFORMATION (collected during onboarding)

| Item | Source | Used for |
|------|--------|----------|
| Company name | Customer | Business identity, email signature |
| Contact person + email | Customer | Operator communications |
| SMTP credentials | Customer | Outbound email |
| IMAP credentials | Customer | Inbound email sync |
| Service descriptions | Customer | Knowledge base, AI responses |
| Prices | Customer | Knowledge base, AI responses |
| Policies (cancellation, refund) | Customer | Knowledge base, AI responses |
| Budget limits (daily/monthly USD) | Customer + operator | AI cost control |
| Telegram chat ID | Operator | Notifications |

---

## EXPLICIT APPROVALS REQUIRED

| Approval | Who | When |
|----------|-----|------|
| Preflight result acceptable | Developer | Before onboarding |
| AI budget activation | Operator | Before AI replies |
| Pause All turned OFF | Operator | Before first send |
| Each outbound email | Operator | Before sending (manual_review mode) |
| Each knowledge entry approved | Operator | Before AI can use it |
