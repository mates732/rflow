# PostgreSQL production preparation

Production requires exactly one explicit database backend. PostgreSQL uses
`RFLOW_DATABASE_URL` and `RFLOW_AUTHORIZER_DATABASE_URL`, and remote
connections require `sslmode=verify-full`. The interim SQLite mode is
opt-in-only through `RFLOW_SQLITE_PATH=/app/data/rflow.db`; startup
requires that existing database to be schema v52 with `integrity_check=ok`.
There is no implicit SQLite fallback. Startup never creates or migrates a
production schema.

SQLite v52 is the current interim authority while the PostgreSQL data and
schema history remain unreconciled. A SQLite-to-PostgreSQL cutover is not
automatic: the import rehearsal below is test-only and needs a separately
approved production schema/import plan.

## Important: do not apply the test baseline to Supabase

`rflow.postgres_schema.compile_postgres_baseline()` compiles the current
SQLite migrations for disposable local PostgreSQL tests. It has no Supabase
history, schema mapping, or import logic. It is not a production migration.
Do not run its output against the existing Supabase project.

For a synthetic import rehearsal, use
`compile_postgres_baseline(include_seed_data=False)` to create an empty v52
application schema. The separate
`rflow.postgres_import.import_sqlite_snapshot()` helper accepts only a
closed SQLite v30–v52 snapshot and an isolated PostgreSQL 17 Unix socket under
`/tmp/rflow-phase6-pg17-*`, with a database named `rflow_phase6_*`. It validates
snapshot integrity and upgrades older snapshots to v52 in a private temporary
copy; it never modifies the source. It reports the original version and hash,
and refuses legacy upgrades if the migration chain advances without being
reverified. It validates migration
checksums, table/column inventories, foreign keys and row counts, and performs
the inserts in one transaction. This test-only guard prevents using the helper
against Supabase or another remote database. An identical completed import may
be repeated: typed row multisets and counts must match across every table.
Partial or conflicting targets are refused, not repaired. The comparison and
import hold table locks in the disposable database. It does not set
`schema_status.historical_imported`; the separate historical import contract
still requires its own approved source, reconciliation and validation.

The test-only importer can also accept separate closed snapshots using
`component_snapshots` keys `ledger`, `sync_queue`, and `rate_limiter`. It
reports each snapshot's SHA-256, includes component rows in reconciliation,
and rolls back on conflicting rows or changing snapshots. Older queue
snapshots without claim columns are accepted. This is a synthetic rehearsal,
not an approved production import or a resolution of conflicting histories.
For a v30 snapshot, v31's newly created, disabled send-policy seed has no
historical timestamp. The private copy uses `1970-01-01 00:00:00` as an
explicit unknown-time sentinel rather than recording a different import time
on each rehearsal; existing policy rows and timestamps are preserved.
PostgreSQL is not a complete application backend until all stores have an
approved reconciliation and production migration plan.

