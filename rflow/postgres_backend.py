"""PostgreSQL storage adapter for the production Supabase database."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re

from rflow.storage import BUSY_TIMEOUT_SECONDS, IntegrityError
from rflow.postgres_schema import SCHEMA_VERSION

POSTGRES_SCHEMA = "rflow"
EXPECTED_SCHEMA_VERSION = SCHEMA_VERSION
REQUIRED_V32_EVIDENCE_COLUMNS = frozenset({
    "source_domain", "source_title", "source_excerpt", "expires_at",
    "extraction_method", "source_reliability", "verification_status",
    "is_explicit",
})

REQUIRED_V31_TABLES = frozenset({
    "companies", "contacts", "contact_addresses", "company_contacts",
    "prospects", "company_profiles", "company_profile_versions",
    "company_profile_facts", "conversations", "messages", "inbox_messages",
    "outbox", "email_attachments", "imap_sync_state", "suppressions",
    "outreach_authorizations", "reconciliation_queue", "legacy_lead_imports",
    "legacy_outreach_events", "legacy_messages", "legacy_source_map",
    "legacy_import_runs", "audit_log", "send_policy", "outbox_attempts",
    "schema_status",
})
REQUIRED_V33_TABLES = frozenset({
    "sent_notifications",
})
REQUIRED_V34_TABLES = frozenset({
    "decision_maker_evidence",
    "draft_authorizations",
    "prospect_scores",
})
REQUIRED_V31_INDEXES = frozenset({
    "uq_inbox_messages_imap_uid", "uq_messages_provider_uid",
    "uq_messages_provider_id", "idx_inbox_messages_mailbox_message_id",
    "idx_contact_addresses_normalized",
    "idx_legacy_leads_email", "idx_legacy_outreach_email",
    "uq_outbox_campaign_step",
})
REQUIRED_V33_INDEXES = frozenset({
    "idx_sent_notifications_event_ref", "idx_sent_notifications_sent_at",
})
REQUIRED_V34_INDEXES = frozenset({
    "idx_dm_evidence_contact", "idx_dm_evidence_source",
    "idx_draft_auth_prospect", "idx_draft_auth_company", "idx_draft_auth_dm",
    "idx_prospect_scores_total",
})
REQUIRED_V31_CONSTRAINTS = frozenset({
    "ck_company_profile_facts_verified_evidence",
    "ck_outreach_authorizations_verified_evidence",
    "ck_suppressions_valid",
})
REQUIRED_V32_CONSTRAINTS = frozenset({"ck_company_profile_fact_explicit"})
REQUIRED_V34_CONSTRAINTS = frozenset({
    "ck_contacts_decision_maker_role",
    "ck_contacts_verification_state",
    "ck_contacts_is_decision_maker",
    "ck_contacts_is_influencer",
    "ck_contacts_is_primary",
    "ck_contacts_confidence",
    "ck_decision_maker_evidence_source_type",
    "ck_decision_maker_evidence_confidence",
    "ck_draft_authorizations_level",
})
REQUIRED_V35_CONSTRAINTS = frozenset({
    "ck_observations_classification",
    "ck_observations_source_type",
})
REQUIRED_V36_INDEXES = frozenset({"uq_contacts_company_dm"})
REQUIRED_V36_CONSTRAINTS = frozenset()
REQUIRED_V37_TABLES = frozenset({
    "email_verification_history",
})
REQUIRED_V37_INDEXES = frozenset({
    "idx_email_verif_company", "idx_email_verif_prospect",
    "idx_email_verif_email", "idx_email_verif_state", "idx_email_verif_checked",
})
REQUIRED_V37_CONSTRAINTS = frozenset({
    "ck_email_verif_state",
    "ck_email_verif_confidence",
})
REQUIRED_V38_TABLES = frozenset()
REQUIRED_V38_INDEXES = frozenset({
    "idx_companies_environment",
    "idx_outbox_environment",
    "idx_prospect_scores_environment",
    "idx_prospects_environment",
})
REQUIRED_V38_CONSTRAINTS = frozenset({})
REQUIRED_V39_TABLES = frozenset()
REQUIRED_V39_INDEXES = frozenset({
    "idx_campaigns_environment",
    "idx_conversations_environment",
})
REQUIRED_V39_CONSTRAINTS = frozenset({})
REQUIRED_V40_TABLES = frozenset()
REQUIRED_V40_INDEXES = frozenset({
    "idx_email_verif_environment",
    "idx_outreach_auth_environment",
    "idx_outreach_email_checks_environment",
    "uq_outreach_email_checks_env",
})
REQUIRED_V40_CONSTRAINTS = frozenset({})
REQUIRED_V41_TABLES = frozenset()
REQUIRED_V41_INDEXES = frozenset({
    "uq_companies_domain_env",
    "uq_companies_external_env",
    "uq_prospects_email_env",
    "uq_prospects_linkedin_env",
})
REQUIRED_V41_CONSTRAINTS = frozenset({})
REQUIRED_V42_TABLES = frozenset({"ares_enrichments"})
REQUIRED_V42_INDEXES = frozenset({
    "idx_ares_company",
    "idx_ares_environment",
    "idx_ares_ico",
    "uq_ares_company_env",
})
REQUIRED_V42_CONSTRAINTS = frozenset({})
REQUIRED_V43_TABLES = frozenset({
    "autonomous_audit",
    "autonomous_jobs",
    "autonomous_schedule",
})
REQUIRED_V43_INDEXES = frozenset({
    "idx_autonomous_audit_environment",
    "idx_autonomous_audit_job",
    "idx_autonomous_audit_timestamp",
    "idx_autonomous_audit_worker",
    "idx_autonomous_jobs_environment",
    "idx_autonomous_jobs_idempotency",
    "idx_autonomous_jobs_status_priority",
    "idx_autonomous_jobs_worker",
    "idx_autonomous_schedule_enabled",
    "idx_autonomous_schedule_environment",
    "idx_autonomous_schedule_next_run",
})
REQUIRED_V43_CONSTRAINTS = frozenset({})
REQUIRED_V44_COLUMNS = frozenset({("knowledge_entries", "claim_classification")})
REQUIRED_V44_INDEXES = frozenset({"idx_knowledge_entries_classification"})
REQUIRED_V44_CONSTRAINTS = frozenset({
    "ck_knowledge_entries_claim_classification",
})
REQUIRED_V45_TABLES = frozenset({
    "worker_registry", "runtime_state", "circuit_breakers", "homeostasis_events",
})
REQUIRED_V45_INDEXES = frozenset({
    "idx_worker_registry_env_status", "idx_worker_registry_heartbeat",
    "idx_runtime_state_env", "idx_circuit_breakers_env_state",
    "idx_homeostasis_env_time", "idx_homeostasis_type_severity",
})
REQUIRED_V46_COLUMNS = frozenset({("ai_budget_config", "environment")})
REQUIRED_V46_INDEXES = frozenset({"uq_ai_budget_config_env"})
REQUIRED_V47_TABLES = frozenset({
    "outreach_contacts",
    "outreach_messages",
    "outreach_events",
    "outreach_suppressions",
    "outreach_followups",
    "outreach_followup_draft_queue",
})
REQUIRED_V47_INDEXES = frozenset({
    "idx_outreach_contacts_status",
    "idx_outreach_contacts_company",
    "idx_outreach_messages_contact",
    "idx_outreach_messages_campaign",
    "idx_outreach_messages_status",
    "idx_outreach_events_contact",
    "idx_outreach_events_type",
    "idx_outreach_suppressions_email",
    "idx_outreach_followups_due",
    "idx_outreach_followups_status",
})
REQUIRED_V47_CONSTRAINTS = frozenset({
    "outreach_contacts_pkey",
    "outreach_contacts_normalized_email_key",
    "outreach_contacts_rflow_rowid_key",
    "outreach_messages_pkey",
    "outreach_messages_rflow_rowid_key",
    "outreach_messages_message_type_check",
    "outreach_messages_status_check",
    "outreach_events_pkey",
    "outreach_events_rflow_rowid_key",
    "outreach_suppressions_pkey",
    "outreach_suppressions_normalized_email_key",
    "outreach_suppressions_rflow_rowid_key",
    "outreach_followups_pkey",
    "outreach_followups_rflow_rowid_key",
    "outreach_followups_status_check",
    "outreach_followup_draft_queue_pkey",
    "outreach_followup_draft_queue_draft_id_key",
    "outreach_followup_draft_queue_rflow_rowid_key",
    "fk_outreach_messages_0",
    "fk_outreach_events_0",
    "fk_outreach_followups_0",
    "fk_outreach_followups_1",
    "fk_outreach_followup_draft_queue_0",
})
REQUIRED_V48_TABLES = frozenset({"outreach_sync_queue"})
REQUIRED_V48_COLUMNS = frozenset({
    ("outreach_sync_queue", "claim_token"),
    ("outreach_sync_queue", "claim_expires_at"),
})
REQUIRED_V48_INDEXES = frozenset({
    "idx_sync_queue_status", "idx_sync_queue_next_retry", "uq_sync_queue_event",
})
REQUIRED_V48_CONSTRAINTS = frozenset({
    "outreach_sync_queue_pkey", "outreach_sync_queue_rflow_rowid_key",
    "outreach_sync_queue_status_check",
})
REQUIRED_V49_TABLES = frozenset({"rate_limit_counters", "rate_limit_state"})
REQUIRED_V49_CONSTRAINTS = frozenset({
    "rate_limit_counters_pkey", "rate_limit_counters_rflow_rowid_key",
    "rate_limit_counters_counter_type_counter_key_date_key",
    "rate_limit_state_pkey", "rate_limit_state_rflow_rowid_key",
})
REQUIRED_V50_COLUMNS = frozenset({("autonomous_jobs", "claim_token")})
REQUIRED_V52_COLUMNS = frozenset({
    ("circuit_breakers", "probe_job_id"),
    ("circuit_breakers", "probe_claim_token"),
})


class PostgresSchemaError(RuntimeError):
    """The managed PostgreSQL schema is missing, unready, or out of date."""


class _HybridRow(dict):
    def __init__(self, names, values):
        super().__init__(zip(names, values))
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)

    def __iter__(self):
        return iter(self._values)


def _hybrid_row_factory(cursor):
    names = tuple(column.name for column in cursor.description or ())

    def make_row(values):
        return _HybridRow(names, values)

    return make_row


def _rewrite_outreach_lease_sql(statement: str) -> str:
    timestamp_format = r"'%Y-%m-%dT%H:%M:%fZ'"
    statement = re.sub(
        rf"\bstrftime\s*\(\s*{timestamp_format}\s*,\s*min\s*\(\s*"
        r"julianday\s*\(\s*'now'\s*,\s*(\?)\s*\)\s*,\s*"
        r"julianday\s*\(\s*claimed_at\s*,\s*(\?)\s*\)\s*\)\s*\)",
        "date_trunc('milliseconds', timezone('UTC', LEAST("
        "now() + (\\1)::interval, "
        "(claimed_at AT TIME ZONE 'UTC') + (\\2)::interval)))",
        statement,
        flags=re.IGNORECASE,
    )
    statement = re.sub(
        rf"\bstrftime\s*\(\s*{timestamp_format}\s*,\s*'now'\s*,\s*(\?)\s*\)",
        "date_trunc('milliseconds', timezone('UTC', "
        "now() + (\\1)::interval))",
        statement,
        flags=re.IGNORECASE,
    )
    statement = re.sub(
        rf"\bstrftime\s*\(\s*{timestamp_format}\s*,\s*'now'\s*\)",
        "date_trunc('milliseconds', timezone('UTC', now()))",
        statement,
        flags=re.IGNORECASE,
    )
    statement = re.sub(
        r"\bjulianday\s*\(\s*'now'\s*,\s*(\?)\s*\)",
        "EXTRACT(EPOCH FROM (now() + (\\1)::interval))",
        statement,
        flags=re.IGNORECASE,
    )
    statement = re.sub(
        r"\bjulianday\s*\(\s*claimed_at\s*,\s*(\?)\s*\)",
        "EXTRACT(EPOCH FROM ((claimed_at AT TIME ZONE 'UTC') + "
        "(\\1)::interval))",
        statement,
        flags=re.IGNORECASE,
    )
    statement = re.sub(
        r"\bjulianday\s*\(\s*((?:[A-Za-z_][A-Za-z0-9_]*\.)?)"
        r"claim_expires_at\s*\)",
        r"EXTRACT(EPOCH FROM ((\1claim_expires_at) AT TIME ZONE 'UTC'))",
        statement,
        flags=re.IGNORECASE,
    )
    statement = re.sub(
        r"\bdue_at\s*<=\s*(\?)",
        r"due_at <= (\1::timestamptz AT TIME ZONE 'UTC')",
        statement,
        flags=re.IGNORECASE,
    )
    return statement


def rewrite_sql(sql: str) -> str:
    """Translate the SQLite SQL subset used by rFlow to PostgreSQL."""
    statement = sql.strip()
    if re.fullmatch(r"BEGIN\s+IMMEDIATE", statement, re.IGNORECASE):
        return "BEGIN"
    if re.fullmatch(r"PRAGMA\s+query_only\s*=\s*ON", statement, re.IGNORECASE):
        return "SET TRANSACTION READ ONLY"
    if re.match(r"PRAGMA\b", statement, re.IGNORECASE):
        raise ValueError("SQLite PRAGMA statements are not supported by PostgreSQL.")
    statement = re.sub(
        r"\bjson_each\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\)\s+([A-Za-z_][A-Za-z0-9_]*)",
        r"jsonb_array_elements_text(\1::jsonb) AS \2(value)",
        statement,
        flags=re.IGNORECASE,
    )
    statement = re.sub(
        r"\binstr\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*,\s*('[^']*')\s*\)",
        r"strpos(\1, \2)",
        statement,
        flags=re.IGNORECASE,
    )
    statement = _rewrite_outreach_lease_sql(statement)
    statement = re.sub(
        r"\bdatetime\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\)"
        r"\s*>\s*datetime\s*\(\s*'now'\s*\)",
        r"datetime(\1) > to_char(timezone('UTC', now()), 'YYYY-MM-DD HH24:MI:SS')",
        statement,
        flags=re.IGNORECASE,
    )
    # Outreach ledger SQLite -> Postgres function translations
    statement = re.sub(r"\bdatetime\s*\(\s*'now'\s*\)", "CURRENT_TIMESTAMP", statement, flags=re.IGNORECASE)
    statement = re.sub(r"\bjulianday\s*\(\s*'now'\s*\)", "EXTRACT(EPOCH FROM now())", statement, flags=re.IGNORECASE)
    statement = re.sub(r"\bjulianday\s*\(([^)]+)\)", r"(EXTRACT(EPOCH FROM \1::timestamptz))", statement, flags=re.IGNORECASE)
    statement = re.sub(r"\bstrftime\s*\(\s*'%Y-%m-%dT%H:%M:%fZ'\s*,\s*'now'\s*\)", "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')", statement, flags=re.IGNORECASE)

    statement = re.sub(
        r"\bdatetime\s*\(\s*'now'\s*,\s*'start of month'\s*\)",
        "to_char(date_trunc('month', CURRENT_TIMESTAMP) AT TIME ZONE 'UTC', "
        "'YYYY-MM-DD HH24:MI:SS')",
        statement,
        flags=re.IGNORECASE,
    )

    ignore_conflicts = bool(re.match(r"INSERT\s+OR\s+IGNORE\s+INTO\b", statement, re.IGNORECASE))
    if re.match(r"INSERT\s+OR\s+REPLACE\s+INTO\b", statement, re.IGNORECASE):
        raise ValueError("Use an explicit ON CONFLICT clause instead of INSERT OR REPLACE.")
    if ignore_conflicts:
        statement = re.sub(
            r"^INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", statement, count=1, flags=re.IGNORECASE
        )

    out: list[str] = []
    quote = ""
    index = 0
    while index < len(statement):
        char = statement[index]
        if quote:
            out.append(char)
            if char == quote:
                if index + 1 < len(statement) and statement[index + 1] == quote:
                    out.append(statement[index + 1])
                    index += 2
                    continue
                quote = ""
            elif char == "\\" and quote == "'" and index + 1 < len(statement):
                out.append(statement[index + 1])
                index += 2
                continue
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            out.append(char)
            index += 1
            continue
        if char == "-" and statement[index:index + 2] == "--":
            end = statement.find("\n", index)
            if end < 0:
                out.append(" ")
                break
            out.append("\n")
            index = end + 1
            continue
        if char == "/" and statement[index:index + 2] == "/*":
            end = statement.find("*/", index + 2)
            if end < 0:
                raise ValueError("Unterminated SQL block comment.")
            out.append(" ")
            index = end + 2
            continue
        if char == "?":
            out.append("%s")
            index += 1
            continue
        if char.isalpha() or char == "_":
            end = index + 1
            while end < len(statement) and (statement[end].isalnum() or statement[end] == "_"):
                end += 1
            word = statement[index:end]
            out.append("rflow_rowid" if word.lower() == "rowid" else word)
            index = end
            continue
        out.append(char)
        index += 1

    translated = "".join(out).rstrip().rstrip(";")
    if ignore_conflicts and not re.search(r"\bON\s+CONFLICT\b", translated, re.IGNORECASE):
        translated += " ON CONFLICT DO NOTHING"
    return translated


class _AsyncCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    @property
    def rowcount(self):
        return self._cursor.rowcount

    async def fetchone(self):
        return await self._cursor.fetchone()

    async def fetchall(self):
        return await self._cursor.fetchall()

    async def close(self):
        await self._cursor.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()


class _Execute:
    """An operation usable as either ``await db.execute`` or ``async with``."""

    def __init__(self, connection, sql, params, many=False):
        self.connection = connection
        self.sql = rewrite_sql(sql)
        self.params = params
        self.many = many
        self.cursor = None

    async def _run(self):
        import psycopg

        try:
            if self.many:
                cursor = self.connection._connection.cursor()
                await cursor.executemany(self.sql, self.params)
            else:
                cursor = await self.connection._connection.execute(self.sql, self.params)
        except psycopg.IntegrityError as exc:
            raise IntegrityError("PostgreSQL constraint violation") from exc
        self.cursor = _AsyncCursor(cursor)
        return self.cursor

    def __await__(self):
        return self._run().__await__()

    async def __aenter__(self):
        return await self._run()

    async def __aexit__(self, exc_type, exc, tb):
        if self.cursor is not None:
            await self.cursor.close()


class _PostgresConnection:
    def __init__(self, connection, lease):
        self._connection = connection
        self._lease = lease
        self.row_factory = None

    def execute(self, sql, parameters=()):
        return _Execute(self, sql, parameters or ())

    def executemany(self, sql, seq_of_parameters):
        return _Execute(self, sql, seq_of_parameters, many=True)

    async def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                await self.execute(statement)

    async def commit(self):
        await self._connection.commit()

    async def rollback(self):
        await self._connection.rollback()

    async def close(self):
        await self._lease.__aexit__(None, None, None)


class _SyncPostgresConnection:
    def __init__(self, connection):
        self._connection = connection
        self.row_factory = None

    def execute(self, sql, parameters=()):
        return self._run(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        import psycopg

        try:
            return self._connection.cursor().executemany(
                rewrite_sql(sql), seq_of_parameters
            )
        except psycopg.IntegrityError as exc:
            raise IntegrityError("PostgreSQL constraint violation") from exc

    def _run(self, sql, parameters):
        import psycopg

        try:
            return self._connection.execute(rewrite_sql(sql), parameters or ())
        except psycopg.IntegrityError as exc:
            raise IntegrityError("PostgreSQL constraint violation") from exc

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


class PostgresBackend:
    """Pooled PostgreSQL connections; this backend never creates or migrates schema."""

    def __init__(self):
        self._pools = {}
        self._locks = {}

    async def _pool(self, dsn: str, timeout: float):
        try:
            from psycopg_pool import AsyncConnectionPool
        except ImportError as exc:
            raise RuntimeError(
                "PostgreSQL support requires the psycopg package installed with rFlow."
            ) from exc

        loop_id = id(asyncio.get_running_loop())
        key = (loop_id, hashlib.sha256(dsn.encode()).hexdigest())
        lock = self._locks.setdefault(loop_id, asyncio.Lock())
        async with lock:
            pool = self._pools.get(key)
            if pool is None:
                pool = AsyncConnectionPool(
                    conninfo=dsn,
                    min_size=1,
                    max_size=10,
                    timeout=timeout or BUSY_TIMEOUT_SECONDS,
                    kwargs={
                        "connect_timeout": max(1, int(timeout)),
                        "row_factory": _hybrid_row_factory,
                        "options": f"-c search_path={POSTGRES_SCHEMA},public",
                    },
                    open=False,
                    name="rflow-postgres",
                )
                await pool.open(wait=True)
                self._pools[key] = pool
        return pool

    async def connect(self, name: str, *, timeout: float):
        pool = await self._pool(name, timeout)
        lease = pool.connection(timeout=timeout)
        connection = await lease.__aenter__()
        return _PostgresConnection(connection, lease)

    def connect_sync(self, name: str, *, timeout: float):
        import psycopg

        connection = psycopg.connect(
            name,
            connect_timeout=max(1, int(timeout)),
            row_factory=_hybrid_row_factory,
            options=f"-c search_path={POSTGRES_SCHEMA},public",
        )
        return _SyncPostgresConnection(connection)

    async def check_schema(self, name: str) -> None:
        import psycopg

        try:
            async with _temporary_connection(self, name) as db:
                row = await (await db.execute(
                    "SELECT version, historical_imported "
                    "FROM schema_status WHERE singleton = TRUE"
                )).fetchone()
                migration_rows = await (await db.execute(
                    """SELECT migration_id,source_version,checksum
                       FROM schema_migrations"""
                )).fetchall()
                role = await (await db.execute(
                    """SELECT current_user, r.rolsuper, r.rolbypassrls,
                              pg_has_role(current_user,'rflow_owner','MEMBER'),
                              pg_has_role(current_user,'rflow_migrator','MEMBER'),
                              r.rolcreatedb,r.rolcreaterole,r.rolreplication,
                              r.rolinherit,r.rolcanlogin
                       FROM pg_roles r WHERE r.rolname=current_user"""
                )).fetchone()
                relations = await (await db.execute(
                    """SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity,
                              c.relowner=(SELECT oid FROM pg_roles
                                          WHERE rolname=current_user)
                       FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname=? AND c.relkind='r'""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                evidence_columns = await (await db.execute(
                    """SELECT column_name FROM information_schema.columns
                       WHERE table_schema=? AND table_name='company_profile_facts'""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                schema_columns = await (await db.execute(
                    """SELECT table_name,column_name
                       FROM information_schema.columns WHERE table_schema=?""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                policies = await (await db.execute(
                    """SELECT count(*),
                              count(*) FILTER (WHERE policyname='rflow_app_access'
                                AND 'rflow_app'=ANY(roles) AND cmd='ALL'
                                AND qual='true' AND with_check='true')
                       FROM pg_policies
                       WHERE schemaname=?
                         AND ('rflow_app'=ANY(roles) OR 'public'=ANY(roles))""",
                    (POSTGRES_SCHEMA,),
                )).fetchone()
                indexes = await (await db.execute(
                    """SELECT indexname FROM pg_indexes WHERE schemaname=?""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                constraints = await (await db.execute(
                    """SELECT conname FROM pg_constraint c
                       JOIN pg_namespace n ON n.oid=c.connamespace
                       WHERE n.nspname=? AND c.convalidated""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                runtime_primary_keys = await (await db.execute(
                    """SELECT t.relname, pg_get_constraintdef(c.oid)
                       FROM pg_constraint c
                       JOIN pg_class t ON t.oid=c.conrelid
                       JOIN pg_namespace n ON n.oid=c.connamespace
                       WHERE n.nspname=? AND c.contype='p'
                         AND t.relname IN ('worker_registry','circuit_breakers')""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                table_privileges = await (await db.execute(
                    """SELECT c.relname,
                              has_table_privilege(current_user,c.oid,'SELECT'),
                              has_table_privilege(current_user,c.oid,'INSERT'),
                              has_table_privilege(current_user,c.oid,'UPDATE'),
                              has_table_privilege(current_user,c.oid,'DELETE'),
                              has_table_privilege(current_user,c.oid,'TRUNCATE'),
                              has_table_privilege(current_user,c.oid,'REFERENCES'),
                              has_table_privilege(current_user,c.oid,'TRIGGER')
                       FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname=? AND c.relkind='r'""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                sequence_privileges = await (await db.execute(
                    """SELECT c.relname,
                              has_sequence_privilege(current_user,c.oid,'USAGE'),
                              has_sequence_privilege(current_user,c.oid,'SELECT'),
                              has_sequence_privilege(current_user,c.oid,'UPDATE')
                       FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname=? AND c.relkind='S'""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                function_privileges = await (await db.execute(
                    """SELECT p.proname,pg_get_function_identity_arguments(p.oid),
                              has_function_privilege(current_user,p.oid,'EXECUTE')
                       FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                       WHERE n.nspname=? AND p.prokind='f'""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                authorizer_function_privileges = await (await db.execute(
                    """SELECT p.proname,pg_get_function_identity_arguments(p.oid),
                              has_function_privilege('rflow_authorizer',p.oid,'EXECUTE')
                       FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                       WHERE n.nspname=? AND p.prokind='f'""",
                    (POSTGRES_SCHEMA,),
                )).fetchall()
                column_privileges = await (await db.execute(
                    """SELECT count(*) FROM pg_attribute a
                       JOIN pg_class c ON c.oid=a.attrelid
                       JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname=? AND a.attnum>0 AND NOT a.attisdropped
                         AND a.attacl IS NOT NULL""",
                    (POSTGRES_SCHEMA,),
                )).fetchone()
                authorization_security = await (await db.execute(
                    """SELECT
                         has_table_privilege(current_user,'rflow.suppressions','UPDATE'),
                         has_table_privilege(current_user,'rflow.suppressions','DELETE'),
                         has_table_privilege(current_user,
                           'rflow.outreach_authorizations','INSERT'),
                         has_table_privilege(current_user,
                           'rflow.outreach_authorizations','UPDATE'),
                         has_table_privilege(current_user,
                           'rflow.outreach_authorizations','DELETE'),
                         has_function_privilege(current_user,
                           'rflow.record_outreach_authorization(jsonb)','EXECUTE'),
                         COALESCE((SELECT p.prosecdef AND
                           pg_get_userbyid(p.proowner)='rflow_owner'
                           FROM pg_proc p
                           WHERE p.oid=to_regprocedure(
                             'rflow.record_outreach_authorization(jsonb)')),
                           FALSE),
                         has_schema_privilege(current_user,'rflow','CREATE'),
                         EXISTS (SELECT 1 FROM pg_auth_members
                           WHERE member=(SELECT oid FROM pg_roles
                                         WHERE rolname=current_user))"""
                )).fetchone()
                authorizer_security = await (await db.execute(
                    """SELECT r.rolcanlogin,r.rolsuper,r.rolbypassrls,
                              r.rolcreatedb,r.rolcreaterole,r.rolreplication,
                              r.rolinherit,
                              has_function_privilege('rflow_authorizer',
                                'rflow.record_outreach_authorization(jsonb)','EXECUTE'),
                              has_schema_privilege('rflow_authorizer','rflow','USAGE'),
                              has_schema_privilege('rflow_authorizer','rflow','CREATE'),
                              EXISTS (SELECT 1 FROM pg_auth_members
                                WHERE member=r.oid),
                              (SELECT count(*) FROM pg_class c
                               JOIN pg_namespace n ON n.oid=c.relnamespace
                               WHERE n.nspname='rflow' AND c.relkind='r'
                                 AND (has_table_privilege('rflow_authorizer',c.oid,'SELECT')
                                   OR has_table_privilege('rflow_authorizer',c.oid,'INSERT')
                                   OR has_table_privilege('rflow_authorizer',c.oid,'UPDATE')
                                   OR has_table_privilege('rflow_authorizer',c.oid,'DELETE'))),
                              (SELECT count(*) FROM pg_class c
                               JOIN pg_namespace n ON n.oid=c.relnamespace
                               WHERE n.nspname='rflow' AND c.relkind='S'
                                 AND (has_sequence_privilege('rflow_authorizer',c.oid,'USAGE')
                                   OR has_sequence_privilege('rflow_authorizer',c.oid,'SELECT')
                                   OR has_sequence_privilege('rflow_authorizer',c.oid,'UPDATE')))
                       FROM pg_roles r WHERE r.rolname='rflow_authorizer'"""
                )).fetchone()
                public_access = await (await db.execute(
                    """SELECT has_table_privilege(current_user,'public.leads','SELECT'),
                              has_table_privilege(current_user,
                                'public.historical_outreach','SELECT'),
                              has_table_privilege(current_user,
                                'public.outreach_messages','SELECT'),
                              has_table_privilege(current_user,'public.action_tokens','SELECT'),
                              has_table_privilege(current_user,'rflow.audit_log','UPDATE'),
                              has_table_privilege(current_user,'rflow.audit_log','DELETE'),
                              has_table_privilege(current_user,'rflow.companies','DELETE')"""
                )).fetchone()
                import_function = await (await db.execute(
                    """SELECT to_regprocedure('rflow.validate_legacy_import()') IS NULL,
                              has_function_privilege(
                                current_user,'rflow.validate_legacy_import()','EXECUTE'),
                              has_function_privilege(
                                'rflow_migrator','rflow.validate_legacy_import()','EXECUTE')"""
                )).fetchone()
                imported = await (await db.execute(
                    """SELECT counts_json FROM legacy_import_runs
                       WHERE status='validated' ORDER BY completed_at DESC LIMIT 1"""
                )).fetchone()
                counts = await (await db.execute(
                    """SELECT
                         (SELECT count(*) FROM legacy_lead_imports),
                         (SELECT count(*) FROM legacy_outreach_events),
                         (SELECT count(*) FROM legacy_messages),
                         (SELECT count(*) FROM reconciliation_queue
                          WHERE source_table='outreach_messages'
                            AND reason_code='draft_with_sent_at')"""
                )).fetchone()
                send_policy = await (await db.execute(
                    """SELECT sending_enabled,pause_all,manual_approval_required
                       FROM send_policy WHERE id=1"""
                )).fetchone()
        except psycopg.Error:
            raise PostgresSchemaError(
                "PostgreSQL R FLOW schema or runtime security contract is unavailable."
            ) from None
        if not row:
            raise PostgresSchemaError("PostgreSQL schema status is missing.")
        from rflow.postgres_migrations import (
            PostgresMigrationError,
            validate_current_migration_history,
        )
        try:
            validate_current_migration_history(
                [(item[0], int(item[1]), item[2]) for item in migration_rows],
                int(row["version"]),
            )
        except PostgresMigrationError:
            raise PostgresSchemaError(
                "PostgreSQL migration checksums are missing, incomplete, or invalid."
            ) from None
        if row["version"] != EXPECTED_SCHEMA_VERSION:
            raise PostgresSchemaError(
                f"PostgreSQL schema version {row['version']} does not match required "
                f"version {EXPECTED_SCHEMA_VERSION}."
            )
        if not row["historical_imported"]:
            raise PostgresSchemaError(
                "Historical Supabase data has not been validated and marked imported."
            )
        if (not role or role[0] != "rflow_app" or role[1] or role[2]
                or role[3] or role[4] or role[5] or role[6] or role[7]
                or role[8] or not role[9]):
            raise PostgresSchemaError(
                "Database connection must use the non-privileged rflow_app role."
            )
        relation_map = {
            item[0]: (item[1], item[2], item[3]) for item in relations
        }
        missing_tables = REQUIRED_V31_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL R FLOW tables are missing.")
        missing_tables = REQUIRED_V33_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v33 tables are missing.")
        missing_tables = REQUIRED_V34_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v34 tables are missing.")
        missing_tables = REQUIRED_V37_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v37 tables are missing.")
        missing_tables = REQUIRED_V38_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v38 tables are missing.")
        missing_tables = REQUIRED_V39_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v39 tables are missing.")
        missing_tables = REQUIRED_V40_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v40 tables are missing.")
        missing_tables = REQUIRED_V41_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v41 tables are missing.")
        missing_tables = REQUIRED_V42_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v42 tables are missing.")
        missing_tables = REQUIRED_V43_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v43 tables are missing.")
        missing_tables = REQUIRED_V45_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v45 tables are missing.")
        missing_tables = REQUIRED_V47_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL v47 tables are missing.")
        if REQUIRED_V48_TABLES - relation_map.keys():
            raise PostgresSchemaError("Required PostgreSQL v48 tables are missing.")
        if REQUIRED_V49_TABLES - relation_map.keys():
            raise PostgresSchemaError("Required PostgreSQL v49 tables are missing.")
        if REQUIRED_V32_EVIDENCE_COLUMNS - {
            item[0] for item in evidence_columns
        }:
            raise PostgresSchemaError(
                "Structured company evidence columns are missing from PostgreSQL."
            )
        available_columns = {(item[0], item[1]) for item in schema_columns}
        if REQUIRED_V44_COLUMNS - available_columns:
            raise PostgresSchemaError("Required PostgreSQL v44 columns are missing.")
        if REQUIRED_V46_COLUMNS - available_columns:
            raise PostgresSchemaError("Required PostgreSQL v46 columns are missing.")
        if REQUIRED_V48_COLUMNS - available_columns:
            raise PostgresSchemaError("Required PostgreSQL v48 columns are missing.")
        if REQUIRED_V50_COLUMNS - available_columns:
            raise PostgresSchemaError("Required PostgreSQL v50 columns are missing.")
        if REQUIRED_V52_COLUMNS - available_columns:
            raise PostgresSchemaError("Required PostgreSQL v52 columns are missing.")
        if {item[0]: item[1] for item in runtime_primary_keys} != {
            "worker_registry": "PRIMARY KEY (id, environment)",
            "circuit_breakers": "PRIMARY KEY (id, environment)",
        }:
            raise PostgresSchemaError("PostgreSQL runtime identities are not environment-scoped.")
        if any(not item[0] or not item[1] or item[2] for item in relation_map.values()):
            raise PostgresSchemaError(
                "Every R FLOW table must enforce RLS and must not be owned by rflow_app."
            )
        if not policies or policies[0] != len(relation_map):
            raise PostgresSchemaError("RLS policies are incomplete for the runtime role.")
        if policies[1] != len(relation_map):
            raise PostgresSchemaError("RLS policy definitions are unsafe for the runtime role.")
        index_names = {item[0] for item in indexes}
        if REQUIRED_V31_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL uniqueness/dedup indexes are missing.")
        if REQUIRED_V33_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v33 indexes are missing.")
        if REQUIRED_V34_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v34 indexes are missing.")
        if REQUIRED_V36_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v36 indexes are missing.")
        if REQUIRED_V37_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v37 indexes are missing.")
        if REQUIRED_V38_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v38 indexes are missing.")
        if REQUIRED_V39_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v39 indexes are missing.")
        if REQUIRED_V40_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v40 indexes are missing.")
        if REQUIRED_V41_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v41 indexes are missing.")
        if REQUIRED_V42_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v42 indexes are missing.")
        if REQUIRED_V43_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v43 indexes are missing.")
        if REQUIRED_V44_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v44 indexes are missing.")
        if REQUIRED_V45_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v45 indexes are missing.")
        if REQUIRED_V46_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v46 indexes are missing.")
        if REQUIRED_V47_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v47 indexes are missing.")
        if REQUIRED_V48_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL v48 indexes are missing.")
        constraint_names = {item[0] for item in constraints}
        if (REQUIRED_V31_CONSTRAINTS | REQUIRED_V32_CONSTRAINTS) - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL integrity constraints are missing.")
        if REQUIRED_V34_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v34 constraints are missing.")
        if REQUIRED_V35_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v35 constraints are missing.")
        if REQUIRED_V36_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v36 constraints are missing.")
        if REQUIRED_V37_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v37 constraints are missing.")
        if REQUIRED_V38_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v38 constraints are missing.")
        if REQUIRED_V39_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v39 constraints are missing.")
        if REQUIRED_V40_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v40 constraints are missing.")
        if REQUIRED_V41_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v41 constraints are missing.")
        if REQUIRED_V42_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v42 constraints are missing.")
        if REQUIRED_V43_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v43 constraints are missing.")
        if REQUIRED_V44_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v44 constraints are missing.")
        if REQUIRED_V47_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v47 constraints are missing.")
        if REQUIRED_V48_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v48 constraints are missing.")
        if REQUIRED_V49_CONSTRAINTS - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL v49 constraints are missing.")
        auth_privileges = tuple(authorization_security) if authorization_security else ()
        if (len(auth_privileges) != 9 or any(auth_privileges[:5])
                or auth_privileges[5] or not auth_privileges[6]
                or auth_privileges[7] or auth_privileges[8]):
            raise PostgresSchemaError(
                "Runtime authorization, suppression, or schema privileges are unsafe."
            )
        authorizer_privileges = tuple(authorizer_security) if authorizer_security else ()
        if (len(authorizer_privileges) != 13
                or not authorizer_privileges[0]
                or any(authorizer_privileges[1:7])
                or not authorizer_privileges[7]
                or not authorizer_privileges[8]
                or authorizer_privileges[9]
                or authorizer_privileges[10]
                or authorizer_privileges[11]
                or authorizer_privileges[12]):
            raise PostgresSchemaError(
                "The dedicated authorization role is missing or over-privileged."
            )
        privileges = tuple(public_access) if public_access else ()
        if not privileges or any(privileges[:4]) or any(privileges[4:]):
            raise PostgresSchemaError(
                "Runtime role has forbidden privileges on public or append-only data."
            )
        read_only_tables = {
            "schema_status", "schema_migrations", "legacy_import_runs", "legacy_lead_imports",
            "legacy_outreach_events", "legacy_messages", "legacy_source_map",
            "send_policy", "outreach_authorizations",
        }
        append_only_tables = {
            "audit_log", "company_profile_versions", "company_profile_facts",
            "outbox_revisions",
            "messages", "suppressions", "email_verification_history",
            "outreach_events", "outreach_suppressions",
            "autonomous_audit", "sent_notifications", "decision_maker_evidence",
            "draft_authorizations", "knowledge_review_history",
        }
        delete_only_tables = {"outreach_followup_draft_queue"}
        table_privilege_map = {}
        for item in table_privileges:
            table, select, insert, update, delete, truncate, references, trigger = item
            expected = (
                True,
                table not in read_only_tables,
                table not in read_only_tables
                and table not in append_only_tables
                and table not in delete_only_tables,
                table in {"settings", "knowledge_entries"} or table in delete_only_tables,
                False, False, False,
            )
            table_privilege_map[table] = (
                bool(select), bool(insert), bool(update), bool(delete),
                bool(truncate), bool(references), bool(trigger),
            )
            if table_privilege_map[table] != expected:
                raise PostgresSchemaError(
                    f"Runtime table privileges are unsafe for {table}."
                )
        if set(table_privilege_map) != set(relation_map):
            raise PostgresSchemaError("Runtime table privilege coverage is incomplete.")
        actual_sequences = {
            name: tuple(bool(value) for value in privileges)
            for name, *privileges in sequence_privileges
        }
        if (actual_sequences.get("outreach_authorizations_id_seq")
                != (True, True, False)
                or any(
                    any(privileges)
                    for name, privileges in actual_sequences.items()
                    if name != "outreach_authorizations_id_seq"
                )):
            raise PostgresSchemaError("Runtime sequence privileges are unsafe.")
        expected_functions = {
            ("json_valid", "value text"): True,
            ("json_extract", "value text, path text"): True,
            ("datetime", "value text"): True,
            ("datetime", "value text, modifier text"): True,
            ("date", "value text"): True,
            ("date", "value text, modifier text"): True,
            ("julianday", "value text"): True,
            ("reject_unknown_signal_code", ""): False,
            ("protect_outreach_policy", ""): False,
            ("record_outreach_authorization", "payload jsonb"): False,
            ("reject_immutable_row_mutation", ""): False,
            ("reject_suppression_mutation", ""): False,
            ("validate_legacy_import", ""): False,
        }
        actual_functions = {
            (name, arguments): bool(can_execute)
            for name, arguments, can_execute in function_privileges
        }
        if actual_functions != expected_functions:
            raise PostgresSchemaError("Runtime function privileges are unsafe.")
        authorizer_functions = {
            (name, arguments): bool(can_execute)
            for name, arguments, can_execute in authorizer_function_privileges
        }
        expected_authorizer_functions = {
            name: name == ("record_outreach_authorization", "payload jsonb")
            for name in actual_functions
        }
        if authorizer_functions != expected_authorizer_functions:
            raise PostgresSchemaError(
                "The dedicated authorization role has unexpected function privileges."
            )
        if not column_privileges or column_privileges[0] != 0:
            raise PostgresSchemaError("Runtime role has unexpected column-level privileges.")
        if (not import_function or import_function[0] or import_function[1]
                or not import_function[2]):
            raise PostgresSchemaError(
                "The isolated legacy-import validation function is missing or misprivileged."
            )
        if not imported:
            raise PostgresSchemaError("A validated legacy import run is required.")
        if (not send_policy or send_policy[0] or not send_policy[2]):
            raise PostgresSchemaError(
                "Sending must remain disabled and manual approval must be required."
            )
        try:
            imported_counts = json.loads(imported[0])
        except (TypeError, ValueError) as exc:
            raise PostgresSchemaError("Validated legacy import counts are invalid.") from exc
        if imported_counts != {
            "historical_outreach": 330, "leads": 87, "outreach_messages": 130,
        } or tuple(counts) != (87, 330, 130, 30):
            raise PostgresSchemaError(
                "Legacy import counts or ambiguous-message reconciliation do not match."
            )

    def exists(self, name: str) -> bool:
        return bool(name.strip())


class _temporary_connection:
    def __init__(self, backend, name):
        self.backend = backend
        self.name = name
        self.connection = None

    async def __aenter__(self):
        self.connection = await self.backend.connect(
            self.name, timeout=BUSY_TIMEOUT_SECONDS
        )
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        if self.connection is not None:
            await self.connection.close()
