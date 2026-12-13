# Sales Strategy Engine

**Module:** `rflow/sales_strategy.py`  
**Status:** Implemented and integrated with the existing email writer  
**Feature flag:** `sales_strategy_enabled()` — defaults to `True`

---

## Overview

The Sales Strategy Engine selects the most relevant sales scenario for each
company based on verified research data. It runs after company intelligence
gathering and before email generation, providing strategic context that the
email writer uses to craft personalized outreach.

## Supported Scenarios

| Scenario | Name | Description |
|----------|------|-------------|
| `missed_calls` | Missed calls | Business misses inbound calls outside operating hours |
| `appointments` | Appointments / booking | No online booking system; appointments by phone or form only |
| `availability_24_7` | 24/7 availability | Not available around the clock for urgent needs |
| `repetitive_questions` | Repetitive questions | Staff spends time answering the same questions by phone |
| `sales_opportunities` | Sales opportunities | Missed sales due to unanswered calls or no follow-up |

## Structured Output

The engine returns a `SalesStrategyResult` with the following fields:

| Field | Type | Description |
|-------|------|-------------|
| `company_id` | str | Target company ID |
| `selected_scenario` | str | Primary scenario (one of the 5) |
| `alternative_scenario` | str | Secondary scenario (different from primary) |
| `scenario_scores` | dict[str, float] | Score 0-100 for each scenario |
| `confidence` | float | Confidence 0-100 |
| `selection_reason` | str | Reason grounded in verified research |
| `verified_evidence` | list[str] | Specific facts supporting the choice |
| `potential_business_problem` | str | The business problem addressed |
| `recommended_value_proposition` | str | Value proposition grounded in research |
| `recommended_email_angle` | str | Angle to take in the email |
| `recommended_call_to_action` | str | Specific, low-friction CTA |
| `claims_to_avoid` | list[str] | Claims not supported by research |
| `missing_information` | list[str] | Facts wished for but unverified |
| `requires_manual_review` | bool | True if confidence < 60 |

## Rules (Enforced in Code)

1. **No invented facts** — All reasoning grounded in verified company research
2. **No invented business problems** — Missed calls, lost customers, etc. must be evidenced
3. **No unverified integrations** — Never claim capabilities not implemented
4. **No false 24/7 promises** — Only if research supports the need
5. **No speculative problems as facts** — Hypotheses flagged as hypotheses
6. **Scenario scores are estimates** — 0-100, not probabilities
7. **Confidence < 60 triggers manual review** — `requires_manual_review=True`
8. **Preserve scenario during follow-ups** — Same scenario used for follow-up sequence
9. **No repeated arguments** — Successive messages use different angles

## Integration Points

### Writer Integration

The engine result is appended to the writer prompt via `scenario_prompt_block()`:

```
── SALES STRATEGY ──
Selected scenario: missed_calls (Missed calls)
Alternative scenario: appointments
Confidence: 85/100
Selection reason: ...
Business problem: ...
Value proposition: ...
Email angle: ...
Call to action: ...

VERIFIED EVIDENCE (only use these facts):
  - ...

CLAIMS TO AVOID (never state these in the email):
  - ...

MISSING INFORMATION (do not invent):
  - ...
```

This block is added to the prompt before the model generates the email, ensuring
the writer knows which angle to take without inventing claims.

### Storage

Results are persisted to `sales_strategy_results` table for audit and dashboard:

| Column | Type |
|--------|------|
| id | TEXT PRIMARY KEY |
| company_id | TEXT NOT NULL |
| selected_scenario | TEXT NOT NULL |
| alternative_scenario | TEXT NOT NULL |
| scenario_scores_json | TEXT NOT NULL |
| confidence | REAL NOT NULL |
| selection_reason | TEXT |
| verified_evidence_json | TEXT |
| potential_business_problem | TEXT |
| recommended_value_proposition | TEXT |
| recommended_email_angle | TEXT |
| recommended_call_to_action | TEXT |
| claims_to_avoid_json | TEXT |
| missing_information_json | TEXT |
| requires_manual_review | INTEGER DEFAULT 0 |
| created_at | TIMESTAMP DEFAULT CURRENT_TIMESTAMP |
| environment | TEXT DEFAULT 'production' |

## Usage

```python
from rflow.sales_strategy import select_scenario, sales_strategy_enabled, scenario_prompt_block

if sales_strategy_enabled():
    result = await select_scenario(brain, state, company_id)
    await save_strategy_result(state, result)
    prompt_block = scenario_prompt_block(result)
    # Append prompt_block to writer prompt
```

## Confidence Thresholds

| Confidence | Action |
|------------|--------|
| >= 60 | Email can be generated with standard claims |
| < 60 | `requires_manual_review=True` — use cautious language, avoid strong claims |

## What the Engine Does NOT Do

- Does NOT write emails (delegates to existing writer)
- Does NOT send emails (delegates to existing sender)
- Does NOT bypass Quality Gate or Anti-Template
- Does NOT bypass compliance checks
- Does NOT override the Outreach Ledger
- Does NOT reset prospect statuses
