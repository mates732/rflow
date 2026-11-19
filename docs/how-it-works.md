# How R Flow works

R Flow is a local operator control center for sales operations. The Python
package and SQLite database retain the historical `sellbird` name, but the
supported application runtime is R Flow, not an autonomous Sellbird agent.

## Startup

The desktop app starts or connects to the local dashboard. The dashboard opens
the existing SQLite database and loads the operator's settings. Startup does
not launch acquisition, profiling, analysis, follow-ups, email sending, or a
periodic scheduler. The legacy `sellbird run` command is a no-op so an older
launch item cannot restart the retired heartbeat.

The dashboard's system overview reports resident and on-demand service states.
An inactive module is not presented as running merely because its code or
configuration exists.

## Operator-started workflows

- **Acquisition:** run discovery and company profiling on demand. Discovery
  still applies the existing provider, spend, deduplication, and data-quality
  controls.
- **Draft generation:** request personalized drafts explicitly. Draft creation
  is separate from recipient authorization, approval, and sending.
- **Inbox:** synchronize a configured mailbox when requested. Messages and
  conversation history remain in the existing SQLite database.
- **Claude:** analysis and response drafting remain separate permissioned
  actions. Defaults stay off where configured off, and sensitive or uncertain
  messages continue to require human review.
- **Outbox:** each send must satisfy the existing authorization, suppression,
  deliverability, approval, and transport checks. Pause All and the sending
  kill switch remain independent controls.

The dashboard, CLI, tray, and desktop app use the same backend and database;
they do not start a parallel acquisition service or create a second store.
Individual CLI commands that perform research or data operations remain
available for explicit operator use.

## Model isolation and usage

When an operator requests a model-assisted task, R Flow uses the configured
Claude or Codex subscription provider. Model calls are isolated and do not
receive tools or authority to change operator permissions. Usage and task
results are recorded through the existing state and audit mechanisms.

## Project structure

```
sellbird/
├── cli.py               # dashboard and explicit CLI operations
├── dashboard.py         # local FastAPI API and runtime status
├── state.py             # existing SQLite schema and migrations
├── operator_center.py   # operator permissions and automation controls
├── pipeline.py          # explicit discovery/profile stages
├── gate.py              # deterministic pre-send checks
├── agents/              # preserved acquisition and communication logic
├── integrations/        # mailbox and model-provider adapters
└── web/                 # dashboard HTML/CSS/JS — no build step

desktop/macos/            # SwiftUI wrapper around the local dashboard
skills/                   # approved sales and response knowledge
prompts/                  # model task instructions
tests/                    # mocked provider and workflow tests
```

## Operating principles

**The operator starts work.** R Flow does not run an autonomous heartbeat or
schedule future acquisition cycles.

**Permissions are separate.** Research, drafting, analysis, replies, and
sending are not interchangeable. Draft approval does not create legal
authorization to contact, and a public address alone does not grant it.

**Safety survives a restart.** Operator settings and existing history remain
in SQLite; startup does not reset Pause All, the sending kill switch, the
Outbox, or Inbox state.

**The database is the asset.** The current database, conversations, drafts,
audit history, configuration, and knowledge base are retained. R Flow does not
migrate them to a parallel system.
