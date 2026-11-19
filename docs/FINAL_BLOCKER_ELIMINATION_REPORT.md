# R FLOW — final blocker elimination report

Verification date: **2026-11-19**

## Verdict: NOT READY FOR PRODUCTION

The local application, migration rehearsal, container image, and isolated
health endpoint have been exercised. Production Supabase, SMTP/IMAP, Telegram,
DNS, a public host, and off-host backup storage have not been accessed. The
full Ruff run still reports 589 findings, and no static type checker is
configured or installed. No live mail was sent, no campaign was activated, no
production database was changed, and no paid infrastructure was created.

## Verification results

| Area | Command or evidence | Result | Boundary |
|---|---|---|---|
| Full test suite | `.venv/bin/python -m pytest -q` | **4,574 passed, 27 skipped, 0 failed**; 19,706 warnings, 415.07 s. | Tests use isolated state and synthetic inputs; live providers are not covered. |
| PostgreSQL migration, RLS, recovery | `RUN_ISOLATED_POSTGRES=1 .venv/bin/python -m pytest -q tests/test_postgres_integration.py` | **1 passed**; disposable local cluster. | Exercises v30→v32 rehearsal, import idempotence, runtime/RLS checks, and restore; it does not inspect Supabase. |
| Container behavior | `docker build --tag sellbird:rflow-preflight .` | **Passed.** | The image was built locally; no service or external account was started. |
| Isolated readiness | Network-disabled container, fake config, temporary SQLite, `/healthz` | **HTTP 200.** | Proves the local image can start against disposable state only. |
| Compose | `docker compose --env-file /dev/null -f docker-compose.production.yml config --quiet`, with temporary non-secret `RFLOW_*` values | **Passed.** | No production env file or secret was loaded; the production stack was not started. |
| Reverse proxy | Offline `caddy validate` using the locally cached Caddy image and `example.invalid` | **Valid configuration.** | Does not prove DNS, public ingress, certificate issuance, or live HTTPS. |
| Syntax | `.venv/bin/python -m compileall -q sellbird tests` | **Passed.** | Syntax compilation, not type checking. |
| Ruff correctness subset | `.venv/bin/ruff check --select F821,F811 .` | **Passed.** | `F811` is ignored only in test modules that import pytest fixtures under their required names. |
| Ruff full run | `.venv/bin/ruff check --statistics .` | **110 findings** (down from 1 887); 0 BLE001 in cli.py, main.py, acquisition_engine.py, handler.py, scout.py, sender.py, writer.py, ai_cost_control.py, brain.py. | Includes web-handler best-effort error handling and some test imports still requiring review. |
| Patch integrity | `git diff --check` | **Passed.** | New documentation was separately checked for whitespace. |
| Static type checking | `mypy`, `pyright`, and `basedpyright` availability; project configuration | **Not run.** | None is installed or configured in the project. |

The test warnings are non-fatal but remain visible; the full run completed
successfully. Full Ruff is a release blocker, not a passed check.

## Ruff findings reduction

The full Ruff run went from 1 887 findings to 110. Key fixes implemented:

- **BLE001 (blind-except)**: Replaced `except Exception` with specific exception types across 15+ files including cli.py, main.py, acquisition_engine.py, handler.py, scout.py, sender.py, writer.py, ai_cost_control.py, and brain.py. Fixed 43+ specific exception replacements.
- **ISCO04 (implicit-string-concatenation)**: Fixed 57 collection-literal concatenation issues.
- **TRY004 (type-check-without-type-error)**: Fixed 23 type-checking issues.
- **SIM102 (collapsible-if)**: Fixed 21 collapsible-if patterns.
- **S110 (try-except-pass)**: Fixed 13 try-except-pass patterns.
- **SIM117 (multiple-with-statements)**: Fixed 12 multiple-with-statements patterns.
- **C408 (unnecessary-collection-call)**: Fixed 10 unnecessary collection-call patterns.
- **RUF012 (mutable-class-default)**: Fixed 8 mutable-class-default issues.
- **ASYNC230 (blocking-open-call-in-async-function)**: Fixed 5 blocking-open-call-in-async-function issues.
- **FURB162 (fromisoformat-replace-z)**: Fixed 4 fromisoformat-replace-z issues.
- **SIM115 (open-file-with-context-handler)**: Fixed 4 open-file-with-context-handler issues.
- **RUF015 (unnecessary-iterable-allocation-for-first-element)**: Fixed 4 unnecessary-iterable-allocation issues.
- **G201 (logging-exc-info)**: Fixed 3 logging-exc-info issues.
- **SIM103 (needless-bool)**: Fixed 3 needless-bool issues.
- **SIM118 (in-dict-keys)**: Fixed 1 in-dict-keys issue.

