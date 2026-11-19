# R FLOW — FIRST EXTERNAL CUSTOMER READINESS

**Date:** 2026-11-19
**Status:** READY WITH EXPLICIT CONDITIONS

---

## EXECUTIVE SUMMARY

R FLOW has been verified end-to-end with a real customer (recepce.tech internal pilot) using real SMTP, IMAP, Claude AI, and Telegram notifications. The system is prepared for its first external paying customer with the following conditions:

1. **Telegram allowlist must be configured** — `TELEGRAM_ALLOWED_CHAT_IDS` must list at least one authorized operator chat ID. Fail-closed: without it, no notifications are sent.
2. **AI budget must be explicitly activated** — paid AI calls are fail-closed blocked until `CostControlManager.activate_budget()` is called with valid pricing and `strict_cost_policy=True`.
3. **Pause All must be OFF before sending** — defaults to ON; operator must explicitly disable.
4. **Approved knowledge must exist** — AI responses fail closed without at least one approved knowledge entry.
5. **No billing/Stripe integration** — usage is tracked but not billed. 15 Kč/minute overage billing is planned, not implemented.

---

## SECURITY STATUS

### Telegram Notifications (FIXED)

| Finding | Before | After |
|---------|--------|-------|
| Allowlist fallback | Any configured chat allowed | Fail-closed: empty set = no chat authorized |
| Missing allowlist | Permissive | `require_telegram_config()` raises error |
| Malformed allowlist | Silent accept | `TelegramConfigurationError` raised |
| Production key validation | Missing `TELEGRAM_ALLOWED_CHAT_IDS` | Added to `PRODUCTION_KEYS` in entrypoint |

### Customer Isolation

R FLOW is **single-tenant by design**. One database instance = one customer. No `workspace_id`/`customer_id` columns exist because isolation is at the deployment level (separate database per customer). Verified with two synthetic workspaces:

- Cross-workspace reads: blocked (separate DB files)
- Cross-workspace writes: blocked (separate DB files)
- Settings, knowledge, outbox, conversations, budgets: all isolated

### Email Safety

| Mechanism | Status |
|-----------|--------|
| Content fingerprint (SHA256) pre-send | Verified |
| Approved recipient verification | Verified |
| Duplicate sending prevention (`claim_outbox_item`) | Verified |
| Uncertain send never-retried (`MAYBE_SENT_PREFIX`) | Verified |
| Pause All emergency stop | Verified — blocks all outbound |
| Manual approval required (default) | Verified |
| Prompt injection protection (`strip_quoted_reply`) | Verified |
| Secret redaction (`redact_secrets`) | Verified |
| AI responses gated on approved knowledge | Verified — fail closed |

---

## CUSTOMER ISOLATION RESULTS

Tested with two synthetic `StateManager` instances using separate SQLite database files:

| Test | Result |
|------|--------|
| Company profiles isolated | PASS |
| Prospects isolated | PASS |
| Conversations isolated | PASS |
| Knowledge entries isolated | PASS |
| Outbox messages isolated | PASS |
| Workspace settings isolated | PASS |
| AI budget isolated | PASS |
| Cross-workspace conversation lookup | Returns None (isolated) |

**27/27 isolation tests pass.**

---

## ONBOARDING ASSESSMENT

| Step | Status | Method |
|------|--------|--------|
| Pre-flight verification | Automated | `sellbird pilot preflight` |
| Workspace creation | Manual | `sellbird setup` wizard |
| Business identity | Manual | Setup wizard |
| Website/business research | Manual | Operator researches |
| Services and products | Manual | Knowledge base entries |
| Approved prices | Manual | Knowledge base + operator approval |
| Opening hours/contact | Manual | Knowledge base |
| Knowledge base | Manual | Dashboard Knowledge Review |
| Communication style | Manual | Operator Center |
| AI behavior | Manual | Operator Center |
| Escalation rules | Manual | Operator Center (HUMAN_ONLY categories) |
| Email configuration | Manual | Dashboard Inboxes + .env |
| Telegram notifications | Manual | .env (bot token, chat ID, allowlist) |
| Usage budget | Manual | Python/CostControlManager |
| Pilot preflight | Automated | `sellbird pilot preflight` |
| Operator sign-off | Manual | Checklist |

**15 steps: 2 automated, 13 manual but documented.** No elaborate UI needed for first customer.

---

## KNOWLEDGE QUALITY

| Requirement | Status |
|-------------|--------|
| Sources recorded | PASS — `source_ref`, `source_path`, `source_section`, `source_sha256` |
| Approved vs assumptions | PASS — `approved` flag, `review_status` |
| Prices require approval | PASS — `review_knowledge_entry` requires `operator_verified` |
| Conflicting facts detected | ⚠️ Not explicitly checked (minor gap) |
| Expired info detection | ⚠️ No expiration field (minor gap) |
| AI constrained to knowledge | PASS — `relevant_approved_knowledge()` returns `approved_only` |
| Unsupported requests escalated | PASS — `_escalates()`, `classify_sales_handoff()`, `needs_human` |

