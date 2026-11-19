"""PostgreSQL storage adapter for the production Supabase database."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re

from sellbird.storage import BUSY_TIMEOUT_SECONDS, IntegrityError

POSTGRES_SCHEMA = "rflow"
EXPECTED_SCHEMA_VERSION = 32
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
REQUIRED_V31_INDEXES = frozenset({
    "uq_inbox_messages_imap_uid", "uq_messages_provider_uid",
    "uq_messages_provider_id", "idx_inbox_messages_mailbox_message_id",
    "idx_contact_addresses_normalized",
    "idx_legacy_leads_email", "idx_legacy_outreach_email",
    "uq_outbox_campaign_step",
})
REQUIRED_V31_CONSTRAINTS = frozenset({
    "ck_company_profile_facts_verified_evidence",
    "ck_outreach_authorizations_verified_evidence",
    "ck_suppressions_valid",
})
REQUIRED_V32_CONSTRAINTS = frozenset({"ck_company_profile_fact_explicit"})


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


def rewrite_sql(sql: str) -> str:
    """Translate the SQLite SQL subset used by Sellbird to PostgreSQL."""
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
                "PostgreSQL support requires the psycopg package installed with Sellbird."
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
                    name="sellbird-postgres",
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
                policies = await (await db.execute(
                    """SELECT count(*),
                              count(*) FILTER (WHERE policyname='rflow_app_access'
                                AND 'sellbird_app'=ANY(roles) AND cmd='ALL'
                                AND qual='true' AND with_check='true')
                       FROM pg_policies
                       WHERE schemaname=?
                         AND ('sellbird_app'=ANY(roles) OR 'public'=ANY(roles))""",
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
        if row["version"] != EXPECTED_SCHEMA_VERSION:
            raise PostgresSchemaError(
                f"PostgreSQL schema version {row['version']} does not match required "
                f"version {EXPECTED_SCHEMA_VERSION}."
            )
        if not row["historical_imported"]:
            raise PostgresSchemaError(
                "Historical Supabase data has not been validated and marked imported."
            )
        if (not role or role[0] != "sellbird_app" or role[1] or role[2]
                or role[3] or role[4] or role[5] or role[6] or role[7]
                or role[8] or not role[9]):
            raise PostgresSchemaError(
                "Database connection must use the non-privileged sellbird_app role."
            )
        relation_map = {
            item[0]: (item[1], item[2], item[3]) for item in relations
        }
        missing_tables = REQUIRED_V31_TABLES - relation_map.keys()
        if missing_tables:
            raise PostgresSchemaError("Required PostgreSQL R FLOW tables are missing.")
        if REQUIRED_V32_EVIDENCE_COLUMNS - {
            item[0] for item in evidence_columns
        }:
            raise PostgresSchemaError(
                "Structured company evidence columns are missing from PostgreSQL."
            )
        if any(not item[0] or not item[1] or item[2] for item in relation_map.values()):
            raise PostgresSchemaError(
                "Every R FLOW table must enforce RLS and must not be owned by sellbird_app."
            )
        if not policies or policies[0] != len(relation_map):
            raise PostgresSchemaError("RLS policies are incomplete for the runtime role.")
        if policies[1] != len(relation_map):
            raise PostgresSchemaError("RLS policy definitions are unsafe for the runtime role.")
        index_names = {item[0] for item in indexes}
        if REQUIRED_V31_INDEXES - index_names:
            raise PostgresSchemaError("Required PostgreSQL uniqueness/dedup indexes are missing.")
        constraint_names = {item[0] for item in constraints}
        if (REQUIRED_V31_CONSTRAINTS | REQUIRED_V32_CONSTRAINTS) - constraint_names:
            raise PostgresSchemaError("Required PostgreSQL integrity constraints are missing.")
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
            "schema_status", "legacy_import_runs", "legacy_lead_imports",
            "legacy_outreach_events", "legacy_messages", "legacy_source_map",
            "send_policy", "outreach_authorizations",
        }
        append_only_tables = {
            "audit_log", "company_profile_versions", "company_profile_facts",
            "messages", "suppressions", "knowledge_review_history",
        }
        table_privilege_map = {}
        for item in table_privileges:
            table, select, insert, update, delete, truncate, references, trigger = item
            expected = (
                True,
                table not in read_only_tables,
                table not in read_only_tables and table not in append_only_tables,
                table in {"settings", "knowledge_entries"},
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
