# R FLOW — external integration verification



## Status

No production integration was contacted during local verification. No
production `.env` values were read or printed. No Supabase write, email,
campaign, Telegram request, DNS change, paid API call, or droplet creation was
performed.

Ruff full run: 110 findings (down from 1 887); all BLE001 blind-except fixes
across 9 files implemented; release requires zero critical Ruff findings or
documented exception justifications.

| Integration | Local evidence | Live status | Required next step |
|---|---|---|---|
| Docker image | Production image built locally; a network-disabled container with fictional config returned HTTP 200 from `/healthz`. | Not deployed to a host. | Approve a dedicated host and price; then deploy and repeat health checks there. |
| Docker Compose | Production Compose validated using an empty env file and disposable, non-secret paths. | No production Compose stack started. | Validate with the approved host-only interpolation file after it is created. |
| PostgreSQL | Disposable local cluster passed v30→v32 migration/import/RLS/backup-restore rehearsal with synthetic data. | Supabase schema, row counts, history, suppression, and role grants remain unverified. | Obtain approved read-only access and complete the preflight below. |
| SMTP / IMAP | Fake-provider tests cover guarded sends, inbound processing, and uncertain outcomes. | No mailbox connection or message was attempted. | Approve a mailbox owned for testing; verify TLS, sync, threading, and one exact test message. |
| Telegram | Unit tests cover content-free operator alerts. | Bot token, chat, reachability, and delivery are unverified. | Configure via host secrets and request approval for one content-free test alert. |
| DNS / deliverability | Code and documentation describe SPF, DKIM, DMARC, bounce suppression, and sending limits. | No live DNS or provider feedback was checked; deliverability is not verified. | Approve the domain and DNS check; verify provider feedback and thresholds before sending. |
| Caddy / HTTPS | Compose and Caddy configuration files are present. | No live certificate or public endpoint was tested; Caddy is not installed locally. | Verify DNS and firewall on the approved host, then check certificate and HTTPS externally. |
| Restic / systemd | Backup scripts and units are present; local PostgreSQL restore rehearsal passed. | Restic and `systemd-analyze` are unavailable locally; no off-host repository or host timer was tested. | Configure protected credentials on the new host, run `restic check`, and restore into a separate database. |
| DigitalOcean | Deployment procedure and firewall requirements are documented. | No droplet was created and no GSM2SIP resource was accessed. | Present and approve the exact plan, region, and current price before provisioning. |

## Supabase read-only preflight

Use an approved read-only credential through a protected `psql` service file.
Do not put a password in a command, URL in shell history, chat, or a report.
These catalog queries do not modify data. Their results must remain in the
operator's private working notes; publish only aggregate counts and pass/fail
status.

### Inventory non-system relations

```sql
SELECT n.nspname AS schema_name,
       c.relname AS relation_name,
       c.relkind AS relation_kind
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
ORDER BY n.nspname, c.relname;
```

### Inspect columns and key constraints

```sql
SELECT table_schema, table_name, ordinal_position, column_name,
       data_type, is_nullable
FROM information_schema.columns
WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
ORDER BY table_schema, table_name, ordinal_position;
```

```sql
SELECT n.nspname AS schema_name, t.relname AS table_name,
       c.conname AS constraint_name, c.contype AS constraint_type,
       pg_catalog.pg_get_constraintdef(c.oid, true) AS definition
FROM pg_catalog.pg_constraint AS c
JOIN pg_catalog.pg_class AS t ON t.oid = c.conrelid
JOIN pg_catalog.pg_namespace AS n ON n.oid = t.relnamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY n.nspname, t.relname, c.conname;
```

### Inspect row-level security and table privileges

```sql
SELECT n.nspname AS schema_name, c.relname AS table_name,
       pg_catalog.pg_get_userbyid(c.relowner) AS owner,
       c.relrowsecurity AS row_security_enabled,
       c.relforcerowsecurity AS row_security_forced
FROM pg_catalog.pg_class AS c
JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND c.relkind IN ('r', 'p')
ORDER BY n.nspname, c.relname;
```

```sql
SELECT schemaname, tablename, policyname, permissive, roles,
       cmd, qual, with_check
FROM pg_catalog.pg_policies
ORDER BY schemaname, tablename, policyname;
```

```sql
SELECT table_schema, table_name, grantee, privilege_type, is_grantable
FROM information_schema.role_table_grants
WHERE grantee IN (
    'anon', 'authenticated', 'service_role', 'sellbird_app',
    'rflow_authorizer', 'rflow_migrator'
)
ORDER BY table_schema, table_name, grantee, privilege_type;
```

### Reconcile historical data without assuming the live schema

The legacy table names and relationships must be discovered from the inventory
above; do not assume the rehearsal schema matches Supabase. After the owner
reviews the mapping, run exact `COUNT(*)` queries for every source table
holding companies, contacts, prior outreach, messages, and suppressions. Check
primary-key uniqueness, foreign-key or join integrity, orphaned history,
suppression coverage, duplicate identities, and which records would be
eligible for import. Compare source and rehearsal counts plus stable IDs and
hashes. Do not mark the import validated if any count, relationship, or
suppression check differs.

No schema change or write is authorized by this preflight. Before any
production write, prepare the production-specific additive migration,
timestamped backup and restore evidence, exact import/anti-repeat plan,
rollback steps, expected downtime, and costs; obtain separate explicit
approval. The local rehearsal compilers documented in
[PostgreSQL production preparation](./postgres-production.md) must not be
applied directly to Supabase.

## Mail and Telegram verification boundary

Live provider checks are intentionally omitted until approved credentials and
an owned test mailbox/chat are available. When authorized:

1. Verify SMTP uses STARTTLS (or implicit TLS on port 465) and IMAP uses
   certificate validation and a bounded connection timeout.
2. Verify inbound identity uses Message-ID, In-Reply-To, References, and the
   provider's stable thread identity; leave ambiguous matches unresolved.
3. Use a single explicitly approved test message, not a campaign. Reconcile
   the provider's final result before any retry; an uncertain result must not
   trigger automatic retransmission.
4. Verify Telegram delivers only a fixed event and opaque internal reference,
   never message body, address, subject, or credentials.
5. Record only counts and pass/fail outcomes here. Keep provider IDs,
   addresses, message bodies, and tokens private.
