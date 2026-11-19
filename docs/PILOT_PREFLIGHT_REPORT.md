# R FLOW — PILOT PREFLIGHT REPORT

**Purpose:** Document the five outstanding conditions from the Final Pilot Readiness Audit, their implementation status, and how to verify each one.
**Companion:** `sellbird pilot preflight` CLI command checks all conditions automatically.

---

## CONDITIONS TABLE

The Final Pilot Readiness Audit identified five conditions that must be met before the first customer can be onboarded. This report documents each condition, its implementation, current state, and verification method.

| # | Condition | Implementation | Current State | Verify With | Operator Action? | Blocks Pilot? |
|---|-----------|---------------|---------------|-------------|------------------|---------------|
| 1 | Telegram production environment configuration | `sellbird/integrations/telegram.py` — `_credentials()` reads `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`; `require_telegram_config()` in `dashboard.py:158-160` | Not configured (env vars empty in `.env`) | `sellbird pilot preflight` → Telegram: bot configured | Yes — fill `.env` | Yes |
| 2 | Explicit AI budget activation | `sellbird/ai_cost_control.py` — `CostControlManager.activate_budget()` with `strict_cost_policy=True` | Not activated (budget not configured) | `sellbird pilot preflight` → Database: AI budget activated | Yes — run activation script | Yes (for AI replies) |
| 3 | Pause All must be OFF before processing | `sellbird/operator_center.py` — `set_global_pause()`; stored in `settings` table | Unknown (depends on existing DB state) | `sellbird pilot preflight` → Operator safety: Pause All state | Yes — turn OFF via dashboard | Yes (for sending) |
| 4 | Zoho SMTP/IMAP credentials in production env | `sellbird/config.py` — `EnvConfig` reads `SMTP_*` / `IMAP_*` from `.env` | Partially (hosts configured, passwords may be set) | `sellbird pilot preflight` → Environment: SMTP / IMAP configuration | Yes — verify passwords | Yes |
| 5 | Approved company knowledge exists | `sellbird/state.py` — `knowledge_entries` table with `approved=1 AND review_status='approved'` | Depends on existing DB state | `sellbird pilot preflight` → Database: approved knowledge | Yes — approve via dashboard | Yes (for AI replies) |

---

## PREFLIGHT COMMAND

### Usage

```bash
sellbird pilot preflight
```

### Output format

```
R FLOW — PILOT PREFLIGHT

Environment:
  PASS     — config file             sellbird.yaml loaded
  PASS     — SMTP configuration      smtppro.zoho.eu:465
  PASS     — IMAP configuration      imappro.zoho.eu:993
  PASS     — AI provider configured  claude (sonnet)

Database:
  PASS     — reachable               database connection OK
  PASS     — schema version          v33 (v33+ required for Telegram dedup)
  PASS     — required tables         12 tables present
  PASS     — workspace settings      settings table readable (Pause All: OFF)
  PASS     — AI budget activated     state=active
  PASS     — budget limits valid     daily=$10.0, monthly=$100.0
  PASS     — approved knowledge      12 approved entry(ies)

Email:
  PASS     — SMTP complete           all fields set
  PASS     — IMAP complete           all fields set
  PASS     — approval & fingerprint  outbox claim + content hash verified pre-send

AI:
  PASS     — provider & model        claude:sonnet (pricing verified: True)
  PASS     — cost control attached   2 pricing row(s); budget active
  PASS     — budget not exhausted    active
  PASS     — approved knowledge      12 approved entry(ies)

Telegram:
  PASS     — bot configured          token present, chat 5809819315
  WARNING  — allowlist               not restricted — any configured chat is allowed
  PASS     — notification service    NotificationService importable

Operator safety:
  PASS     — Pause All state         OFF — sending allowed
  PASS     — manual takeover         reply mode: manual_review
  PASS     — human approval required on

FINAL RESULT:
  READY WITH WARNINGS
```

### Result codes

| Code | Meaning | Action |
|------|---------|--------|
| PASS | Verified OK | None needed |
| WARNING | Needs attention, not blocking | Review before proceeding |
| BLOCKED | Prevents safe pilot activation | Must resolve before onboarding |
| UNKNOWN | Could not be verified | Investigate manually |