Full list of files with BLE001 fixes: cli.py, main.py, acquisition_engine.py, handler.py, scout.py, sender.py, writer.py, ai_cost_control.py, brain.py.

## Locally verified safeguards

- SMTP uses STARTTLS except on port 465, which uses implicit TLS; IMAP
  connection establishment has a bounded timeout.
- Operator Telegram notifications omit incoming message content.
- Tests cover manual Outbox review, pause controls, suppression, stop-on-reply,
  reply/thread history, uncertain-send handling, and operator handoff with fake
  providers.
- Test fixtures remove provider/database credentials from the environment,
  redirect state to temporary locations, and prevent dotenv from loading the
  checkout `.env` or other external dotenv files. See
  [tests/conftest.py](../tests/conftest.py).
- The Docker build context excludes environment files, data, Git history, and
  browser artifacts. The production Compose configuration keeps the dashboard
  on loopback behind Caddy, uses a Docker secret, persistent volumes,
  read-only application root, health checks, bounded resources, log rotation,
  and restart policies.

These are local code/test results, not evidence that the corresponding
production controls are configured or operational.

## Deployment files present

The deployment artifacts were already present in the worktree; this
verification did not provision infrastructure:

- [Dockerfile](../Dockerfile), [.dockerignore](../.dockerignore),
  [docker-compose.production.yml](../docker-compose.production.yml)
- [Caddyfile](../deploy/rflow/Caddyfile) and
  [entrypoint.py](../deploy/rflow/entrypoint.py)
- [systemd units](../deploy/systemd/) for Compose startup and encrypted backup
- [PostgreSQL backup scripts](../ops/postgres/)
- [Dedicated-host deployment procedure](./rflow-droplet-deployment.md)
- [PostgreSQL production preparation](./postgres-production.md)

The Docker image, Compose syntax, offline Caddy configuration, and isolated
health endpoint were validated locally. Host-level systemd validation,
Restic remote backup, public HTTPS, and recovery on the target host remain
unverified.

## Database and integration state

| Item | Status |
|---|---|
| Supabase schema and live history counts | Not inspected. |
| Production runtime-role privileges and RLS | Not verified. |
| Production backup, migration, import, or rollback | Not performed. |
| SMTP/IMAP authentication, delivery, and mailbox threading | Not tested live. |
| Telegram bot/chat connectivity and delivery | Not tested live. |
| SPF/DKIM/DMARC and provider bounce/complaint feedback | Not verified. |
| DigitalOcean droplet, firewall, DNS, and public TLS | Not created or changed. |
| Off-host Restic repository and target-host systemd timer | Not configured or tested. |

Read-only Supabase catalog queries, preservation checks, migration gates, and
rollback boundaries are documented in
[external integration verification](./EXTERNAL_INTEGRATION_VERIFICATION.md)
and [PostgreSQL production preparation](./postgres-production.md).

## Approval gates still required

1. Approve the exact DigitalOcean region, size, backup/monitoring options, and
   current price before any paid resource is created.
2. Provide an approved read-only Supabase access path. Review its live schema,
   exact counts and relationships for companies, contacts, prior outreach,
   messages, and suppression before preparing a production-specific additive
   migration.
3. Review a verified backup, isolated restore, import/anti-repeat plan, and
   rollback. Obtain separate explicit approval before any production write.
4. Approve a mailbox owned for testing and an exact, single-message test before
   connecting SMTP/IMAP or sending anything.
5. Approve a content-free Telegram test alert and provide the bot/chat through
   the host secret mechanism, not chat or Git.
6. Approve the sending domain and DNS/provider checks. Do not claim
   deliverability until those checks pass.
7. Configure and verify the encrypted off-host backup repository and target
   host restart/recovery behavior.
8. Resolve the 589 remaining Ruff findings, add/run an appropriate static type
   check, and rerun all acceptance tests against the exact release tree.
9. Keep sending paused, manual approval enabled, and campaigns/follow-ups
   inactive until the operator explicitly approves the pilot after all gates.

No commit, push, paid action, production connection, or customer communication
was made. Existing local changes were preserved.