When the main database is PostgreSQL, the ledger locator must be explicitly
configured as a `pg:` locator after existing ledger history has been reconciled.
The application refuses a local SQLite ledger in this mode rather than silently
switching stores. Ledger suppression and first-email reservations serialize
per normalized address, and a suppressed address cannot be newly reserved.
Recording a reply cancels scheduled or claimed follow-ups, fencing the old
worker. A later first-email outcome preserves the replied status and does not
schedule a new follow-up. Inbox processing cancels published pending or
approved ledger drafts, and the scheduler retries reconciliation after a
restart and checks again after publication. Follow-up claims lock the ledger
contact until the outbox claim commits. SQLite supports one file or separate
attached files; PostgreSQL requires the ledger and outbox to use the exact
same locator and otherwise refuses the claim. Missing, mismatched or
non-sendable ledger entries are held. A reply received after a claim cannot
recall a message already in flight; this is not a guarantee about delivery
after a claim.
An outbox status update fenced by an expected status or environment does not
update delivery attempts, review results or notifications if the outbox row
did not match. Outbox claims are also restricted to the worker's environment.
Ledger-generated `kind=followup` drafts are currently held for review rather
than sent: its complete delivery and reconciliation path is not yet verified.
The cold path covers recipient send windows, compliance checks and follow-up
automation policy, but the hold runs first; those checks have only been
exercised with the hold bypassed in tests. The same test-only path checks
that the routed provider still matches the origin and rechecks the inbox and
provider after claiming. Immediately before a test-only provider call it
checks the claimed item's status and delivery fields again, holding changed
content for review. These checks do not establish mailbox identity or prevent
a reply or edit racing after the final check. If a claimed outbox item cannot
be reloaded, the sender logs the error and does not send stale queue data.
The deterministic deliverability and postal-footer gates now treat it as cold
email, and existing sent follow-ups count toward global and per-inbox cold
limits. The drain also applies those
cold caps before processing a ledger follow-up. Its ledger contact
ID is linked to a main prospect when an exact email match already exists.
Pending-review orphan drafts are also linked when the matching prospect
appears, provided their ledger ID and recipient still match. Approved drafts
are not relinked automatically. Newly published drafts copy mailbox, provider
and thread details only from a unique sent outbox message matching the ledger
message ID, prospect and recipient; missing or ambiguous matches are logged.
Claims recheck that the ledger origin is sent and that this unique outbox
origin still matches the draft's mailbox, provider, thread and reply reference.
Existing PostgreSQL origin rows are locked until the claim commits.
Previously published drafts and external sends may lack that provenance and
are held. This claim-time check does not eliminate changes or replies after
the claim. Do not remove the delivery hold until those paths and the other
cold-email controls are implemented and verified.
For a confirmed PostgreSQL outbox send, the scheduler can reconcile the
follow-up into the ledger only when its sent attempt, draft identity,
recipient, original message, provider and mailbox agree. The ledger message,
follow-up status and sync event commit together; concurrent or repeated
reconciliation does not duplicate them. Missing or conflicting evidence
stops reconciliation, and unknown delivery is not treated as sent. This
does not resolve ambiguous provider outcomes or authorize follow-up delivery.
The v48 queue supports PostgreSQL claims with expiring fencing tokens. New
PostgreSQL ledger reservations, send outcomes, replies, suppressions, and
follow-up outcomes enqueue events in the same transaction as the ledger
change. PostgreSQL enqueue transactions serialize their event insertion, and
the optional ordered claim mode stops behind the oldest unsynced or
dead-letter event. Imported older events still need reconciliation before
their order can be trusted. These events do not establish synchronization of
existing history or an ordered remote-delivery contract; the PostgreSQL sync worker remains
disabled because remote delivery is not yet idempotent. If recording a send
outcome fails, the ledger mutation rolls back; a provider may nevertheless
have accepted the message, so that outcome requires reconciliation, not an
automatic retry. Native PostgreSQL outbox delivery now consumes an atomic
v49 rate reservation before each provider call; failed or uncertain
attempts still consume the reservation. It enforces the configured daily
global cap along with the limiter's per-sender, per-domain and spacing defaults.
For selected holds detected before the provider call, a PostgreSQL sender
releases only its own attempt and can claim the approved item again later.
An uncertain or completed attempt is never released by this path. This does
not yet cover every pre-delivery hold or resolve uncertain delivery.
Provider outcomes are recorded only against the sender's live PostgreSQL
attempt. If the attempt no longer matches, the sender stops the drain and
records a reconciliation-needed action rather than overwriting another
attempt. This cannot recall a message already accepted by a provider.
Stale-send recovery is scoped to the current environment and changes only
attempts belonging to items recovered in that transaction.
An `unknown_delivery` item is surfaced in the Outbox for the configured
primary operator. After checking provider evidence, the operator can confirm
the provider message ID and timezone-aware send time, or confirm it was not
sent. Both decisions are audited with the evidence; confirming not sent clears
the old approval and returns the draft to review, never directly to sending.
The existing SQLite sync worker places non-idempotent contact and suppression
deliveries in a durable `failed` hold before the remote call. Timeouts,
cancellation, crashes and lost acknowledgments remain held for reconciliation
rather than being retried automatically; health reports this as degraded.
Delivery failures update its consecutive-failure pause, and a failure to
record the outcome stops that drain. The PostgreSQL reservation history must
be reconciled before relying on these limits after migration.
The dashboard's direct PostgreSQL reply path stays held pending full workflow
verification, and Instantly campaigns are held because their externally
scheduled messages cannot use per-message reservations. Autonomous runtime
supports PostgreSQL with built-in mock handlers only; non-mock operation and
custom handlers remain blocked. On SQLite, built-in mock handlers are also
quarantined rather than reported as real work when mock mode is off.
Execution requires an unexpired claim and
matching persisted job data. Non-mock budget-control failures hold the job.
Emergency-stop changes are persisted before the dashboard confirms them;
failed activation or failed clearing of an active stop leaves the local stop
active. Workers check the persisted stop for their environment before claiming
and executing jobs, including stops set by another worker. A claimed job held
by the stop returns to pending; a stop cannot recall work already in flight.
Do not treat these safeguards as an import or production cutover procedure.