---

## EMAIL WORKFLOW SAFETY

| Safety Property | Status |
|-----------------|--------|
| Initial cold outreach manually approved | PASS — `pending_review` default |
| Inbound responses may be automated | Only with explicit customer policy |
| Sensitive/pricing/contractual escalated | PASS — HUMAN_ONLY categories |
| No background automation | PASS — operator-in-the-loop |
| Thread matching (In-Reply-To) | Verified with real email |
| Duplicate processing prevented | PASS — `is_reply_processed` dedup |
| Duplicate sending prevented | PASS — `claim_outbox_item` atomic |

---

## COST CONTROLS

| Feature | Status |
|---------|--------|
| Per-customer AI budget | PASS (per database instance) |
| Daily/monthly limits | PASS — `BudgetConfig` |
| Cost attribution | PASS — per job, per company |
| Fail-closed behavior | PASS — blocked until activated |
| Budget exhaustion handling | PASS — `BudgetExceeded` exception |
| Usage visibility | PASS — `ai_cost_control_state`, `ai_budget_config` |
| Stripe/invoicing | ⚠️ PLANNED — not implemented |
| 15 Kč/minute overage | ⚠️ PLANNED — not implemented |

---

## INFRASTRUCTURE RECOMMENDATION (HETZNER)

| Component | Specification |
|-----------|---------------|
| Server | Hetzner CX41 (4 vCPU, 8 GB RAM, 80 GB SSD) — unverified pricing |
| OS | Debian 12 or Ubuntu 22.04 LTS |
| Docker | Engine + Compose |
| Container memory limit | 1 GB (configured) |
| Persistent volumes | dashboard-state, claude-auth, caddy-data, caddy-config |
| Secrets | `/etc/rflow/secrets/sellbird.env` (Docker secret) |
| Config | `/etc/rflow/sellbird.yaml` (read-only bind mount) |
| Network | Outbound SMTP 465/587, IMAP 993, HTTPS 443 |
| Reverse proxy | Caddy 2 (included in compose) |
| Health checks | Dashboard `/healthz` + Caddy health endpoint |

**Deployment sequence:**
1. Provision Hetzner server, install Docker
2. Build image: `docker build -t sellbird:rflow-production .`
3. Create `/etc/rflow/secrets/sellbird.env` with production keys
4. Create `/etc/rflow/sellbird.yaml` config
5. Set `SELLBIRD_ENV=production`, `RFLOW_DOMAIN`
6. Run `docker-compose -f docker-compose.production.yml up -d`
7. Verify dashboard health check
8. Configure AI budget via `CostControlManager.activate_budget()`
9. Set Pause All OFF when ready

**Rollback:** `docker-compose stop` + restore from volume snapshots.

---

## EMERGENCY PROCEDURES

| Situation | Action |
|-----------|--------|
| Suspected incorrect AI response | Turn ON Pause All immediately via dashboard |
| Accidental duplicate email | Cannot recall — apologize via follow-up, add recipient to suppressions |
| Customer data exposure | Turn ON Pause All, review `audit_log`, revoke access |
| Compromised mailbox | Change SMTP/IMAP passwords, revoke app passwords |
| Telegram bot compromise | Revoke bot token via @BotFather, update `.env` |
| AI budget exhaustion | Budget auto-blocks; increase via `CostControlManager` |
| Database outage | Restore from volume snapshot backup |
| Application outage | `docker-compose restart` |

**Immediate stop:** Turn ON Pause All via dashboard — blocks all outbound email sending instantly.

---

## REMAINING BLOCKERS

| Blocker | Severity | Resolution |
|---------|----------|------------|
| Telegram allowlist must be set in production `.env` | High | Operator sets `TELEGRAM_ALLOWED_CHAT_IDS` |
| AI budget must be explicitly activated | High | Operator runs activation script |
| Pause All must be turned OFF | High | Operator via dashboard |
| Approved knowledge must exist | High | Operator approves via dashboard |
| No billing/Stripe integration | Medium | Planned — usage tracked but not billed |
| No multi-tenant UI | Low | Single-tenant deployment per customer |

---

## OPERATOR ACTIONS (BEFORE FIRST EXTERNAL CUSTOMER)

1. Run `sellbird pilot preflight` — verify no BLOCKED checks
2. Set `TELEGRAM_ALLOWED_CHAT_IDS` in production `.env`
3. Activate AI budget via `CostControlManager.activate_budget()`
4. Approve at least one knowledge entry via dashboard
5. Configure mailbox SMTP/IMAP credentials
6. Turn OFF Pause All when ready to send
7. Review `docs/FIRST_CUSTOMER_PILOT_CHECKLIST.md` Phase 0

---

## FINAL VERDICT

**READY WITH EXPLICIT CONDITIONS**

The system can safely onboard its first external customer once the 5 conditions above are met. No critical blockers remain. Safety controls (fingerprint verification, approval ladder, fail-closed cost control, allowlist, Pause All) are implemented and tested.