### Exit codes

| Exit code | Meaning |
|-----------|---------|
| 0 | All checks PASS (or no BLOCKED) |
| 1 | At least one BLOCKED check — NOT READY FOR PILOT |

---

## CONDITION 1: TELEGRAM PRODUCTION CONFIGURATION

### Implementation

- `sellbird/integrations/telegram.py:_credentials()` — reads `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` from environment
- Validates token format (`^\d+:[A-Za-z0-9_-]{20,}$`) and chat ID format (`^-?\d+$`)
- `sellbird/integrations/telegram.py:_parse_allowlist()` — optional `TELEGRAM_ALLOWED_CHAT_IDS` comma-separated list
- `sellbird/dashboard.py:158-160` — `require_telegram_config()` blocks dashboard startup in production without Telegram config
- `deploy/rflow/entrypoint.py:13` — `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are required production keys

### Current state

Not configured. The `.env` file has commented-out placeholder lines:

```ini
# TELEGRAM_BOT_TOKEN=
# TELEGRAM_CHAT_ID=
# TELEGRAM_ALLOWED_CHAT_IDS=
```

### Verification

```bash
sellbird pilot preflight
```

Check: `Telegram: bot configured` should be `PASS`.

### Operator action

Uncomment and fill in `.env`:

```ini
TELEGRAM_BOT_TOKEN=123456:ABCdefGHijklmnopqrst
TELEGRAM_CHAT_ID=-100123456
TELEGRAM_ALLOWED_CHAT_IDS=-100123456
```

### Blocks pilot?

**Yes.** Dashboard will not start in production mode without Telegram config.

---

## CONDITION 2: EXPLICIT AI BUDGET ACTIVATION

### Implementation

- `sellbird/ai_cost_control.py:CostControlManager` — fail-closed budget enforcement
- `activate_budget()` — transitions budget to `ACTIVE` state (requires `strict_cost_policy=True`)
- `get_activation_state()` — returns current budget state
- `get_budget_config()` — returns configured limits
- Paid AI calls are blocked until budget is explicitly activated

### Current state

Not activated. No pricing or budget rows exist in the database.

### Verification

```bash
sellbird pilot preflight
```

Check: `Database: AI budget activated` should be `PASS` with `state=active`.

### Operator action

Run activation script (example):

```python
from sellbird.state import StateManager
from sellbird.ai_cost_control import CostControlManager, BudgetConfig

state = StateManager()
await state.init_db()
cm = CostControlManager(state)
await cm.set_pricing("claude", "sonnet", 3.0, 15.0, 0.0, "USD", "operator setup")
await cm.set_budget_config(BudgetConfig(
    daily_budget_usd=10.0,
    monthly_budget_usd=100.0,
    max_cost_per_job_usd=1.0,
    max_output_tokens=4096,
    strict_cost_policy=True,
))
ok, reason = await cm.activate_budget()
print(ok, reason)  # must print: True None
```

### Blocks pilot?

**Yes** for AI-generated replies. Without an active budget, all Claude calls are fail-closed blocked and no AI responses are generated. Email sending still works without AI.

---

## CONDITION 3: PAUSE ALL OFF

### Implementation

- `sellbird/operator_center.py` — `set_global_pause(state, paused)` stores in `settings` table
- `automation_allowed(state, policy)` — checks Pause All before any sending
- `sellbird/agents/sender.py` — checks `automation_allowed()` before every outbound send
- Pause All state persists across restarts

### Current state

Unknown — depends on the existing database state. Check via preflight.

### Verification

```bash
sellbird pilot preflight
```

Check: `Operator safety: Pause All state` should be `PASS` with `OFF — sending allowed`.

### Operator action

Turn OFF via dashboard (Operator Center → Pause All toggle) or:

```python
from sellbird.state import StateManager
from sellbird.operator_center import set_global_pause

