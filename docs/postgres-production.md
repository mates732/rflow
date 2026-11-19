# PostgreSQL production preparation

Sellbird can select PostgreSQL through `SELLBIRD_DATABASE_URL`. In
`SELLBIRD_ENV=production`, it refuses SQLite fallback and requires
`sslmode=verify-full` for remote databases. Startup checks the managed schema
version and the historical-import marker; it never creates or migrates a
production schema.

## Important: do not apply the test baseline to Supabase

`sellbird.postgres_schema.compile_postgres_baseline()` compiles the current
SQLite migrations for disposable local PostgreSQL tests. It has no Supabase
history, schema mapping, or import logic. It is not a production migration.
Do not run its output against the existing Supabase project.

Before any production schema change, obtain read-only database access and map
the existing schemas, tables, keys, constraints, suppression data, contacts,
and communication history. Then prepare and review an additive migration and
an import/reconciliation plan against a separate test project. The historical
import marker must remain false until counts, keys, relationships, and
suppression behavior have all been validated. No production changes have been
made by this preparation.

## R FLOW schema v32 rehearsal

The application schema is now versioned as v32. Its additive SQLite migration
adds normalized contacts and addresses, company/contact links, versioned
company profiles and sourced facts, unified messages and attachment references,
IMAP checkpoints, legacy-source archives, reconciliation items, an audit log,
send attempts, and an explicit send policy. V32 adds source excerpts,
reliability, freshness, and verification metadata for company facts; email
claim reviews and delivery decisions are appended to the audit log. Historical
outreach remains an anti-repeat archive only; it creates neither a suppression
nor an outreach authorization. Historical drafts are not inserted into the
active Outbox.

`sellbird.legacy_import.import_legacy_history()` accepts caller-supplied source
rows and never connects to `public`. It retains each source UUID and full
serialized payload, rejects a UUID whose payload hash changes, and imports
exactly 87 leads, 330 historical outreach rows, and 130 messages. The 30
`draft` messages with `sent_at` are marked for reconciliation. The separate
`ops/postgres/validate_import.sql` sets the test schema's import marker only
after verifying those counts and queue links. It is not a production import
command. It calls a `SECURITY DEFINER` validation function owned by
`rflow_owner`; only `rflow_migrator` may execute that function, while the
runtime role cannot update `schema_status` or invoke the validator.

`sellbird.postgres_schema.compile_postgres_baseline(version=30)`,
`compile_postgres_v30_to_v31()`, and `compile_postgres_v31_to_v32()` are
disposable-cluster test compilers. They expect an existing `rflow` v30 or v31
schema and the legacy public tables;
it is not a complete migration from the current Supabase layout. In particular,
it must not be applied to Supabase until a production-specific additive
migration has been reviewed against the live schema and rehearsed against a
separate copy. Do not copy production data into a local test fixture.

The v32 PostgreSQL rehearsal enables and forces RLS. `sellbird_app` is a
non-owner, non-superuser, `NOBYPASSRLS` standalone login with explicitly
granted DML; it has no access to the four legacy `public` tables, no DELETE on
suppression or append-only evidence, and read-only access to `send_policy`.
`rflow_migrator` is a separate non-login role for archive import only.
Authorization records are written through the narrowly scoped
`rflow_authorizer` login, which can execute only the authorization procedure;
the function checks `session_user`, and `sellbird_app` cannot execute it or
write authorization rows directly. The runtime reads this second credential
from `SELLBIRD_AUTHORIZER_DATABASE_URL`. It must point to the same database as
`SELLBIRD_DATABASE_URL` and must be kept separate from the runtime account.
Without it, PostgreSQL authorization writes fail closed. The runtime startup
check refuses an unvalidated import, missing v32 objects or indexes,
unexpected table ownership/RLS, legacy-table access, a privileged runtime or
authorizer role, enabled sending, or disabled manual approval.

Run the isolated tests with:

```bash
.venv/bin/pytest -q tests/test_state.py tests/test_postgres_backend.py tests/test_legacy_import.py
RUN_ISOLATED_POSTGRES=1 .venv/bin/pytest -q tests/test_postgres_integration.py
```

The integration test creates and removes a temporary local PostgreSQL cluster,
populates only synthetic rows, applies v30, v31, and v32 twice, imports twice,
validates RLS under `sellbird_app`, and checks that public legacy tables are
inaccessible. This is a local integration rehearsal, not a live Supabase test.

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
each password interactively with `\password sellbird_app` and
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
`SELLBIRD_DATABASE_URL`, using `sslmode=verify-full` and a trusted root
certificate available inside the container. Never put a database password in
a command-line argument, source file, or Compose YAML.
Set a separate URL using the `rflow_authorizer` account as
`SELLBIRD_AUTHORIZER_DATABASE_URL`, with the same database host, port, and
database name. Neither role credential has been configured or used against
the live project.

## Dedicated DigitalOcean host

The production deployment specification is in
[rflow-droplet-deployment.md](./rflow-droplet-deployment.md). It uses Caddy for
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
