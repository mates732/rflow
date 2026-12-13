# AI Orchestrator

**Module:** `rflow/ai_orchestrator.py`  
**Status:** Implemented  
**Feature:** Central AI orchestration layer wrapping the Brain

---

## Overview

The AI Orchestrator is a dedicated central orchestration layer for all AI
interactions in rFlow. It wraps the existing Brain (which communicates with
the Claude Code CLI) and adds task classification, model routing, cost
tracking, structured output validation, retry/timeout policies, safe failure
handling, and audit logging.

## Architecture

```
Existing Agent → Orchestrator → Model Router → Claude CLI → Output Validator → Existing Workflow
```

## Responsibilities

| # | Responsibility | Implementation |
|---|---------------|----------------|
| 1 | Central model routing | `select_model()` — always returns `sonnet` |
| 2 | Task classification | `classify_task()` — maps agent/task to TaskType |
| 3 | Model selection | `select_model()` — Sonnet for all tasks |
| 4 | Token and cost tracking | `check_budget()` — via CostControlManager |
| 5 | Structured output validation | `think_json()` — validates JSON response |
| 6 | Retry and timeout policies | `think()` / `think_json()` — exponential backoff |
| 7 | Safe failure handling | Returns `OrchestratorResult` with error on failure |
| 8 | Audit logging | `_call_history` — every call recorded |
| 9 | Model availability checks | `check_model_availability()` — checks Claude CLI |
| 10 | Budget enforcement | `check_budget()` — pre-call budget verification |

## Task Types

| Task Type | Description |
|-----------|-------------|
| `company_analysis` | Analyzing company research data |
| `sales_strategy` | Selecting sales scenario |
| `email_generation` | Writing outreach emails |
| `email_revision` | Revising email drafts |
| `reply_classification` | Classifying incoming replies |
| `reply_analysis` | Analyzing reply content |

## Model Policy

- **Primary model:** Claude Sonnet (`sonnet`)
- **No Opus fallback:** Opus is in `FORBIDDEN_MODELS`
- **No other models:** Only `sonnet` is used
- **Cheap models:** Only for explicitly configured low-complexity tasks (reply classification)
- **Claude Code CLI OAuth:** Uses existing `~/.claude/.credentials.json` — no `ANTHROPIC_API_KEY` required

## Safety Guarantees

The Orchestrator **never**:

1. Bypasses Quality Gate
2. Bypasses Anti-Template
3. Directly sends emails
4. Bypasses compliance checks
5. Overrides the Outreach Ledger
6. Resets prospect statuses to enable sending

These are enforced as methods that always return `True`:
- `never_bypass_quality_gate()`
- `never_bypass_anti_template()`
- `never_send_emails()`
- `never_bypass_compliance()`
- `never_override_outreach_ledger()`
- `never_reset_prospect_status()`

## Budget Enforcement

Before every call, the Orchestrator checks:
1. Model availability (Claude Code CLI authenticated)
2. Budget (via `CostControlManager.is_within_budget()`)
3. Estimated tokens (~150 tokens per 1000 chars of prompt)

If the budget is exhausted, the call is blocked and an error is returned.

## Retry Policy

- **Max retries:** 2 (3 total attempts)
- **Backoff:** Exponential (1s, 2s, 4s)
- **Timeout:** 300 seconds per call
- **Empty responses:** Treated as failures, retried
- **Invalid JSON:** Treated as failures for `think_json()`, retried

## Audit Logging

Every call is recorded in `_call_history` with:
- Task type, agent, prompt (truncated)
- Response (truncated), success/failure
- Error message, duration, estimated tokens
- Retry count, timestamp, model used

Stats available via `get_stats()`.

## Usage

```python
from rflow.ai_orchestrator import create_orchestrator

orchestrator = create_orchestrator(brain, state, config)

# Text call
result = await orchestrator.think(
    prompt="Analyze this company...",
    agent="analyst",
    task="company_analysis",
)

# JSON call (structured output)
result = await orchestrator.think_json(
    prompt="Return scenario selection as JSON...",
    agent="sales_strategy",
    task="select_scenario",
    task_type=TaskType.SALES_STRATEGY,
)

if result.success:
    data = result.structured  # Parsed JSON
else:
    # Handle error: result.error
    pass
```

## Integration with Existing Code

The Orchestrator is designed to be incrementally integrated:

1. **Brain remains unchanged** — Orchestrator wraps it
2. **Agents call Orchestrator instead of Brain directly** — gradual migration
3. **CostControlManager attached automatically** — if Brain has no budget manager
4. **No changes to Quality Gate, sender, or compliance** — Orchestrator respects all existing safeguards

## What the Orchestrator Does NOT Do

- Does NOT write emails (delegates to existing writer via Brain)
- Does NOT send emails (no SMTP/IMAP access)
- Does NOT bypass Quality Gate or Anti-Template
- Does NOT bypass compliance checks
- Does NOT override the Outreach Ledger
- Does NOT reset prospect statuses
- Does NOT use Opus or any model other than Sonnet
- Does NOT require `ANTHROPIC_API_KEY` (uses Claude Code OAuth)