Before any production schema change, obtain read-only database access and map
the existing schemas, tables, keys, constraints, suppression data, contacts,
and communication history. Then prepare and review an additive migration and
an import/reconciliation plan against a separate test project. The historical
import marker must remain false until counts, keys, relationships, and
suppression behavior have all been validated. No production changes have been
made by this preparation.

## Historical v32 import contract

The v32 schema introduced normalized contacts and addresses, company/contact links, versioned
company profiles and sourced facts, unified messages and attachment references,
IMAP checkpoints, legacy-source archives, reconciliation items, an audit log,
send attempts, and an explicit send policy. V32 adds source excerpts,
reliability, freshness, and verification metadata for company facts; email
claim reviews and delivery decisions are appended to the audit log. Historical
outreach remains an anti-repeat archive only; it creates neither a suppression
nor an outreach authorization. Historical drafts are not inserted into the
active Outbox.

`rflow.legacy_import.import_legacy_history()` accepts caller-supplied source
rows and never connects to `public`. It retains each source UUID and full
serialized payload, rejects a UUID whose payload hash changes, and imports
exactly 87 leads, 330 historical outreach rows, and 130 messages. The 30
`draft` messages with `sent_at` are marked for reconciliation. The separate
`ops/postgres/validate_import.sql` sets the test schema's import marker only
after verifying those counts and queue links. It is not a production import
command. It calls a `SECURITY DEFINER` validation function owned by
`rflow_owner`; only `rflow_migrator` may execute that function, while the
runtime role cannot update `schema_status` or invoke the validator.

`rflow.postgres_schema.compile_postgres_baseline(version=30)`,
`compile_postgres_v30_to_v31()`, and `compile_postgres_v31_to_v32()` are
disposable-cluster test compilers. They expect an existing `rflow` v30 or v31
schema and the legacy public tables;
it is not a complete migration from the current Supabase layout. In particular,
it must not be applied to Supabase until a production-specific additive
migration has been reviewed against the live schema and rehearsed against a
separate copy. Do not copy production data into a local test fixture.

The PostgreSQL rehearsal enables and forces RLS. `rflow_app` is a
non-owner, non-superuser, `NOBYPASSRLS` standalone login with explicitly
granted DML; it has no access to the four legacy `public` tables, no DELETE on
suppression or append-only evidence, and read-only access to `send_policy`.
`rflow_migrator` is a separate non-login role for archive import only.
Authorization records are written through the narrowly scoped
`rflow_authorizer` login, which can execute only the authorization procedure;
the function checks `session_user`, and `rflow_app` cannot execute it or
write authorization rows directly. The runtime reads this second credential
from `RFLOW_AUTHORIZER_DATABASE_URL`. It must point to the same database as
`RFLOW_DATABASE_URL` and must be kept separate from the runtime account.
Without it, PostgreSQL authorization writes fail closed. The runtime startup
check refuses an unvalidated import, missing v32 objects or indexes,
unexpected table ownership/RLS, legacy-table access, a privileged runtime or
authorizer role, enabled sending, or disabled manual approval.

The current application schema is v52. The disposable migration rehearsal
applies every incremental compiler from v30 through v52 twice, including the
v44 knowledge-claim classification, v45 runtime tables, v46 AI-budget
environment column, and v47 OutreachLedger tables, indexes, foreign keys, and
constraints, the v48 synchronization queue, v49 rate-limit tables, v50 job
claim fencing, v51 environment-scoped runtime identities, and v52 fenced
half-open circuit-breaker probes. Half-open probes run one at a time; expired
or replaced claims cannot report a successful recovery.
PostgreSQL runtime startup never creates ledger schema objects;
the PostgreSQL startup check requires the v44-v52 objects, indexes,
constraints, and privileges. This verifies migration ordering and idempotence
against a synthetic local cluster; it does not authorize or provide a
production migration.

The v43-and-later incremental migration path preflights the source-version
tables, columns, indexes, and required named constraints before emitting
schema changes. A version marker alone is not proof that the baseline is
complete. A failed preflight is diagnostic only: it does not repair the
database or authorize an in-place production migration.

Run the isolated tests with:

```bash
.venv/bin/pytest -q tests/test_state.py tests/test_postgres_backend.py tests/test_legacy_import.py
RUN_ISOLATED_POSTGRES=1 .venv/bin/pytest -q tests/test_postgres_integration.py
```

The integration test creates and removes a temporary local PostgreSQL cluster,
populates only synthetic rows, applies each migration from v30 through v52
twice, imports twice, validates RLS under `rflow_app`, and checks that public
legacy tables are inaccessible. It also starts v47 from pre-existing raw
OutreachLedger tables to verify that migration adopts them without runtime DDL.
This is a local integration rehearsal, not a live production database test.