state = StateManager()
await state.init_db()
await set_global_pause(state, False)  # OFF = sending allowed
```

### Blocks pilot?

**Yes** for sending. With Pause All ON, no outbound emails are sent regardless of approval status.

---

## CONDITION 4: ZOHO SMTP/IMAP CREDENTIALS

### Implementation

- `sellbird/config.py:EnvConfig` — reads `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `IMAP_HOST`, `IMAP_PORT`, `IMAP_USERNAME`, `IMAP_PASSWORD` from `.env`
- `sellbird/integrations/smtp_mail.py` — SMTP sending via Zoho Europe (`smtppro.zoho.eu:465`)
- `sellbird/integrations/mail_provider.py` — IMAP sync via Zoho Europe (`imappro.zoho.eu:993`)

### Current state

Hosts are configured (`smtppro.zoho.eu:465`, `imappro.zoho.eu:993`). Passwords may be set in `.env` (not visible in this report).

### Verification

```bash
sellbird pilot preflight
```

Check: `Environment: SMTP configuration` and `IMAP configuration` should both be `PASS`.

### Operator action

Verify `.env` contains:
```ini
SMTP_HOST=smtppro.zoho.eu
SMTP_PORT=465
SMTP_USERNAME=matyas@recepce.tech
SMTP_PASSWORD=<set>
IMAP_HOST=imappro.zoho.eu
IMAP_PORT=993
IMAP_USERNAME=matyas@recepce.tech
IMAP_PASSWORD=<set>
```

### Blocks pilot?

**Yes.** No sending or receiving without mailbox credentials.

---

## CONDITION 5: APPROVED COMPANY KNOWLEDGE

### Implementation

- `sellbird/state.py` — `knowledge_entries` table with columns: `id`, `title`, `category`, `content`, `approved`, `review_status`, `verification_status`, etc.
- `sellbird/agents/handler.py` — `_generate_response()` calls `current_approved_knowledge()`; returns empty if no match (fail-closed, no hallucination)
- `sellbird/knowledge_ingest.py` — knowledge review and approval workflow

### Current state

Depends on existing database state. Check via preflight.

### Verification

```bash
sellbird pilot preflight
```

Check: `Database: approved knowledge` should be `PASS` with count > 0.

### Operator action

Via dashboard (Knowledge Review):
1. Add knowledge entries covering services, prices, policies
2. Approve each entry: `review_status = 'approved'`, `verification_status = 'operator_verified'`
3. Verify at least one approved entry exists

### Blocks pilot?

**Yes** for AI-generated replies. Without approved knowledge, AI responses fail closed (empty) and conversations are escalated to `needs_human`. Email sending still works without AI.

---

## PREFLIGHT TEST RESULTS

| Test | Result |
|------|--------|
| Preflight success (all configured) | PASS |
| Missing Telegram configuration | BLOCKED |
| Missing mailbox credentials | BLOCKED |
| Inactive AI budget | BLOCKED |
| Exhausted budget | BLOCKED |
| Pause All enabled | WARNING |
| Missing approved knowledge | BLOCKED |
| Database unreachable | BLOCKED |
| Secret redaction | PASS (no secrets in output) |
| No external side effects | PASS (read-only) |

Test count: **21 passed, 0 failed** (`tests/test_pilot_preflight.py`)

---

## IMPLEMENTATION SUMMARY

### Files created

| File | Purpose |
|------|---------|
| `sellbird/pilot.py` | Preflight check logic (all 20 checks across 6 categories) |
| `tests/test_pilot_preflight.py` | 21 tests covering all check categories |
| `docs/PILOT_PREFLIGHT_REPORT.md` | This document |

### Files modified

| File | Change |
|------|--------|
| `sellbird/cli.py` | Registered `sellbird pilot preflight` subcommand |
| `docs/FIRST_CUSTOMER_PILOT_CHECKLIST.md` | Added Phase 0 (preflight), referenced runbook |
| `docs/FIRST_CUSTOMER_ONBOARDING_RUNBOOK.md` | New — detailed onboarding steps |

### Design principles

- **Read-only:** Never mutates configuration or database
- **No secrets:** Never prints tokens, passwords, or API keys
- **No external side effects:** Never sends Telegram messages, emails, or AI calls
- **Best-effort:** Unverifiable checks report UNKNOWN rather than crashing
- **Fail-closed:** BLOCKED checks prevent pilot activation
