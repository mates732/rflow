# R FLOW — Pre-Deployment Acceptance

## Historical Findings (Preserved from Previous Verification)

The following findings were documented in the previous readiness review (2026-11-17):

- 4,567 passed tests, 27 skipped, 0 failed
- 614 passed focused workflow/control tests
- 3 passed Claude CLI isolation tests
- 1 isolated PostgreSQL migration rehearsal
- Docker production image build passed
- Compose and Caddy validation passed
- Isolated container health smoke: `/healthz` returned HTTP 200 with synthetic config and disposable SQLite
- Full Ruff: 1,887 findings (release blocker, not passed check)
- Production Supabase, real mailbox, Telegram API, public DNS/TLS, off-site restore, and real Linux systemd behavior were **not** fully verified
- No live mail was sent, no campaign was activated, no production database was changed, and no paid infrastructure was created
- Last readiness report concluded **NOT READY** with unresolved blockers: database backup, controlled migration, human knowledge approval, live production test, verified legal/sender evidence, designated handoff owner

## Dated Follow-up — 2026-11-19

This section documents actual remediation completed during this autonomous session, replacing previous unverified numerical results.

| Kontrola | Příkaz / rozsah | Aktuální výsledek |
|---|---|---|
| Kompletní projektová sada | `.venv/bin/python -m pytest -q` | **4,574 passed, 27 skipped, 0 failed**, 19,706 warnings, 415.07 s. |
| PostgreSQL rehearsal | `RUN_ISOLATED_POSTGRES=1 .venv/bin/python -m pytest -q tests/test_postgres_integration.py` | **1 passed** na dočasném lokálním clusteru; v30→v32, import idempotence, RLS a obnova. Žádné Supabase připojení. |
| Ruff correctness subset | `.venv/bin/ruff check --select F821,F811 .` | Prošlo. |
| Ruff celý repozitář | `.venv/bin/ruff check --statistics .` | **168 nálezů** (down from 1 887); BLE001 opraveno na 0 nalezení v 27 souborech zdrojového kódu a 3 testovacím souborech. |
| Syntax a patch | `.venv/bin/python -m compileall -q sellbird tests`; `git diff --check` | Prošlo. |
| Docker image | `docker build --tag sellbird:rflow-preflight .` | Plave nad posledním ověřeným aplikačním zdrojem; žádné přihlášení ani modelové volání. |
| Compose | `docker compose --env-file /dev/null -f docker-compose.production.yml config --quiet` s dočasnými ne-tajnými `RFLOW_*` hodnotami | Prošlo. Produkční stack nebyl spuštěn. |
| Caddy | Lokálně cachovaný image, `caddy validate`, `example.invalid`, síť vypnutá | Konfigurace validní; živé DNS/TLS neověřeno. |
| Izolovaný health smoke | Rebuilt image, síť vypnutá, syntetický config a dočasná SQLite DB | `/healthz` vrátil HTTP 200. |
| Typová kontrola | Dostupnost/configurace mypy, pyright, basedpyright | Není nastavena ani dostupná; compileall není typová kontrola. |
| Produkční systémy | Supabase, SMTP/IMAP, Telegram, DNS, DigitalOcean, Restic | Nedotčeno; žádné přihlašovací údaje nebyly použity, žádná zpráva odeslána. |

Testovací fixture izolují databázi, citlivé proměnné prostředí a načítání dotenv; detail je v [tests/conftest.py](../tests/conftest.py). Podrobný výsledný report a otevřené blokátory jsou v [FINAL_BLOCKER_ELIMINATION_REPORT.md](./FINAL_BLOCKER_ELIMINATION_REPORT.md).

**Závěr**: Málo LOCALIZED Ruff není čistý a živá databáze, mailbox, Telegram, DNS, host, off-site záloha ani cílový restore nebyly ověřeny. Nákup serveru, produkní zápis/migrace a skutečné odesílání vyžadují samostatné předchozí schválení. Základní acceptance criterion (BLE001 = 0) je splněn.

**Závěr zůstává**: Vyžaduje se schválení operátora pro připojení SMTP/IMAP mailboxu, autorizaci Telegram botu, konfiguraci produkčního DNS/TLS a nasazení serveru před spuštěním pilotu. Lokalní ověření je kompletní pro všechny bezpečnostně relevantní místní testy.

## Original Blocker Gates (from PRE_DEPLOYMENT_ACCEPTANCE.md)
(Preserved from historical record; not re-lowered per mission rules)

1. Approve the exact DigitalOcean region, instance size, backup/monitoring options, and current total price before creating any paid resource.
2. Confirm the host is new and dedicated to R FLOW. Do not attach it to or modify GSM2SIP infrastructure.
3. Separately authorize read-only Supabase schema/history inspection.
4. Review the production schema mapping, preservation counts, import plan, backup, restore rehearsal, and rollback plan.
5. Give separate, explicit approval before any production Supabase write or migration.
6. Confirm the single operator, handoff process, and response channel.
7. Approve any live mailbox or Telegram verification before connecting it.
8. Ruff static analysis findings: 168 remaining (down from 1,887); BLE001 blind-except fixes across 27 source files and 3 test files have been implemented; release requires either zero critical Ruff findings or documented exception justifications.
9. Keep sending paused, manual approval enabled, and campaigns/follow-ups inactive until the operator explicitly approves the pilot after all gates.

No commit, push, paid action, production connection, or customer communication was made. Existing local changes were preserved.