The dedicated `test_postgres17_baseline_and_role_isolation` test additionally
exercises OutreachLedger reservations and leases on PostgreSQL 17 under the
restricted runtime role, including concurrent reservations, ownership and
expiry checks, bounded renewal, and reopening the ledger. It also reapplies
the role script and verifies that the runtime cannot create or alter tables.

### Recovery and rollback boundary

The v31 and v32 upgrades are additive and have no destructive down migration. Do not
attempt to roll back by dropping R FLOW objects from a database that contains
production writes. Before any future production change, take and verify a
restorable backup, rehearse a restore into a separate database, preserve the
original tables, and define a cutover/rollback plan that can disable the new
application without deleting imported or newly written records. If validation
fails, leave the schema version/import marker unapproved and keep the
application disconnected; recover into a new isolated database from the
verified backup rather than running destructive cleanup.

## Dedicated application role

After the final schema and its owner are established, run
`ops/postgres/create_app_role.sql` from a trusted `psql` session connected as a
role allowed to create roles and grant the schema privileges. It configures
the application and authorizer roles but does not set their passwords. Set
each password interactively with `\password rflow_app` and
`\password rflow_authorizer`; do not pass passwords in SQL or command-line
arguments. The application role receives DML access and sequence usage, but
cannot change the schema-status marker or create/alter database objects. The
authorizer role receives only schema usage and execution of the single
authorization procedure. Do not use the project owner or `postgres`
credentials as either application's runtime credentials.

Supabase may restrict custom roles or connection methods on a particular
project/plan. Confirm that role creation and password authentication are
supported before running the script; it has not been run against the live
project.

Put the application role's URL in the private Docker secret file as
`RFLOW_DATABASE_URL`, using `sslmode=verify-full` and a trusted root
certificate available inside the container. Never put a database password in
a command-line argument, source file, or Compose YAML.
Set a separate URL using the `rflow_authorizer` account as
`RFLOW_AUTHORIZER_DATABASE_URL`, with the same database host, port, and
database name. Neither role credential has been configured or used against
the live project.

## Dedicated DigitalOcean host

The production deployment specification is in
rflow-droplet-deployment.md. It uses Caddy for
HTTPS and host networking so Caddy can reach the dashboard's loopback-only
listener. Caddy is the only service listening publicly on ports 80/443; the
deployment does not use a private Docker bridge. Docker secrets, health checks,
and systemd restart on host boot are configured. It does not start acquisition,
a heartbeat worker, campaigns, or automatic sending. No droplet has been
created and no live database URL or credentials have been used.

The v32 rehearsal compiler is not a production-specific Supabase migration.
Do not start this Compose project until the live schema has been inspected
read-only, the production migration/import is separately reviewed and
approved, the import and role grants have been rehearsed on a separate
database, and the one-operator configuration is verified. Public ports are
80/443 only; never publish 5555, 5432, or Caddy admin 2019.

## Backups and recovery

Use the Supabase project's supported backup/PITR facility where available.
`ops/postgres/backup.sh` creates a private, timestamped custom-format
`pg_dump` and verifies it can be listed. The host timer invokes
`ops/postgres/backup-offsite.sh`, which uploads that dump to a separately
configured encrypted Restic repository and applies a 7-daily/4-weekly/12-monthly
retention policy before removing local staging. The dump preserves database
object ownership and ACLs; create required roles before restoring. Use a
protected libpq service file/password file and Restic password/credential files:

```bash
sudo systemctl start rflow-backup.service
```

The backup service must have read access to every schema that needs recovery;
the application role intentionally does not. Protect backups as production
data and copy them off the droplet. Keep the `.pgpass` file mode `0600`.

The isolated PostgreSQL integration test performs a restore rehearsal: it
creates a synthetic v30 database, imports the fixture history, runs the backup
script, restores the dump into a separate empty database, checks the imported
row counts and disabled send policy, and validates read-only runtime startup.
This tests local PostgreSQL backup/restore mechanics only; it is not a Supabase
restore or a validation of production data, role grants, or off-host Restic
configuration.

For an actual recovery rehearsal, restore a verified dump into a new isolated
database or test project, never over the live one. Validate schema, row counts,
foreign keys, suppression records, object owners, grants, and read-only
application startup there before planning any production cutover. Do not use
`pg_restore --clean` against the existing project. There is still no validated
Supabase mapping, production import, or production recovery rehearsal.
