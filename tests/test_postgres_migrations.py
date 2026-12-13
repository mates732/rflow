from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from rflow import storage
from rflow.legacy_import import import_legacy_history
from rflow.models.company import Company
from rflow.models.prospect import Prospect
from rflow.postgres_backend import PostgresBackend, REQUIRED_V47_CONSTRAINTS, rewrite_sql
from rflow.outreach_ledger import OUTREACH_LEDGER_SCHEMA_SQL, OutreachLedger
from rflow.outreach_sync import OutreachSyncQueue
from rflow.rate_limiter import RateLimiter
from rflow.autonomous_runtime import (
    AutonomousRuntime, CircuitBreakerManager, JobLeaseLost, JobStatus, MockDiscoveryHandler,
)
from rflow.email_test_mode import EmailTestError, _production_pause_active
from rflow.postgres_import import (
    PostgresImportError,
    _read_only_snapshot,
    _upgrade_snapshot_copy,
    import_sqlite_snapshot,
    import_sqlite_v46_snapshot,
)
from rflow.postgres_migrations import (
    PostgresMigrationError,
    apply_postgres_migration,
    build_baseline_migration,
    build_incremental_migration,
    validate_current_migration_history,
    validate_migration_history,
)
from rflow.postgres_schema import SCHEMA_VERSION, _sqlite_schema
from rflow.state import StateManager
from tests.test_legacy_import import synthetic_legacy_rows


def _migration_row(migration):
    return (
        migration.migration_id,
        migration.source_version,
        migration.checksum,
    )


def test_current_baseline_is_scoped_and_records_its_checksum():
    migration = build_baseline_migration()

    assert migration.source_version == SCHEMA_VERSION
    assert len(migration.checksum) == 64
    assert "CREATE TABLE rflow.schema_migrations" in migration.sql
    assert "INSERT INTO rflow.schema_migrations" in migration.sql
    assert "ALTER TABLE public." not in migration.sql
    assert "REVOKE ALL ON TABLE public." not in migration.sql
    assert "REVOKE ALL ON public." not in migration.sql
    assert "version IN (31,32,46,47,48,49,50,51,52,53)" in migration.sql


def test_migration_history_requires_the_complete_known_lineage():
    baseline = build_baseline_migration(30, include_security=False)
    v31 = build_incremental_migration(30)
    rows = [_migration_row(baseline), _migration_row(v31)]

    validate_migration_history(rows, 31)
    validate_migration_history([_migration_row(build_baseline_migration(46))], 46)
    validate_current_migration_history(
        [_migration_row(build_baseline_migration())],
        SCHEMA_VERSION,
    )

    with pytest.raises(PostgresMigrationError, match="incomplete"):
        validate_migration_history([_migration_row(baseline)], 31)
    with pytest.raises(PostgresMigrationError, match="drifted"):
        validate_migration_history([rows[0], (rows[1][0], 31, "0" * 64)], 31)
    with pytest.raises(PostgresMigrationError, match="duplicates"):
        validate_migration_history(rows + [rows[1]], 31)


def test_empty_baseline_is_distinct_and_has_no_application_seed_rows():
    migration = build_baseline_migration(include_seed_data=False)

    assert migration.migration_id == f"0001_rflow_v{SCHEMA_VERSION}_empty_initial"
    assert "CREATE TABLE rflow.schema_status" in migration.sql
    assert "INSERT INTO rflow.schema_migrations" in migration.sql
    assert 'INSERT INTO rflow."companies"' not in migration.sql
    assert 'INSERT INTO rflow."send_policy"' not in migration.sql
    with pytest.raises(ValueError, match="current schema version"):
        build_baseline_migration(30, include_seed_data=False)


def _legacy_snapshot(path, version):
    source = _sqlite_schema(version)
    try:
        source.execute("INSERT INTO companies(id,name) VALUES ('fixture','Fictional company')")
        source.execute(f"PRAGMA user_version={version}")
        source.commit()
        with sqlite3.connect(path) as snapshot:
            source.backup(snapshot)
    finally:
        source.close()


def _snapshot_contents(connection):
    tables = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )]
    return {
        table: sorted(connection.execute(f'SELECT * FROM "{table}"').fetchall(), key=repr)
        for table in tables
    }


@pytest.mark.parametrize("version", range(30, SCHEMA_VERSION))
def test_legacy_snapshot_upgrade_uses_private_copy(tmp_path, version):
    path = tmp_path / "snapshot.sqlite3"
    _legacy_snapshot(path, version)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    original, digest = _read_only_snapshot(path, require_current_version=False)
    copy = directory = None
    try:
        copy, directory, source_version = _upgrade_snapshot_copy(original)
        assert source_version == version
        assert copy.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert copy.execute("SELECT id,name FROM companies WHERE id='fixture'").fetchone() == (
            "fixture", "Fictional company",
        )
        assert copy.execute("PRAGMA foreign_key_check").fetchall() == []
        assert original.execute("PRAGMA user_version").fetchone()[0] == version
        if version >= 31:
            assert copy.execute("SELECT * FROM send_policy").fetchall() == (
                original.execute("SELECT * FROM send_policy").fetchall()
            )
        assert digest == before == hashlib.sha256(path.read_bytes()).hexdigest()
        assert Path(directory.name).stat().st_mode & 0o077 == 0
        second, second_directory, _ = _upgrade_snapshot_copy(original)
        try:
            assert _snapshot_contents(copy) == _snapshot_contents(second)
        finally:
            second.close()
            second_directory.cleanup()
    finally:
        if copy is not None:
            copy.close()
        original.close()
        if directory is not None:
            directory.cleanup()


def test_legacy_snapshot_upgrade_fails_closed_and_cleans_copy(tmp_path, monkeypatch):
    path = tmp_path / "snapshot.sqlite3"
    _legacy_snapshot(path, 46)
    with sqlite3.connect(path) as source:
        source.execute("DROP TABLE autonomous_jobs")
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    original, _ = _read_only_snapshot(path, require_current_version=False)
    monkeypatch.setattr("rflow.postgres_import.tempfile.tempdir", str(tmp_path))
    try:
        with pytest.raises(PostgresImportError, match="could not be upgraded safely"):
            _upgrade_snapshot_copy(original)
    finally:
        original.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert not list(tmp_path.glob("rflow-import-*"))


def test_legacy_snapshot_upgrade_requires_reverification_for_new_schema(tmp_path, monkeypatch):
    path = tmp_path / "snapshot.sqlite3"
    _legacy_snapshot(path, 46)
    original, _ = _read_only_snapshot(path, require_current_version=False)
    monkeypatch.setattr("rflow.postgres_import.SCHEMA_VERSION", SCHEMA_VERSION + 1)
    try:
        with pytest.raises(PostgresImportError, match="migration chain is verified"):
            _upgrade_snapshot_copy(original)
    finally:
        original.close()


@pytest.mark.parametrize("version", [29, SCHEMA_VERSION + 1])
def test_legacy_snapshot_upgrade_rejects_unsupported_versions(tmp_path, version):
    path = tmp_path / "snapshot.sqlite3"
    with sqlite3.connect(path) as snapshot:
        snapshot.execute(f"PRAGMA user_version={version}")
    original, _ = _read_only_snapshot(path, require_current_version=False)
    try:
        with pytest.raises(PostgresImportError, match="schema version 30 through"):
            _upgrade_snapshot_copy(original)
    finally:
        original.close()


def test_v30_upgrade_is_repeatable_without_inventing_a_policy_timestamp(tmp_path):
    path = tmp_path / "snapshot.sqlite3"
    _legacy_snapshot(path, 30)
    original, _ = _read_only_snapshot(path, require_current_version=False)
    upgrades = []
    try:
        for attempt in range(2):
            if attempt:
                time.sleep(1.1)
            copy, directory, _ = _upgrade_snapshot_copy(original)
            try:
                upgrades.append(_snapshot_contents(copy))
                assert copy.execute(
                    "SELECT sending_enabled,manual_approval_required,updated_at "
                    "FROM send_policy WHERE id=1"
                ).fetchone() == (0, 1, "1970-01-01 00:00:00")
            finally:
                copy.close()
                directory.cleanup()
        assert upgrades[0] == upgrades[1]
    finally:
        original.close()


def test_v30_upgrade_refuses_an_unrecognized_policy_seed(tmp_path, monkeypatch):
    path = tmp_path / "snapshot.sqlite3"
    _legacy_snapshot(path, 30)
    original, _ = _read_only_snapshot(path, require_current_version=False)
    monkeypatch.setattr("rflow.postgres_import._V31_POLICY_SEED", "changed seed")
    monkeypatch.setattr("rflow.postgres_import.tempfile.tempdir", str(tmp_path))
    try:
        with pytest.raises(PostgresImportError, match="policy seed has changed"):
            _upgrade_snapshot_copy(original)
    finally:
        original.close()
    assert not list(tmp_path.glob("rflow-import-*"))


def test_v47_outreach_ledger_migration_is_complete_and_checksummed():
    migration = build_incremental_migration(46)
    source = _sqlite_schema(47)
    try:
        expected_tables = {
            "outreach_contacts",
            "outreach_messages",
            "outreach_events",
            "outreach_suppressions",
            "outreach_followups",
            "outreach_followup_draft_queue",
        }
        expected_indexes = {
            row[0] for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND sql IS NOT NULL AND tbl_name IN "
                "('outreach_contacts','outreach_messages','outreach_events',"
                "'outreach_suppressions','outreach_followups',"
                "'outreach_followup_draft_queue')"
            )
        }
    finally:
        source.close()

    assert migration.migration_id == "0047_v46_to_v47"
    assert migration.from_version == 46
    assert migration.source_version == 47
    assert len(migration.checksum) == 64
    assert all(
        f"CREATE TABLE IF NOT EXISTS rflow.{table}" in migration.sql
        for table in expected_tables
    )
    assert all(f"CREATE INDEX IF NOT EXISTS {index}" in migration.sql
               for index in expected_indexes)
    assert "ON rflow.outreach_" in migration.sql
    assert all(f"'{constraint}'" in migration.sql
               for constraint in REQUIRED_V47_CONSTRAINTS)
    assert "version IN (31,32,46,47)" in migration.sql
    assert migration.checksum in migration.sql

    baseline = build_baseline_migration(46)
    history = [_migration_row(baseline), _migration_row(migration)]
    validate_migration_history(history, 47)
    validate_current_migration_history(history, 47)


def test_v48_sync_queue_migration_preserves_existing_history():
    migration = build_incremental_migration(47)
    assert migration.migration_id == "0048_v47_to_v48"
    assert migration.source_version == 48
    assert "CREATE TABLE IF NOT EXISTS rflow.outreach_sync_queue" in migration.sql
    for index in ("idx_sync_queue_status", "idx_sync_queue_next_retry", "uq_sync_queue_event"):
        assert index in migration.sql
    assert migration.checksum in migration.sql
    assert build_incremental_migration(46).checksum == (
        "49742c333d780556b6888369bb4a25ac8c436c978c112e94d8e84972bbe20cc9"
    )
    for baseline_version in (46, 47):
        baseline = build_baseline_migration(baseline_version)
        history = [_migration_row(baseline)] + [
            _migration_row(build_incremental_migration(version))
            for version in range(baseline_version, 48)
        ]
        validate_migration_history(history, 48)


def test_v49_rate_limit_migration_preserves_queue_history():
    migration = build_incremental_migration(48)
    assert migration.migration_id == "0049_v48_to_v49"
    assert migration.source_version == 49
    assert "CREATE TABLE IF NOT EXISTS rflow.rate_limit_counters" in migration.sql
    assert "CREATE TABLE IF NOT EXISTS rflow.rate_limit_state" in migration.sql
    assert build_incremental_migration(47).checksum == (
        "71c03a3ade70d6b5eff60fc038ed9424fb4e60fb8dc142de187647bdac0f45b4"
    )
    for version in (46, 47, 48):
        history = [_migration_row(build_baseline_migration(version))] + [
            _migration_row(build_incremental_migration(step)) for step in range(version, 49)
        ]
        validate_migration_history(history, 49)


def test_v50_runtime_claim_fencing_migration_preserves_history():
    migration = build_incremental_migration(49)
    assert migration.migration_id == "0050_v49_to_v50"
    assert migration.source_version == 50
    assert "claim_token" in migration.sql
    assert build_incremental_migration(48).checksum == (
        "b9d10c7763d0b7ecde5bd625e5a251400e6fc2db5b259b94fb7cf371cde0bf38"
    )
    for version in (46, 47, 48, 49):
        history = [_migration_row(build_baseline_migration(version))] + [
            _migration_row(build_incremental_migration(step)) for step in range(version, 50)
        ]
        validate_migration_history(history, 50)


def test_v51_runtime_environment_isolation_preserves_history():
    migration = build_incremental_migration(50)
    assert migration.migration_id == "0051_v50_to_v51"
    assert migration.source_version == 51
    assert "PRIMARY KEY (id, environment)" in migration.sql
    assert build_incremental_migration(49).checksum == (
        "af96645d41d636b5196072732e193fcec0125b2e88786d0c0b37259209fe6054"
    )
    for version in (46, 47, 48, 49, 50):
        history = [_migration_row(build_baseline_migration(version))] + [
            _migration_row(build_incremental_migration(step)) for step in range(version, 51)
        ]
        validate_current_migration_history(history, 51)


def test_v52_circuit_probe_fencing_preserves_history():
    migration = build_incremental_migration(51)
    assert migration.migration_id == "0052_v51_to_v52"
    assert migration.source_version == 52
    assert "probe_job_id" in migration.sql and "probe_claim_token" in migration.sql
    assert build_incremental_migration(50).checksum == (
        "6ad0b5dc31a2a43e663ca89bc8f7a40a73a7beda35c22b4345b328ea1b479d72"
    )
    for version in (46, 47, 48, 49, 50, 51):
        history = [_migration_row(build_baseline_migration(version))] + [
            _migration_row(build_incremental_migration(step)) for step in range(version, 52)
        ]
        validate_migration_history(history, 52)


def test_v53_inbox_environment_isolation_migration():
    migration = build_incremental_migration(52)
    assert migration.migration_id == "0053_v52_to_v53"
    assert migration.source_version == SCHEMA_VERSION == 53
    assert "inbox_messages" in migration.sql
    assert "environment" in migration.sql
    history = [_migration_row(build_baseline_migration(52)), _migration_row(migration)]
    validate_current_migration_history(history, SCHEMA_VERSION)


def test_outreach_ledger_postgres_startup_does_not_run_schema_ddl(monkeypatch):
    def unexpected_connect(_self):
        pytest.fail("PostgreSQL ledger startup must not connect to run schema DDL")

    monkeypatch.setattr(OutreachLedger, "_connect", unexpected_connect)
    OutreachLedger("pg:postgresql://localhost/rflow_test")


def test_sqlite_import_refuses_non_test_database_connections():
    connection = SimpleNamespace(
        info=SimpleNamespace(host="db.example.test", dbname="production"),
    )

    with pytest.raises(PostgresImportError, match="restricted to isolated local tests"):
        import_sqlite_v46_snapshot(connection, "/not-opened")


def test_postgres17_baseline_and_role_isolation(tmp_path, monkeypatch):
    dsn = os.environ.get("RFLOW_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set RFLOW_TEST_POSTGRES_DSN to an isolated PostgreSQL 17 socket")

    connection_info = conninfo_to_dict(dsn)
    host = Path(connection_info.get("host", "")).resolve()
    if (
        not host.is_absolute()
        or host.parent != Path("/tmp")
        or not host.name.startswith("rflow-phase6-pg17-")
        or connection_info.get("dbname") != "postgres"
    ):
        pytest.fail("PostgreSQL test DSN must target a dedicated /tmp/rflow-phase6-pg17-* socket")

    connection = psycopg.connect(dsn, autocommit=True)
    try:
        server_version = connection.execute(
            "SELECT current_setting('server_version_num')::integer"
        ).fetchone()[0]
        assert server_version // 10000 == 17
        assert connection.execute(
            "SELECT current_user, rolsuper FROM pg_roles WHERE rolname=current_user"
        ).fetchone() == ("postgres", True)
        assert connection.execute(
            "SELECT to_regnamespace('rflow')"
        ).fetchone()[0] is None

        connection.execute("CREATE ROLE rflow_owner NOLOGIN NOSUPERUSER NOCREATEDB "
                           "NOCREATEROLE NOINHERIT NOBYPASSRLS NOREPLICATION")
        connection.execute("CREATE ROLE rflow_migrator NOLOGIN NOSUPERUSER NOCREATEDB "
                           "NOCREATEROLE NOINHERIT NOBYPASSRLS NOREPLICATION")
        connection.execute("CREATE ROLE rflow_app LOGIN NOSUPERUSER NOCREATEDB "
                           "NOCREATEROLE NOINHERIT NOBYPASSRLS NOREPLICATION")
        connection.execute("CREATE ROLE rflow_authorizer LOGIN NOSUPERUSER NOCREATEDB "
                           "NOCREATEROLE NOINHERIT NOBYPASSRLS NOREPLICATION")
        connection.execute("CREATE ROLE anon NOLOGIN NOSUPERUSER NOBYPASSRLS")
        connection.execute("CREATE ROLE authenticated NOLOGIN NOSUPERUSER NOBYPASSRLS")
        connection.execute(
            "CREATE TABLE public.outreach_phase6_fixture(id integer PRIMARY KEY)"
        )
        connection.execute(
            """CREATE FUNCTION public.reserve_first_email(text)
               RETURNS boolean LANGUAGE sql AS 'SELECT false'"""
        )
        connection.execute(
            "CREATE TABLE public.leads(id uuid PRIMARY KEY,email text,status text)"
        )
        connection.execute(
            """CREATE TABLE public.historical_outreach(
               id uuid PRIMARY KEY,email text,company_domain text,company_name text)"""
        )
        connection.execute(
            """CREATE TABLE public.outreach_messages(
               id uuid PRIMARY KEY,to_email text,status text,sent_at text)"""
        )
        connection.execute("CREATE TABLE public.action_tokens(id uuid PRIMARY KEY)")
        connection.execute(
            "GRANT SELECT ON public.outreach_phase6_fixture TO anon, authenticated"
        )
        connection.execute(
            "GRANT EXECUTE ON FUNCTION public.reserve_first_email(text) TO anon, authenticated"
        )
        public_before = connection.execute(
            """SELECT c.relacl::text,
                      c.relrowsecurity,
                      pg_get_functiondef('public.reserve_first_email(text)'::regprocedure),
                      has_table_privilege('anon',c.oid,'SELECT'),
                      has_table_privilege('authenticated',c.oid,'SELECT')
               FROM pg_class c
               WHERE c.oid='public.outreach_phase6_fixture'::regclass"""
        ).fetchone()

        migration = build_baseline_migration()
        invalid_migration = replace(
            migration,
            sql=migration.sql.replace(
                "CREATE SCHEMA rflow;",
                "CREATE SCHEMA rflow;\nSELECT 1 / 0;",
                1,
            ),
        )
        with pytest.raises(psycopg.errors.DivisionByZero):
            apply_postgres_migration(connection, invalid_migration)
        assert connection.execute("SELECT to_regnamespace('rflow')").fetchone()[0] is None

        assert apply_postgres_migration(connection, migration) is True
        assert apply_postgres_migration(connection, migration) is False

        source = _sqlite_schema(SCHEMA_VERSION)
        try:
            source_tables = {
                row[0] for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            }
            explicit_indexes = {
                row[0] for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            }
            foreign_key_count = sum(
                len(source.execute(f'PRAGMA foreign_key_list("{table}")').fetchall())
                for table in source_tables
            )
        finally:
            source.close()

        table_rows = connection.execute(
            """SELECT relname,relrowsecurity,relforcerowsecurity
               FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname='rflow' AND c.relkind='r'"""
        ).fetchall()
        assert {row[0] for row in table_rows} == source_tables | {
            "schema_status", "schema_migrations",
        }
        assert all(row[1] and row[2] for row in table_rows)
        actual_indexes = {
            row[0] for row in connection.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname='rflow'"
            ).fetchall()
        }
        assert explicit_indexes <= actual_indexes
        assert connection.execute(
            """SELECT count(*) FROM pg_constraint c
               JOIN pg_namespace n ON n.oid=c.connamespace
               WHERE n.nspname='rflow' AND c.contype='f'"""
        ).fetchone()[0] == foreign_key_count
        assert connection.execute(
            """SELECT count(*) FROM pg_policies
               WHERE schemaname='rflow' AND policyname='rflow_app_access'"""
        ).fetchone()[0] == len(table_rows)

        connection.execute("SET ROLE rflow_app")
        connection.execute("SELECT count(*) FROM rflow.companies").fetchone()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                """INSERT INTO rflow.schema_migrations
                   (migration_id,source_version,checksum)
                   VALUES ('unauthorized',46,%s)""",
                ("0" * 64,),
            )
        connection.execute("RESET ROLE")

        connection.execute("SET ROLE anon")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT count(*) FROM rflow.companies").fetchone()
        assert connection.execute(
            "SELECT public.reserve_first_email('synthetic@example.test')"
        ).fetchone()[0] is False
        connection.execute("RESET ROLE")

        public_after = connection.execute(
            """SELECT c.relacl::text,
                      c.relrowsecurity,
                      pg_get_functiondef('public.reserve_first_email(text)'::regprocedure),
                      has_table_privilege('anon',c.oid,'SELECT'),
                      has_table_privilege('authenticated',c.oid,'SELECT')
               FROM pg_class c
               WHERE c.oid='public.outreach_phase6_fixture'::regclass"""
        ).fetchone()
        assert public_after == public_before

        role_sql = (
            Path(__file__).resolve().parents[1] / "ops/postgres/create_app_role.sql"
        ).read_text()
        role_sql = role_sql.replace("\\set ON_ERROR_STOP on\n", "")
        role_sql = role_sql.replace(
            "SELECT format('GRANT CONNECT ON DATABASE %I TO rflow_app', current_database())\n"
            "\\gexec",
            "GRANT CONNECT ON DATABASE postgres TO rflow_app;",
        )
        role_sql = role_sql.replace(
            "SELECT format('GRANT CONNECT ON DATABASE %I TO rflow_authorizer', current_database())\n"
            "\\gexec",
            "GRANT CONNECT ON DATABASE postgres TO rflow_authorizer;",
        )
        connection.execute(role_sql, prepare=False)

        legacy_rows = synthetic_legacy_rows()
        backend = PostgresBackend()
        admin_dsn = f"host={host} dbname=postgres user=postgres"

        async def import_and_validate_history():
            db = await backend.connect(admin_dsn, timeout=5)
            try:
                await db.execute("SET ROLE rflow_migrator")
                imported = await import_legacy_history(
                    db,
                    leads=legacy_rows[0],
                    historical_outreach=legacy_rows[1],
                    outreach_messages=legacy_rows[2],
                )
                await db.execute("SELECT rflow.validate_legacy_import()")
                return imported
            finally:
                await db.close()
                for key, pool in list(backend._pools.items()):
                    if key[0] == id(asyncio.get_running_loop()):
                        await pool.close()

        imported = asyncio.run(import_and_validate_history())
        assert imported["counts"] == {
            "leads": 87,
            "historical_outreach": 330,
            "outreach_messages": 130,
        }
        assert imported["reconciliation_count"] == 30

        connection.execute("ALTER ROLE rflow_app SET timezone='America/New_York'")
        app_dsn = f"host={host} dbname=postgres user=rflow_app"
        pause_keys = ("sending_paused", "operator_center.pause_all")
        previous_pause = connection.execute(
            "SELECT key,value FROM rflow.settings WHERE key = ANY(%s)", (list(pause_keys),)
        ).fetchall()
        try:
            connection.execute(
                "DELETE FROM rflow.settings WHERE key = ANY(%s)", (list(pause_keys),)
            )
            assert _production_pause_active("pg:" + app_dsn) is False
            connection.execute(
                "INSERT INTO rflow.settings(key,value) VALUES (%s,%s)",
                ("operator_center.pause_all", "1"),
            )
            assert _production_pause_active("pg:" + app_dsn) is True
            connection.execute(
                "UPDATE rflow.settings SET value='invalid' WHERE key=%s",
                ("operator_center.pause_all",),
            )
            with pytest.raises(EmailTestError, match="invalid"):
                _production_pause_active("pg:" + app_dsn)
        finally:
            connection.execute(
                "DELETE FROM rflow.settings WHERE key = ANY(%s)", (list(pause_keys),)
            )
            for key, value in previous_pause:
                connection.execute(
                    "INSERT INTO rflow.settings(key,value) VALUES (%s,%s)", (key, value)
                )
        with psycopg.connect(app_dsn) as app_connection:
            values = dict(app_connection.execute(
                rewrite_sql(
                    """SELECT expires_at, datetime(expires_at)>datetime('now')
                       FROM (VALUES (?),(?),(?)) AS fixture(expires_at)"""
                ),
                ("2099-01-01T00:00:00Z", "2000-01-01T00:00:00Z", "not-a-date"),
            ).fetchall())
            assert values == {
                "2099-01-01T00:00:00Z": True,
                "2000-01-01T00:00:00Z": False,
                "not-a-date": None,
            }
        queue = OutreachSyncQueue("pg:" + app_dsn)
        event_id = queue.enqueue("event", "contact", "fixture", {})
        assert event_id
        assert queue.enqueue("event", "contact", "fixture", {}) == event_id
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: queue.claim_one(), range(8)))
        first = next(claim for claim in claims if claim is not None)
        assert sum(claim is not None for claim in claims) == 1
        assert not queue.mark_synced(event_id, "wrong-token")
        connection.execute(
            "UPDATE rflow.outreach_sync_queue SET claim_expires_at="
            "timezone('UTC', now()) - interval '1 second' WHERE id=%s", (event_id,),
        )
        second = OutreachSyncQueue("pg:" + app_dsn).claim_one()
        assert second["id"] == event_id and second["claim_token"] != first["claim_token"]
        assert not queue.mark_synced(event_id, first["claim_token"])
        assert queue.mark_failed(event_id, "temporary", claim_token=second["claim_token"])
        assert queue.claim_one() is None
        connection.execute(
            "UPDATE rflow.outreach_sync_queue SET next_retry_at="
            "timezone('UTC', now()) - interval '1 second' WHERE id=%s", (event_id,),
        )
        third = queue.claim_one()
        assert queue.mark_synced(event_id, third["claim_token"])
        assert queue.get_backlog_count()["synced"] == 1
        for operation in ("synced", "failed"):
            blocked_id = queue.enqueue("event", "contact", f"blocked-{operation}", {})
            claim = queue.claim_one(lease_seconds=2)
            assert claim["id"] == blocked_id
            with psycopg.connect(dsn) as locker:
                locker.execute(
                    "SELECT id FROM rflow.outreach_sync_queue WHERE id=%s FOR UPDATE",
                    (blocked_id,),
                )
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(
                        queue.mark_synced if operation == "synced" else queue.mark_failed,
                        blocked_id,
                        claim["claim_token"] if operation == "synced" else "failure",
                        **({"claim_token": claim["claim_token"]} if operation == "failed" else {}),
                    )
                    time.sleep(2.2)
                    assert not future.done()
                    locker.commit()
                    assert not future.result(timeout=5)
            recovered = queue.claim_one()
            assert recovered["id"] == blocked_id
            assert queue.mark_synced(blocked_id, recovered["claim_token"])
        enqueue_conn = queue._connect()
        try:
            ordered_first = OutreachSyncQueue.enqueue_in_transaction(
                enqueue_conn, "ordered", "fixture", "ordered-first", {}, postgres=True,
            )
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(queue.enqueue, "ordered", "fixture", "ordered-second", {})
                time.sleep(0.2)
                assert not pending.done()
                enqueue_conn.commit()
                ordered_second = pending.result(timeout=5)
        finally:
            enqueue_conn.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            ordered_claims = list(pool.map(lambda _: queue.claim_one(ordered=True), range(4)))
        [ordered_claim] = [claim for claim in ordered_claims if claim]
        assert ordered_claim["id"] == ordered_first
        assert queue.claim_one(ordered=True) is None
        assert queue.mark_failed(
            ordered_first, "synthetic failure", max_attempts=1,
            claim_token=ordered_claim["claim_token"],
        )
        assert queue.claim_one(ordered=True) is None
        connection.execute(
            "UPDATE rflow.outreach_sync_queue SET status='synced' WHERE id=%s", (ordered_first,),
        )
        ordered_claim = queue.claim_one(ordered=True)
        assert ordered_claim["id"] == ordered_second
        assert queue.mark_synced(ordered_second, ordered_claim["claim_token"])
        ambiguous_id = queue.enqueue("contact_discovered", "contact", "ambiguous-delivery", {})
        ambiguous_claim = queue.claim_one(ordered=True)
        assert ambiguous_claim["id"] == ambiguous_id
        assert queue.mark_delivery_started(ambiguous_id, ambiguous_claim["claim_token"])
        connection.execute(
            """UPDATE rflow.outreach_sync_queue SET claim_expires_at=
               timezone('UTC', clock_timestamp()) - interval '1 second' WHERE id=%s""",
            (ambiguous_id,),
        )
        assert not queue.mark_delivery_synced(ambiguous_id, ambiguous_claim["claim_token"])
        assert queue.claim_one(ordered=True) is None
        assert connection.execute(
            "SELECT status FROM rflow.outreach_sync_queue WHERE id=%s", (ambiguous_id,),
        ).fetchone() == ("failed",)
        connection.execute(
            "UPDATE rflow.outreach_sync_queue SET status='synced' WHERE id=%s", (ambiguous_id,),
        )
        limiter = RateLimiter(
            "pg:" + app_dsn, global_daily_limit=5, per_sender_daily_limit=20,
            per_domain_daily_limit=20, min_delay_seconds=0,
        )
        with ThreadPoolExecutor(max_workers=12) as pool:
            reservations = list(pool.map(
                lambda number: limiter.try_reserve(f"sender{number}", f"domain{number}"),
                range(20),
            ))
        assert sum(allowed for allowed, _ in reservations) == 5
        reopened_limiter = RateLimiter("pg:" + app_dsn, global_daily_limit=5, min_delay_seconds=0)
        assert reopened_limiter.get_status()["global_count"] == 5
        assert not reopened_limiter.try_reserve("sender", "domain")[0]
        scoped = RateLimiter(
            "pg:" + app_dsn, global_daily_limit=100,
            per_sender_daily_limit=1, per_domain_daily_limit=1, min_delay_seconds=0,
        )
        assert scoped.try_reserve("scoped-sender", "scoped-domain")[0]
        assert "Sender" in scoped.try_reserve("scoped-sender", "other-domain")[1]
        assert "Domain" in scoped.try_reserve("other-sender", "scoped-domain")[1]
        scoped.min_delay_seconds = 60
        assert "delay" in scoped.try_reserve("other-sender", "other-domain")[1]
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda _: limiter.record_failure(), range(6)))
        assert limiter.is_paused()
        assert connection.execute(
            "SELECT value FROM rflow.rate_limit_state WHERE key='consecutive_failures'"
        ).fetchone()[0] == "6"
        limiter.resume()
        assert not limiter.is_paused()
        hourly = RateLimiter(
            "pg:" + app_dsn, global_daily_limit=100, per_sender_daily_limit=100,
            per_domain_daily_limit=100, min_delay_seconds=0, global_hourly_limit=3,
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda number: hourly.try_reserve(f"hour-{number}", "hour"), range(12)))
        assert sum(allowed for allowed, _ in results) == 3
        assert "hourly" in hourly.check_can_send("other-hour", "other-hour")[1]
        connection.execute(
            """UPDATE rflow.rate_limit_counters
               SET last_action_at=timezone('UTC', clock_timestamp()) - interval '61 minutes'
               WHERE counter_type='hour_attempt'"""
        )
        assert hourly.try_reserve("other-hour", "other-hour")[0]
        connection.execute(
            """UPDATE rflow.rate_limit_counters
               SET last_action_at=timezone('UTC', clock_timestamp()) - interval '1 hour'
               WHERE counter_type='global' AND counter_key='all'"""
        )
        connection.execute(
            """INSERT INTO rflow.rate_limit_counters
               (id,counter_type,counter_key,date,count,last_action_at)
               VALUES ('prior-day-spacing','global','all','1900-01-01',1,
                       timezone('UTC', clock_timestamp()) - interval '1 second')"""
        )
        assert "delay" in scoped.try_reserve("new-sender", "new-domain")[1]
        assert "delay" in scoped.check_can_send("new-sender", "new-domain")[1]

        async def check_runtime_claims():
            locator = "pg:" + app_dsn
            workers = []
            for worker_id in ("runtime-a", "runtime-b"):
                worker = object.__new__(AutonomousRuntime)
                worker.state = SimpleNamespace(db_path=locator)
                worker.worker_id = worker_id
                worker.worker_environment = "production"
                worker.lock_ttl = 300
                workers.append(worker)
            async with storage.connect(locator) as db:
                await db.execute(
                    """INSERT INTO autonomous_jobs
                       (id,type,payload_json,status,priority,created_at,updated_at,environment)
                       VALUES ('claim-fixture','fixture','{}','pending',50,?,?, 'production')""",
                    (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
                )
                await db.commit()
            results = await asyncio.gather(*(worker._fetch_next_job() for worker in workers))
            assert sum(job is not None for job in results) == 1
            old = next(job for job in results if job is not None)
            owner = next(worker for worker in workers if worker.worker_id == old.worker_id)
            async with storage.connect(locator) as db:
                await db.execute(
                    """UPDATE autonomous_jobs SET lock_expires_at='2000-01-01T00:00:00+00:00'
                       WHERE id='claim-fixture'"""
                )
                await db.commit()
            await owner._recover_stale_locks()
            current = await owner._fetch_next_job()
            assert current.id == old.id and current.claim_token != old.claim_token
            old.status = JobStatus.COMPLETED
            with pytest.raises(JobLeaseLost):
                await owner._update_job(old)
            async with storage.connect(locator) as db:
                row = await (await db.execute(
                    "SELECT status,claim_token FROM autonomous_jobs WHERE id='claim-fixture'"
                )).fetchone()
                assert row["status"] == "running" and row["claim_token"] == current.claim_token
            duplicate_ids = await asyncio.gather(*(
                worker.enqueue_job("fixture", {}, idempotency_key="same-fixture")
                for worker in workers
            ))
            assert duplicate_ids[0] == duplicate_ids[1]
            scoped_workers = []
            for environment in ("production", "demo"):
                worker = object.__new__(AutonomousRuntime)
                worker.state = SimpleNamespace(db_path=locator)
                worker.worker_id = "shared-worker"
                worker.worker_environment = environment
                scoped_workers.append(worker)
            await asyncio.gather(*(worker._register_worker() for worker in scoped_workers))
            await scoped_workers[0]._update_worker_current_job("production-job")
            await scoped_workers[1]._update_worker_current_job("demo-job")
            async with storage.connect(locator) as db:
                rows = await (await db.execute(
                    """SELECT environment,current_job_id FROM worker_registry
                       WHERE id=? ORDER BY environment""", ("shared-worker",),
                )).fetchall()
                assert [(row["environment"], row["current_job_id"]) for row in rows] == [
                    ("demo", "demo-job"), ("production", "production-job"),
                ]
            production_breaker = CircuitBreakerManager(scoped_workers[0])
            demo_breaker = CircuitBreakerManager(scoped_workers[1])
            await asyncio.gather(*(production_breaker.record_failure("fixture") for _ in range(6)))
            await demo_breaker.record_failure("fixture")
            assert (await production_breaker.get_breaker_state("fixture"))["failure_count"] == 6
            assert (await demo_breaker.get_breaker_state("fixture"))["failure_count"] == 1
            breaker_workers = workers
            breakers = [CircuitBreakerManager(worker) for worker in breaker_workers]
            for _ in range(5):
                await breakers[0].record_failure("probe-fixture")
            async with storage.connect(locator) as db:
                await db.execute(
                    """UPDATE circuit_breakers SET next_probe_at=?
                       WHERE id='probe-fixture' AND environment='production'""",
                    ("2000-01-01T00:00:00+00:00",),
                )
                await db.commit()
            await workers[0].enqueue_job("fixture", {})
            await workers[0].enqueue_job("fixture", {})
            probe_jobs = await asyncio.gather(*(worker._fetch_next_job() for worker in workers))
            assert all(probe_jobs)
            decisions = await asyncio.gather(*(
                breaker.can_execute("probe-fixture", job=job)
                for breaker, job in zip(breakers, probe_jobs)
            ))
            assert sum(allowed for allowed, _ in decisions) == 1
            owner_index = 0 if decisions[0][0] else 1
            other_index = 1 - owner_index
            probe_owner = probe_jobs[owner_index]
            probe_other = probe_jobs[other_index]
            async with storage.connect(locator) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at=? WHERE id=?",
                    ((datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat(),
                     probe_owner.id),
                )
                await db.commit()
            async with await psycopg.AsyncConnection.connect(dsn) as locker:
                await locker.execute(
                    """SELECT id FROM rflow.circuit_breakers
                       WHERE id='probe-fixture' AND environment='production' FOR UPDATE"""
                )
                blocked_probe = asyncio.create_task(
                    breakers[other_index].can_execute("probe-fixture", job=probe_other)
                )
                await asyncio.sleep(2.2)
                assert not blocked_probe.done()
                await locker.commit()
                assert (await blocked_probe)[0]
            await breakers[owner_index].record_failure("probe-fixture", job=probe_owner)
            await breakers[other_index].record_success("probe-fixture", job=probe_other)
            breaker_state = await breakers[0].get_breaker_state("probe-fixture")
            assert breaker_state["state"] == "half_open"
            assert breaker_state["success_count"] == 1
            await workers[0].enqueue_job("fixture", {})
            late_probe = await workers[0]._fetch_next_job()
            assert (await breakers[0].can_execute("probe-fixture", job=late_probe))[0]
            async with storage.connect(locator) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at=? WHERE id=?",
                    ((datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat(),
                     late_probe.id),
                )
                await db.commit()
            async with await psycopg.AsyncConnection.connect(dsn) as locker:
                await locker.execute(
                    """SELECT id FROM rflow.circuit_breakers
                       WHERE id='probe-fixture' AND environment='production' FOR UPDATE"""
                )
                blocked_result = asyncio.create_task(
                    breakers[0].record_success("probe-fixture", job=late_probe)
                )
                await asyncio.sleep(2.2)
                assert not blocked_result.done()
                await locker.commit()
                await blocked_result
            assert (await breakers[0].get_breaker_state("probe-fixture"))["success_count"] == 1
            async with storage.connect(locator) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at=? WHERE id='claim-fixture'",
                    ((datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat(),),
                )
                await db.commit()
            async with await psycopg.AsyncConnection.connect(dsn) as locker:
                await locker.execute(
                    "SELECT id FROM rflow.autonomous_jobs WHERE id='claim-fixture' FOR UPDATE"
                )
                current.status = JobStatus.COMPLETED
                blocked = asyncio.create_task(owner._update_job(current))
                await asyncio.sleep(2.2)
                assert not blocked.done()
                await locker.commit()
                with pytest.raises(JobLeaseLost):
                    await blocked
            state = StateManager(locator, environment="demo")
            await state.init_db()
            runtime = AutonomousRuntime(state, SimpleNamespace(), mock_mode=True, worker_id="lifecycle-worker")
            runtime.register_handler(MockDiscoveryHandler())
            await runtime.start(start_worker=False)
            runtime.set_pause_all(False)
            job_id = await runtime.enqueue_job("discovery", {"limit": 1}, environment="demo")
            job = await runtime._fetch_next_job()
            assert job.id == job_id
            from rflow.autonomous_runtime import ExecutionGuardError
            async with storage.connect(locator) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at='' WHERE id=?", (job_id,),
                )
                await db.commit()
            with pytest.raises(ExecutionGuardError) as error:
                await runtime._validate_execution_boundary(job)
            assert error.value.reason == "lease_expired"
            async with storage.connect(locator) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at=? WHERE id=?",
                    (job.lock_expires_at, job_id),
                )
                await db.commit()
            job.payload = {"limit": 999}
            with pytest.raises(ExecutionGuardError) as error:
                await runtime._validate_execution_boundary(job)
            assert error.value.reason == "job_changed"
            job.payload = {"limit": 1}

            class CustomHandler(MockDiscoveryHandler):
                pass

            runtime._handlers["discovery"] = CustomHandler()
            with pytest.raises(ExecutionGuardError) as error:
                await runtime._validate_execution_boundary(job)
            assert error.value.reason == "postgres_non_mock_handler"
            runtime.register_handler(MockDiscoveryHandler())
            await runtime._execute_job(job)
            async with storage.connect(locator) as db:
                row = await (await db.execute(
                    "SELECT status,result_json FROM autonomous_jobs WHERE id=?", (job_id,),
                )).fetchone()
                assert row["status"] == "completed" and '"mock": true' in row["result_json"]
            assert runtime.get_stats()["completed"] >= 1
            await runtime.stop()
            backend = storage.split(locator)[0]
            for key, pool in list(backend._pools.items()):
                if key[0] == id(asyncio.get_running_loop()):
                    await pool.close()
                    del backend._pools[key]

        asyncio.run(check_runtime_claims())
        connection.execute(
            """INSERT INTO rflow.homeostasis_events(id,timestamp,environment,event_type)
               VALUES ('dashboard-fixture','2026-01-01','production','synthetic')"""
        )

        async def check_dashboard_runtime_storage():
            from rflow import dashboard

            async def get_runtime():
                return SimpleNamespace(
                    state=SimpleNamespace(db_path="pg:" + app_dsn),
                    worker_environment="production",
                )

            with monkeypatch.context() as patch:
                patch.setattr(dashboard, "_get_runtime_instance", get_runtime)
                breakers = await dashboard.get_runtime_circuit_breakers()
                events = await dashboard.get_runtime_homeostasis_events()
                assert isinstance(breakers["circuit_breakers"], list)
                assert any(event["id"] == "dashboard-fixture" for event in events["events"])
            backend = storage.split("pg:" + app_dsn)[0]
            for key, pool in list(backend._pools.items()):
                if key[0] == id(asyncio.get_running_loop()):
                    await pool.close()
                    del backend._pools[key]

        asyncio.run(check_dashboard_runtime_storage())
        queue_conn = queue._connect()
        try:
            OutreachSyncQueue.enqueue_in_transaction(
                queue_conn, "transactional", "fixture", "rolled-back", {"v": 1}, postgres=True,
            )
            queue_conn.rollback()
            assert connection.execute(
                "SELECT count(*) FROM rflow.outreach_sync_queue WHERE entity_id='rolled-back'"
            ).fetchone() == (0,)
            queued_id = OutreachSyncQueue.enqueue_in_transaction(
                queue_conn, "transactional", "fixture", "committed", {"v": 1}, postgres=True,
            )
            queue_conn.commit()
            assert queue.enqueue("transactional", "fixture", "committed", {"v": 1}) == queued_id
            with pytest.raises(ValueError, match="conflicts"):
                OutreachSyncQueue.enqueue_in_transaction(
                    queue_conn, "transactional", "fixture", "committed", {"v": 2}, postgres=True,
                )
            queue_conn.rollback()
            assert queue.mark_synced(queued_id)
        finally:
            queue_conn.close()

        ledger = OutreachLedger("pg:" + app_dsn)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: ledger.reserve_first_email("lease@example.test"), range(8)
            ))
        winners = [result for result in results if result.success]
        assert len(winners) == 1
        winner = winners[0]
        assert not ledger.reserve_first_email("lease@example.test").success
        connection.execute(
            """INSERT INTO rflow.outreach_contacts(id,normalized_email,original_email)
               VALUES ('preexisting','preexisting@example.test','preexisting@example.test')"""
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            existing_results = list(pool.map(
                lambda _: ledger.reserve_first_email("preexisting@example.test"),
                range(8),
            ))
        assert sum(result.success for result in existing_results) == 1
        existing_winner = next(result for result in existing_results if result.success)
        assert connection.execute(
            """SELECT count(*) FROM rflow.outreach_sync_queue
               WHERE entity_type='message' AND entity_id=%s AND event_type='first_email_reserved'""",
            (existing_winner.message_id,),
        ).fetchone() == (1,)
        assert ledger.mark_sent(
            winner.message_id,
            sent_at=datetime(2020, 1, 6, 12, tzinfo=timezone(timedelta(hours=2))),
        )
        assert connection.execute(
            "SELECT sent_at FROM rflow.outreach_messages WHERE id=%s",
            (winner.message_id,),
        ).fetchone() == (datetime(2020, 1, 6, 10),)
        [followup] = ledger.get_due_followups()
        followup_id = followup["id"]
        assert ledger.claim_followup(followup_id, "worker-a", 300)
        assert not OutreachLedger("pg:" + app_dsn).reclaim_expired_claim(
            followup_id, "worker-b",
        )
        assert not ledger.reclaim_expired_claim(followup_id, "worker-b")
        assert not ledger.renew_followup_claim(followup_id, "worker-b")
        assert not ledger.mark_followup_processed(followup_id, "draft-a", "worker-b")
        assert not ledger.mark_followup_rejected(followup_id, "rejected", "worker-b")
        assert ledger.renew_followup_claim(followup_id, "worker-a")
        connection.execute(
            "UPDATE rflow.outreach_followups SET claim_expires_at = "
            "(CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '1 second' WHERE id=%s",
            (followup_id,),
        )
        assert not ledger.mark_followup_processed(followup_id, "draft-a", "worker-a")
        assert not ledger.mark_followup_rejected(followup_id, "rejected", "worker-a")
        assert ledger.reclaim_expired_claim(followup_id, "worker-b")
        connection.execute(
            "UPDATE rflow.outreach_followups SET claimed_at = "
            "(CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '1190 seconds' WHERE id=%s",
            (followup_id,),
        )
        assert ledger.renew_followup_claim(followup_id, "worker-b", 300)
        row = connection.execute(
            "SELECT claim_expires_at <= claimed_at + INTERVAL '1200 seconds' "
            "FROM rflow.outreach_followups WHERE id=%s", (followup_id,),
        ).fetchone()
        assert row == (True,)
        connection.execute(
            "UPDATE rflow.outreach_followups SET claimed_at = "
            "(CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '1201 seconds', "
            "claim_expires_at = (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') + "
            "INTERVAL '1 minute' WHERE id=%s", (followup_id,),
        )
        assert not ledger.renew_followup_claim(followup_id, "worker-b")
        connection.execute(
            """CREATE FUNCTION rflow.reject_synthetic_followup_event() RETURNS trigger
               LANGUAGE plpgsql AS $$
               BEGIN RAISE EXCEPTION 'synthetic queue failure'; END $$"""
        )
        connection.execute(
            """CREATE TRIGGER reject_synthetic_followup_event BEFORE INSERT
               ON rflow.outreach_sync_queue FOR EACH ROW
               WHEN (NEW.event_type='followup_processed')
               EXECUTE FUNCTION rflow.reject_synthetic_followup_event()"""
        )
        try:
            with pytest.raises(psycopg.Error, match="synthetic queue failure"):
                ledger.mark_followup_processed(
                    followup_id, "draft-b", "worker-b", ("Synthetic", "Draft"),
                )
            assert connection.execute(
                "SELECT status FROM rflow.outreach_followups WHERE id=%s", (followup_id,),
            ).fetchone() == ("claimed",)
            assert connection.execute(
                "SELECT count(*) FROM rflow.outreach_followup_draft_queue WHERE followup_id=%s",
                (followup_id,),
            ).fetchone() == (0,)
        finally:
            connection.execute("DROP TRIGGER reject_synthetic_followup_event ON rflow.outreach_sync_queue")
            connection.execute("DROP FUNCTION rflow.reject_synthetic_followup_event()")
        assert ledger.mark_followup_processed(
            followup_id, "draft-b", "worker-b", ("Synthetic", "Draft"),
        )
        queued = connection.execute(
            """SELECT entity_type, entity_id, event_type, payload
               FROM rflow.outreach_sync_queue
               WHERE entity_id IN (%s, %s, %s)""",
            (winner.contact_id, winner.message_id, followup_id),
        ).fetchall()
        assert {(row[0], row[1], row[2]) for row in queued} == {
            ("contact", winner.contact_id, "contact_discovered"),
            ("message", winner.message_id, "first_email_reserved"),
            ("message", winner.message_id, "first_email_sent"),
            ("followup", followup_id, "followup_scheduled"),
            ("followup", followup_id, "followup_processed"),
        }
        assert not ledger.mark_sent(winner.message_id)
        assert not ledger.mark_failed(winner.message_id, "late failure")
        assert not ledger.mark_ambiguous(winner.message_id, "late timeout")
        assert ledger.record_reply(winner.contact_id)
        assert connection.execute(
            """SELECT count(*) FROM rflow.outreach_sync_queue
               WHERE event_type='reply_received' AND entity_type='ledger_event'
                 AND payload::jsonb->>'contact_id'=%s""",
            (winner.contact_id,),
        ).fetchone() == (1,)

        cancelled = ledger.reserve_first_email("cancel-lease@example.test")
        assert ledger.mark_sent(
            cancelled.message_id, provider_message_id="<outgoing@example.test>",
            sent_at=datetime(2020, 1, 6, tzinfo=timezone.utc),
        )
        assert ledger.find_contacts_by_message_ids(["outgoing@example.test"]) == {
            "outgoing@example.test": cancelled.contact_id,
        }
        due = next(
            item for item in ledger.get_due_followups()
            if item["contact_id"] == cancelled.contact_id
        )
        assert ledger.claim_followup(due["id"], "cancel-worker")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda _: ledger.record_reply(cancelled.contact_id, "<incoming@example.test>"),
                range(2),
            ))
        assert results == [True, True]
        assert connection.execute(
            """SELECT count(*) FROM rflow.outreach_events
               WHERE contact_id=%s AND message_id=%s AND event_type='reply_received'""",
            (cancelled.contact_id, "<incoming@example.test>"),
        ).fetchone() == (1,)
        assert connection.execute(
            """SELECT count(*) FROM rflow.outreach_sync_queue
               WHERE entity_type='ledger_event' AND event_type='reply_received'
                 AND payload::jsonb->>'contact_id'=%s""",
            (cancelled.contact_id,),
        ).fetchone() == (1,)
        assert not ledger.renew_followup_claim(due["id"], "cancel-worker")
        assert not ledger.mark_followup_processed(
            due["id"], "cancelled-draft", "cancel-worker", ("Fixture", "Draft"),
        )
        assert connection.execute(
            """SELECT status,claimed_at,claimed_by,claim_expires_at
               FROM rflow.outreach_followups WHERE id=%s""",
            (due["id"],),
        ).fetchone() == ("cancelled", None, "", None)

        for index in range(6):
            racing = ledger.reserve_first_email(f"reply-race-{index}@example.test")
            barrier = threading.Barrier(2)

            def send_result():
                barrier.wait(timeout=10)
                return ledger.mark_sent(racing.message_id)

            def reply():
                barrier.wait(timeout=10)
                return ledger.record_reply(racing.contact_id)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [pool.submit(send_result), pool.submit(reply)]
                assert all(result.result(timeout=30) for result in results)
            assert connection.execute(
                "SELECT current_status FROM rflow.outreach_contacts WHERE id=%s",
                (racing.contact_id,),
            ).fetchone() == ("replied",)
            assert connection.execute(
                """SELECT count(*) FROM rflow.outreach_followups
                   WHERE contact_id=%s AND status IN ('scheduled','claimed')""",
                (racing.contact_id,),
            ).fetchone() == (0,)

        for outcome in ("failed", "ambiguous"):
            earlier_reply = ledger.reserve_first_email(f"{outcome}-reply@example.test")
            assert ledger.record_reply(earlier_reply.contact_id)
            operation = ledger.mark_failed if outcome == "failed" else ledger.mark_ambiguous
            assert operation(earlier_reply.message_id, "fixture")
            assert connection.execute(
                "SELECT current_status FROM rflow.outreach_contacts WHERE id=%s",
                (earlier_reply.contact_id,),
            ).fetchone() == ("replied",)

        rollback = ledger.reserve_first_email("rollback-queue@example.test")
        assert rollback.success
        connection.execute(
            """CREATE FUNCTION rflow.reject_synthetic_queue_event() RETURNS trigger
               LANGUAGE plpgsql AS $$
               BEGIN RAISE EXCEPTION 'synthetic queue failure'; END $$"""
        )
        connection.execute(
            """CREATE TRIGGER reject_synthetic_queue_event BEFORE INSERT
               ON rflow.outreach_sync_queue FOR EACH ROW
               WHEN (NEW.event_type='first_email_sent')
               EXECUTE FUNCTION rflow.reject_synthetic_queue_event()"""
        )
        try:
            assert not ledger.mark_sent(rollback.message_id)
            assert connection.execute(
                "SELECT status FROM rflow.outreach_messages WHERE id=%s",
                (rollback.message_id,),
            ).fetchone() == ("reserved",)
            assert connection.execute(
                "SELECT count(*) FROM rflow.outreach_followups WHERE message_id=%s",
                (rollback.message_id,),
            ).fetchone() == (0,)
            assert connection.execute(
                """SELECT count(*) FROM rflow.outreach_events
                   WHERE message_id=%s AND event_type='first_email_sent'""",
                (rollback.message_id,),
            ).fetchone() == (0,)
        finally:
            connection.execute("DROP TRIGGER reject_synthetic_queue_event ON rflow.outreach_sync_queue")
            connection.execute("DROP FUNCTION rflow.reject_synthetic_queue_event()")

        failed = ledger.reserve_first_email("failed-queue@example.test")
        ambiguous = ledger.reserve_first_email("ambiguous-queue@example.test")
        assert failed.success and ambiguous.success
        assert ledger.mark_failed(failed.message_id, "synthetic failure")
        assert ledger.mark_ambiguous(ambiguous.message_id, "synthetic timeout")
        assert connection.execute(
            """SELECT event_type, payload::jsonb->>'error'
               FROM rflow.outreach_sync_queue
               WHERE entity_type='message' AND entity_id=%s AND event_type='first_email_failed'""",
            (failed.message_id,),
        ).fetchone() == ("first_email_failed", "synthetic failure")
        assert connection.execute(
            """SELECT payload::jsonb->>'ambiguous'
               FROM rflow.outreach_sync_queue
               WHERE entity_type='message' AND entity_id=%s AND event_type='first_email_sent'""",
            (ambiguous.message_id,),
        ).fetchone() == ("true",)
        rejected = ledger.reserve_first_email("rejected-queue@example.test")
        assert rejected.success and ledger.mark_sent(rejected.message_id)
        rejected_followup = connection.execute(
            "SELECT id FROM rflow.outreach_followups WHERE message_id=%s",
            (rejected.message_id,),
        ).fetchone()[0]
        assert ledger.claim_followup(rejected_followup, "worker-reject")
        assert ledger.mark_followup_rejected(rejected_followup, "synthetic reason", "worker-reject")
        assert connection.execute(
            """SELECT payload::jsonb->>'reason' FROM rflow.outreach_sync_queue
               WHERE entity_type='followup' AND entity_id=%s AND event_type='followup_rejected'""",
            (rejected_followup,),
        ).fetchone() == ("synthetic reason",)

        assert ledger.suppress("blocked@example.test", "synthetic")
        assert ledger.suppress("blocked@example.test", "synthetic")
        assert connection.execute(
            """SELECT count(*) FROM rflow.outreach_sync_queue
               WHERE entity_type='suppression' AND event_type='suppressed'
                 AND payload::jsonb->>'normalized_email'='blocked@example.test'"""
        ).fetchone() == (1,)
        blocked_reservation = ledger.reserve_first_email(" BLOCKED@example.test ")
        assert not blocked_reservation.success and blocked_reservation.reason == "suppressed"
        assert ledger.find_contact_by_email("blocked@example.test") is None
        with psycopg.connect(dsn) as locker:
            locker.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 7281))",
                ("race-suppress@example.test",),
            )
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(ledger.suppress, "race-suppress@example.test")
                time.sleep(0.2)
                assert not pending.done()
                locker.commit()
                assert pending.result(timeout=5)
        with psycopg.connect(dsn) as locker:
            locker.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 7281))",
                ("race-reserve@example.test",),
            )
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(ledger.reserve_first_email, "race-reserve@example.test")
                time.sleep(0.2)
                assert not pending.done()
                locker.execute(
                    """INSERT INTO rflow.outreach_suppressions(id,normalized_email,active)
                       VALUES ('race-fixture','race-reserve@example.test',1)"""
                )
                locker.commit()
                result = pending.result(timeout=5)
                assert not result.success and result.reason == "suppressed"
        reopened = OutreachLedger("pg:" + app_dsn)
        assert reopened.is_suppressed("blocked@example.test")
        assert len(reopened.get_contact_timeline(winner.contact_id)) >= 4
        assert "draft-b" in reopened.replied_followup_draft_ids(winner.contact_id)
        assert all(item["draft_id"] != "draft-b" for item in reopened.pending_followup_drafts())
        assert connection.execute(
            "SELECT draft_id FROM rflow.outreach_followup_draft_queue WHERE followup_id=%s",
            (followup_id,),
        ).fetchone() == ("draft-b",)
        reply_draft = reopened.reserve_first_email("draft-reply@example.test")
        assert reopened.mark_sent(reply_draft.message_id)
        reply_followup = connection.execute(
            "SELECT id FROM rflow.outreach_followups WHERE contact_id=%s",
            (reply_draft.contact_id,),
        ).fetchone()[0]
        assert reopened.claim_followup(reply_followup, "fixture-worker")
        assert reopened.mark_followup_processed(
            reply_followup, "pg-reply-draft", "fixture-worker",
            ("Fixture", "Fictional draft."),
        )
        claim_first = reopened.reserve_first_email("claim-first@example.test")
        assert reopened.mark_sent(claim_first.message_id)
        claim_first_followup = connection.execute(
            "SELECT id FROM rflow.outreach_followups WHERE contact_id=%s",
            (claim_first.contact_id,),
        ).fetchone()[0]
        assert reopened.claim_followup(claim_first_followup, "fixture-worker")
        assert reopened.mark_followup_processed(
            claim_first_followup, "pg-claim-first-draft", "fixture-worker",
            ("Fixture", "Fictional draft."),
        )
        with psycopg.connect(app_dsn, autocommit=True) as app_connection:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app_connection.execute("CREATE TABLE rflow.forbidden_runtime_ddl(id integer)")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app_connection.execute("ALTER TABLE rflow.outreach_contacts ADD COLUMN forbidden integer")

        async def check_startup_and_crud():
            verifier = PostgresBackend()
            try:
                await verifier.check_schema(app_dsn)
            finally:
                for key, pool in list(verifier._pools.items()):
                    if key[0] == id(asyncio.get_running_loop()):
                        await pool.close()

            state = StateManager("pg:" + app_dsn)
            await state.init_db()
            from unittest.mock import AsyncMock
            from rflow.followup_scheduler import reconcile_replied_followup_drafts
            monkeypatch.setattr("rflow.state._notify_operator", AsyncMock())
            stop_runtime = AutonomousRuntime(state, SimpleNamespace(), mock_mode=True)
            await stop_runtime.set_emergency_stop(True, "Fixture", "operator")
            assert connection.execute(
                "SELECT emergency_stop FROM rflow.runtime_state WHERE environment=%s",
                (state.environment,),
            ).fetchone()[0] == 1
            from rflow.autonomous_runtime import ExecutionGuardError
            other_runtime = AutonomousRuntime(
                state, SimpleNamespace(), mock_mode=True, worker_id="pg-stop-fixture",
            )
            other_runtime.register_handler(MockDiscoveryHandler())
            other_runtime.set_pause_all(False)
            stop_job_id = await other_runtime.enqueue_job("discovery", {})
            connection.execute(
                "UPDATE rflow.autonomous_jobs SET priority=200,created_at=%s WHERE id=%s",
                ("2000-01-01T00:00:00+00:00", stop_job_id),
            )
            stop_job = await other_runtime._fetch_next_job()
            assert stop_job.id == stop_job_id
            with pytest.raises(ExecutionGuardError) as stopped:
                await other_runtime._validate_execution_boundary(stop_job)
            assert stopped.value.reason == "emergency_stop"
            await other_runtime._execute_job(stop_job)
            assert connection.execute(
                "SELECT status,worker_id FROM rflow.autonomous_jobs WHERE id=%s", (stop_job_id,),
            ).fetchone() == ("pending", "")
            connection.execute("DELETE FROM rflow.autonomous_jobs WHERE id=%s", (stop_job_id,))
            await stop_runtime.set_emergency_stop(False, "", "operator")
            assert connection.execute(
                "SELECT emergency_stop FROM rflow.runtime_state WHERE environment=%s",
                (state.environment,),
            ).fetchone()[0] == 0
            assert await state.add_outbox_item(
                item_id="pg-reply-draft", prospect_id=reply_draft.contact_id,
                to_email="draft-reply@example.test", subject="Fixture",
                body="Fictional draft.", send_at="", kind="followup",
            ) == "pg-reply-draft"
            connection.execute(
                "UPDATE rflow.outreach_messages SET provider_message_id=%s WHERE id=%s",
                ("<origin@example.test>", reply_draft.message_id),
            )
            origin_id = await state.add_outbox_item(
                prospect_id=reply_draft.contact_id, to_email="draft-reply@example.test",
                subject="Original", body="Fictional original.", send_at="", status="sent",
                mailbox_id="fixture-mailbox", provider="smtp",
            )
            await state.update_outbox_item(
                origin_id, message_id="origin@example.test", thread_ref="fixture-thread",
            )
            connection.execute(
                """UPDATE rflow.outbox SET mailbox_id=%s,provider=%s,
                   thread_ref=%s,in_reply_to=%s WHERE id='pg-reply-draft'""",
                ("fixture-mailbox", "smtp", "fixture-thread", "origin@example.test"),
            )
            async with state._connect() as db:
                await db.execute("BEGIN")
                assert await state._validate_followup_origin(db, "pg-reply-draft", "")
                def change_origin():
                    with psycopg.connect(app_dsn) as writer:
                        writer.execute(
                            "UPDATE rflow.outbox SET thread_ref='changed' WHERE id=%s",
                            (origin_id,),
                        )

                pending_change = asyncio.create_task(asyncio.to_thread(change_origin))
                await asyncio.sleep(0.2)
                assert not pending_change.done()
                await db.rollback()
                await pending_change
            connection.execute(
                "UPDATE rflow.outbox SET thread_ref='fixture-thread' WHERE id=%s",
                (origin_id,),
            )
            from rflow.state import _outbox_content_hash
            digest = _outbox_content_hash("draft-reply@example.test", "Fixture", "Fictional draft.")
            previous_policy = connection.execute(
                "SELECT sending_enabled,pause_all,manual_approval_required "
                "FROM rflow.send_policy WHERE id=1"
            ).fetchone()
            connection.execute(
                "UPDATE rflow.send_policy SET sending_enabled=1,pause_all=0,"
                "manual_approval_required=1 WHERE id=1"
            )
            connection.execute(
                """UPDATE rflow.outbox SET status='approved',approved_by='operator',
                   approved_recipient=%s,content_sha256=%s,approved_content_sha256=%s
                   WHERE id='pg-reply-draft'""",
                ("draft-reply@example.test", digest, digest),
            )
            monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", state.db_path)
            try:
                with monkeypatch.context() as patch:
                    check = AsyncMock(wraps=state._validate_followup_origin)
                    patch.setattr(state, "_validate_followup_origin", check)
                    assert not await state.claim_outbox_item("pg-reply-draft")
                    check.assert_awaited_once()
            finally:
                connection.execute(
                    "UPDATE rflow.send_policy SET sending_enabled=%s,pause_all=%s,"
                    "manual_approval_required=%s WHERE id=1", previous_policy,
                )
            connection.execute(
                "UPDATE rflow.outbox SET thread_ref='changed' WHERE id='pg-reply-draft'"
            )
            async with state._connect() as db:
                await db.execute("BEGIN")
                assert not await state._validate_followup_origin(db, "pg-reply-draft", "")
                await db.rollback()
            connection.execute(
                "UPDATE rflow.outbox SET thread_ref='fixture-thread' WHERE id='pg-reply-draft'"
            )
            second_origin = await state.add_outbox_item(
                prospect_id=reply_draft.contact_id, to_email="draft-reply@example.test",
                subject="Original", body="Fictional duplicate.", send_at="", status="sent",
                mailbox_id="fixture-mailbox", provider="smtp",
            )
            await state.update_outbox_item(
                second_origin, message_id="origin@example.test", thread_ref="fixture-thread",
            )
            async with state._connect() as db:
                await db.execute("BEGIN")
                assert not await state._validate_followup_origin(db, "pg-reply-draft", "")
                await db.rollback()
            monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", state.db_path)
            async with state._connect() as db:
                await db.execute("BEGIN")
                assert await state._lock_sendable_outreach_followup(
                    db, "pg-claim-first-draft", "claim-first@example.test",
                )
                delayed_reply = asyncio.create_task(asyncio.to_thread(
                    reopened.record_reply, claim_first.contact_id, "claim-first-reply@example.test",
                ))
                await asyncio.sleep(0.2)
                assert not delayed_reply.done()
                await db.commit()
                assert await delayed_reply
            async with state._connect() as db:
                await db.execute("BEGIN")
                assert await state._lock_sendable_outreach_followup(
                    db, "pg-reply-draft", "draft-reply@example.test",
                )
                assert not await state._lock_sendable_outreach_followup(
                    db, "pg-reply-draft", "other@example.test",
                )
                await db.rollback()

            async with state._connect() as db:
                await db.execute("BEGIN")
                with psycopg.connect(app_dsn) as locker:
                    locker.execute(
                        "UPDATE rflow.outreach_contacts SET current_status='replied' WHERE id=%s",
                        (reply_draft.contact_id,),
                    )
                    pending = asyncio.create_task(state._lock_sendable_outreach_followup(
                        db, "pg-reply-draft", "draft-reply@example.test",
                    ))
                    await asyncio.sleep(0.2)
                    assert not pending.done()
                    locker.commit()
                    assert not await pending
                await db.rollback()
            assert reopened.record_reply(reply_draft.contact_id, "pg-reply@example.test")
            monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", "pg:other")
            async with state._connect() as db:
                await db.execute("BEGIN")
                assert not await state._lock_sendable_outreach_followup(
                    db, "pg-reply-draft", "draft-reply@example.test",
                )
                await db.rollback()
            monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", state.db_path)
            assert reopened.replied_followup_draft_ids(reply_draft.contact_id) == ["pg-reply-draft"]
            assert all(item["draft_id"] != "pg-reply-draft" for item in reopened.pending_followup_drafts())
            from rflow.state import _outbox_content_hash
            digest = _outbox_content_hash("draft-reply@example.test", "Fixture", "Fictional draft.")
            previous_policy = connection.execute(
                "SELECT sending_enabled,pause_all,manual_approval_required "
                "FROM rflow.send_policy WHERE id=1"
            ).fetchone()
            connection.execute(
                "UPDATE rflow.send_policy SET sending_enabled=1,pause_all=0,"
                "manual_approval_required=1 WHERE id=1"
            )
            connection.execute(
                """UPDATE rflow.outbox SET status='approved', approved_by='operator',
                   approved_recipient=%s, content_sha256=%s, approved_content_sha256=%s
                   WHERE id='pg-reply-draft'""",
                ("draft-reply@example.test", digest, digest),
            )
            lock_check = AsyncMock(wraps=state._lock_sendable_outreach_followup)
            monkeypatch.setattr(state, "_lock_sendable_outreach_followup", lock_check)
            try:
                assert not await state.claim_outbox_item("pg-reply-draft")
                lock_check.assert_awaited_once()
            finally:
                connection.execute(
                    "UPDATE rflow.send_policy SET sending_enabled=%s,pause_all=%s,"
                    "manual_approval_required=%s WHERE id=1",
                    previous_policy,
                )
            assert await reconcile_replied_followup_drafts(reopened, state, reply_draft.contact_id) == 1
            assert (await state.get_outbox_item("pg-reply-draft"))["status"] == "cancelled"
            company = Company(
                name="Fictional Migration Fixture",
                domain="migration-fixture.example",
                website="https://migration-fixture.example",
                source="synthetic_fixture",
                source_url="https://migration-fixture.example/about",
            )
            company_id = await state.add_company(company)
            prospect = Prospect(
                company_id=company_id,
                first_name="Casey",
                last_name="Example",
                email="casey@migration-fixture.example",
                email_verified=True,
                email_status="verified",
                source="synthetic_fixture",
                source_url="https://migration-fixture.example/team",
                company=company.name,
            )
            prospect_id = await state.add_prospect(prospect)
            stored = await state.get_prospect(prospect_id)
            assert stored and stored.company_id == company_id
            matched = reopened.reserve_first_email(prospect.email)
            assert matched.contact_id != prospect_id
            assert reopened.mark_sent(
                matched.message_id, provider_message_id="<pg-origin@example.test>",
            )
            origin_id = await state.add_outbox_item(
                prospect_id=prospect_id, to_email=prospect.email,
                subject="Original", body="Fictional original.", send_at="",
                status="sent", kind="sequence", mailbox_id="fixture-mailbox", provider="smtp",
            )
            await state.update_outbox_item(
                origin_id, message_id="pg-origin@example.test", thread_ref="fixture-thread",
            )
            matched_followup = connection.execute(
                "SELECT id FROM rflow.outreach_followups WHERE contact_id=%s",
                (matched.contact_id,),
            ).fetchone()[0]
            assert reopened.claim_followup(matched_followup, "fixture-worker")
            assert reopened.mark_followup_processed(
                matched_followup, "pg-matched-draft", "fixture-worker",
                ("Fixture", "Fictional draft."),
            )
            from rflow.followup_scheduler import FollowupScheduler
            scheduler = FollowupScheduler(state.db_path, ledger_db_path=state.db_path)
            await scheduler._publish_pending_drafts(reopened)
            matched_item = await state.get_outbox_item("pg-matched-draft")
            assert matched_item["prospect_id"] == prospect_id
            assert matched_item["to_email"] == prospect.email
            assert (matched_item["mailbox_id"], matched_item["provider"],
                    matched_item["thread_ref"], matched_item["in_reply_to"]) == (
                        "fixture-mailbox", "smtp", "fixture-thread", "pg-origin@example.test",
                    )
            with pytest.raises(ValueError, match="same PostgreSQL locator"):
                reopened.reconcile_postgres_followup_sends("pg:other", state.environment)
            connection.execute(
                "UPDATE rflow.outbox SET status='sent' WHERE id=%s", ("pg-matched-draft",),
            )
            with pytest.raises(ValueError, match="delivery evidence"):
                await scheduler._publish_pending_drafts(reopened)
            connection.execute(
                "UPDATE rflow.outbox SET status='pending_review' WHERE id=%s", ("pg-matched-draft",),
            )
            connection.execute(
                """INSERT INTO rflow.outbox_attempts (id,outbox_id,idempotency_key,status)
                   VALUES (%s,%s,%s,'claimed')""",
                ("pg-followup-attempt", "pg-matched-draft", "outbox:pg-matched-draft"),
            )
            await scheduler._publish_pending_drafts(reopened)
            connection.execute(
                "UPDATE rflow.outbox SET status='unknown_delivery' WHERE id=%s", ("pg-matched-draft",),
            )
            connection.execute(
                "UPDATE rflow.outbox_attempts SET status='unknown_delivery' WHERE outbox_id=%s",
                ("pg-matched-draft",),
            )
            await scheduler._publish_pending_drafts(reopened)
            assert connection.execute(
                "SELECT status FROM rflow.outreach_followups WHERE id=%s", (matched_followup,),
            ).fetchone()[0] == "processed"
            connection.execute(
                "UPDATE rflow.outbox SET status='pending_review' WHERE id=%s", ("pg-matched-draft",),
            )
            connection.execute(
                "UPDATE rflow.outbox_attempts SET status='claimed' WHERE outbox_id=%s",
                ("pg-matched-draft",),
            )
            assert await state.update_outbox_item(
                "pg-matched-draft", status="sent", message_id="pg-followup@example.test",
                sent_at="2001-01-03T00:00:00",
            )
            assert reopened.record_reply(matched.contact_id, "pg-followup-reply@example.test")
            connection.execute(
                "UPDATE rflow.outbox_attempts SET provider_message_id=%s WHERE outbox_id=%s",
                ("wrong@example.test", "pg-matched-draft"),
            )
            with pytest.raises(ValueError, match="delivery evidence"):
                await scheduler._publish_pending_drafts(reopened)
            assert connection.execute(
                "SELECT status FROM rflow.outreach_followups WHERE id=%s", (matched_followup,),
            ).fetchone()[0] == "processed"
            connection.execute(
                "UPDATE rflow.outbox_attempts SET provider_message_id=%s WHERE outbox_id=%s",
                ("pg-followup@example.test", "pg-matched-draft"),
            )
            connection.execute(
                "UPDATE rflow.outbox SET provider=%s WHERE id=%s", ("changed", origin_id),
            )
            with pytest.raises(ValueError, match="originating mailbox or provider"):
                await scheduler._publish_pending_drafts(reopened)
            connection.execute(
                "UPDATE rflow.outbox SET provider=%s WHERE id=%s", ("smtp", origin_id),
            )
            def fail_queue(*args):
                raise RuntimeError("fixture queue failure")

            with monkeypatch.context() as failing:
                failing.setattr(reopened, "_enqueue_sync_event", fail_queue)
                with pytest.raises(RuntimeError, match="fixture queue failure"):
                    await scheduler._publish_pending_drafts(reopened)
            assert connection.execute(
                "SELECT status FROM rflow.outreach_followups WHERE id=%s", (matched_followup,),
            ).fetchone()[0] == "processed"
            assert connection.execute(
                "SELECT count(*) FROM rflow.outreach_messages "
                "WHERE contact_id=%s AND message_type='followup'", (matched.contact_id,),
            ).fetchone()[0] == 0
            results = await asyncio.gather(
                asyncio.to_thread(
                    reopened.reconcile_postgres_followup_sends, state.db_path, state.environment,
                ),
                asyncio.to_thread(
                    reopened.reconcile_postgres_followup_sends, state.db_path, state.environment,
                ),
            )
            assert sorted(results) == [0, 1]
            await scheduler._publish_pending_drafts(reopened)
            await scheduler._publish_pending_drafts(reopened)
            assert connection.execute(
                "SELECT status FROM rflow.outreach_followups WHERE id=%s", (matched_followup,),
            ).fetchone()[0] == "sent"
            assert connection.execute(
                "SELECT current_status FROM rflow.outreach_contacts WHERE id=%s", (matched.contact_id,),
            ).fetchone()[0] == "replied"
            assert connection.execute(
                """SELECT subject,body,provider_message_id,in_reply_to,status
                   FROM rflow.outreach_messages
                   WHERE contact_id=%s AND message_type='followup'""",
                (matched.contact_id,),
            ).fetchall() == [(
                "Fixture", "Fictional draft.", "pg-followup@example.test",
                "pg-origin@example.test", "sent",
            )]
            assert connection.execute(
                "SELECT count(*) FROM rflow.outreach_sync_queue "
                "WHERE entity_id=%s AND event_type='followup_sent'", (matched_followup,),
            ).fetchone()[0] == 1
            fenced_id = await state.add_outbox_item(
                prospect_id=prospect_id, to_email=prospect.email,
                subject="Fixture", body="Fictional note.", send_at="", kind="reply",
            )
            connection.execute(
                """INSERT INTO rflow.outbox_attempts (id,outbox_id,idempotency_key,status)
                   VALUES (%s,%s,%s,'claimed')""",
                ("pg-stale-attempt", fenced_id, "pg-stale-key"),
            )
            connection.execute(
                """INSERT INTO rflow.inbox_reply_reviews (message_id,attempt,outbox_id)
                   VALUES (%s,1,%s)""",
                ("pg-stale-inbound", fenced_id),
            )
            assert not await state.update_outbox_item(
                fenced_id, expected_status="sending", status="sent",
                message_id="pg-stale@example.test", sent_at="2001-01-03T00:00:00",
            )
            assert connection.execute(
                "SELECT status,provider_message_id FROM rflow.outbox_attempts WHERE outbox_id=%s",
                (fenced_id,),
            ).fetchone() == ("claimed", "")
            assert connection.execute(
                "SELECT smtp_result,sent_at FROM rflow.inbox_reply_reviews WHERE outbox_id=%s",
                (fenced_id,),
            ).fetchone() == ("", "")
            assert connection.execute(
                "SELECT COUNT(*) FROM rflow.messages WHERE id=%s", ("outbox-" + fenced_id,),
            ).fetchone()[0] == 0
            connection.execute(
                "UPDATE rflow.outbox SET status='sending' WHERE id=%s", (fenced_id,),
            )
            assert not await state.update_outbox_item(
                fenced_id, expected_status="sending", expected_attempt_id="wrong-attempt",
                status="sent", message_id="stale@example.test",
            )
            assert connection.execute(
                "SELECT smtp_result,sent_at FROM rflow.inbox_reply_reviews WHERE outbox_id=%s",
                (fenced_id,),
            ).fetchone() == ("", "")
            assert await state.update_outbox_item(
                fenced_id, expected_status="sending", expected_attempt_id="pg-stale-attempt",
                status="sent", message_id="confirmed@example.test", sent_at="2001-01-03T00:00:00",
            )
            assert connection.execute(
                "SELECT status,provider_message_id FROM rflow.outbox_attempts WHERE outbox_id=%s",
                (fenced_id,),
            ).fetchone() == ("sent", "confirmed@example.test")
            assert connection.execute(
                "SELECT smtp_result FROM rflow.inbox_reply_reviews WHERE outbox_id=%s", (fenced_id,),
            ).fetchone() == ("sent",)
            orphan = reopened.reserve_first_email("orphan@migration-fixture.example")
            assert reopened.mark_sent(orphan.message_id)
            orphan_followup = connection.execute(
                "SELECT id FROM rflow.outreach_followups WHERE contact_id=%s",
                (orphan.contact_id,),
            ).fetchone()[0]
            assert reopened.claim_followup(orphan_followup, "fixture-worker")
            with pytest.raises(ValueError, match="already belongs"):
                reopened.mark_followup_processed(
                    orphan_followup, "pg-matched-draft", "fixture-worker",
                )
            assert reopened.mark_followup_processed(
                orphan_followup, "pg-orphan-draft", "fixture-worker",
                ("Fixture", "Fictional draft."),
            )
            await scheduler._publish_pending_drafts(reopened)
            assert (await state.get_outbox_item("pg-orphan-draft"))["prospect_id"] == orphan.contact_id
            orphan_prospect_id = await state.add_prospect(Prospect(
                company_id=company_id, email="orphan@migration-fixture.example",
                company=company.name,
            ))
            await scheduler._publish_pending_drafts(reopened)
            assert (await state.get_outbox_item("pg-orphan-draft"))["prospect_id"] == orphan_prospect_id
            for kind in ("sequence", "followup", "reply"):
                item_id = await state.add_outbox_item(
                    prospect_id=prospect_id, to_email=prospect.email,
                    subject="Fixture", body="Fictional note.", send_at="",
                    kind=kind, status="sent", mailbox_id="pg-counter-fixture",
                )
                await state.update_outbox_item(item_id, sent_at="2001-01-03T00:00:00")
            kinds = ("sequence", "followup")
            assert await state.count_outbox_sent_today(
                kind=kinds, since="2001-01-02T00:00:00", mailbox_id="pg-counter-fixture",
            ) == 2
            from rflow.mailboxes import MailboxStore
            assert await MailboxStore(state.db_path).sent_since(
                "pg-counter-fixture", "2001-01-02T00:00:00", kind=kinds,
            ) == 2
            due_before = "2099-01-01T00:00:00"
            previous_due = await state.count_due_cold_outbox(due_before)
            due_followup = await state.add_outbox_item(
                prospect_id=prospect_id, to_email=prospect.email,
                subject="Fixture", body="Fictional note.", send_at="",
                kind="followup", status="approved",
            )
            due_reply = await state.add_outbox_item(
                prospect_id=prospect_id, to_email=prospect.email,
                subject="Fixture", body="Fictional reply.", send_at="",
                kind="reply", status="approved",
            )
            assert await state.count_due_cold_outbox(due_before) == previous_due + 1
            non_cold = await state.get_outbox(
                status="approved", due_before=due_before, limit=500,
                exclude_kind=("sequence", "followup"),
            )
            assert due_reply in {item["id"] for item in non_cold}
            assert due_followup not in {item["id"] for item in non_cold}
            outbox_id = await state.add_outbox_item(
                prospect_id=prospect_id,
                to_email=prospect.email,
                subject="Synthetic pending review",
                body="No email is sent by this fixture.",
                send_at="2026-01-01T00:00:00",
                status="pending_review",
            )
            assert outbox_id
            assert await state.claim_outbox_item(outbox_id) is False
            assert (await state.get_outbox_item(outbox_id))["status"] == "pending_review"

            release_company = Company(
                name="Release Fixture", domain="release-fixture.example",
                website="https://release-fixture.example",
                source="synthetic_fixture", source_url="https://release-fixture.example/about",
            )
            release_company_id = await state.add_company(release_company)
            release_prospect = Prospect(
                company_id=release_company_id, first_name="Casey", last_name="Example",
                email="person@release-fixture.example", email_verified=True,
                email_status="verified", source="synthetic_fixture",
                source_url="https://release-fixture.example/team", company=release_company.name,
            )
            release_prospect_id = await state.add_prospect(release_prospect)
            await state.record_company_profile(
                release_company_id, {"name": release_company.name}, [],
                source="synthetic_fixture", source_url="https://release-fixture.example/about",
            )
            connection.execute(
                "UPDATE rflow.companies SET domain_verified=1 WHERE id=%s", (release_company_id,),
            )
            assert not (await state.get_outreach_context_for_draft(release_prospect_id))["eligible"]
            relaxed = await state.get_outreach_context_for_draft(
                release_prospect_id, require_identity_review=False, require_authorization=False,
            )
            assert relaxed["eligible"], relaxed["blockers"]
            release_id = await state.add_outbox_item(
                prospect_id=release_prospect_id, to_email=release_prospect.email,
                subject="Fixture", body="Fictional note.", send_at="", kind="sequence",
            )
            assert await state.approve_outbox(release_id) == 1
            previous_policy = connection.execute(
                "SELECT sending_enabled,pause_all,manual_approval_required "
                "FROM rflow.send_policy WHERE id=1"
            ).fetchone()
            connection.execute(
                "UPDATE rflow.send_policy SET sending_enabled=1,pause_all=0,"
                "manual_approval_required=1 WHERE id=1"
            )
            try:
                assert not await state.claim_postgres_outbox_for_delivery(release_id)
                other_environment = StateManager(state.db_path, environment="demo")
                assert not await other_environment.claim_postgres_outbox_for_delivery(
                    release_id, require_identity_review=False, require_authorization=False,
                )
                wrong_id = await state.add_outbox_item(
                    prospect_id=release_prospect_id, to_email="other@release-fixture.example",
                    subject="Fixture", body="Fictional note.", send_at="", kind="sequence",
                )
                assert await state.approve_outbox(wrong_id) == 1
                assert not await state.claim_postgres_outbox_for_delivery(
                    wrong_id, require_identity_review=False, require_authorization=False,
                )
                assert await state.reject_outbox_item(wrong_id) == 1
                suppressed_company = await state.add_company(Company(
                    name="Suppressed Fixture", domain="suppressed-fixture.example",
                ))
                suppressed_prospect = await state.add_prospect(Prospect(
                    company_id=suppressed_company, company="Suppressed Fixture",
                    email="person@suppressed-fixture.example", email_verified=True,
                    email_status="verified", source_url="https://suppressed-fixture.example/team",
                ))
                await state.record_company_profile(
                    suppressed_company, {"name": "Suppressed Fixture"}, [],
                    source="synthetic_fixture", source_url="https://suppressed-fixture.example/",
                )
                connection.execute(
                    "UPDATE rflow.companies SET domain_verified=1 WHERE id=%s", (suppressed_company,),
                )
                suppressed_id = await state.add_outbox_item(
                    prospect_id=suppressed_prospect, to_email="person@suppressed-fixture.example",
                    subject="Fixture", body="Fictional note.", send_at="", kind="sequence",
                )
                assert await state.approve_outbox(suppressed_id) == 1
                await state.add_suppression("address", "person@suppressed-fixture.example", "opted_out", "test")
                assert not await state.claim_postgres_outbox_for_delivery(
                    suppressed_id, require_identity_review=False, require_authorization=False,
                )
                connection.execute(
                    """INSERT INTO rflow.outreach_authorizations
                       (email,evidence_json,status,recipient_email,company_id)
                       VALUES (%s,'{}','revoked',%s,%s)""",
                    (release_prospect.email, release_prospect.email, release_company_id),
                )
                assert not await state.claim_postgres_outbox_for_delivery(
                    release_id, require_identity_review=False, require_authorization=False,
                )
                connection.execute(
                    "DELETE FROM rflow.outreach_authorizations WHERE email=%s",
                    (release_prospect.email,),
                )
                relaxed_attempt = await state.claim_postgres_outbox_for_delivery(
                    release_id, require_identity_review=False, require_authorization=False,
                )
                assert relaxed_attempt
                assert await state.release_unsent_outbox_claim(
                    release_id, relaxed_attempt, "fictional pre-send hold",
                )
                await state.verify_outreach_recipient_identity(
                    release_prospect_id,
                    company_source="https://release-fixture.example/about",
                    contact_source="https://release-fixture.example/team",
                )
                connection.execute(
                    """INSERT INTO rflow.outreach_authorizations
                       (email,evidence_json,status,recipient_email,evidence_source,verified_at,
                        expires_at,scope,company_id)
                       VALUES (%s,%s,'verified',%s,'fixture','2000-01-01',
                               '2099-01-01','fixture',%s)""",
                    (release_prospect.email, '{"fixture":true}', release_prospect.email, release_company_id),
                )
                assert not await other_environment.claim_postgres_outbox_for_delivery(release_id)
                first_attempt = await state.claim_postgres_outbox_for_delivery(release_id)
                assert first_attempt
                assert not await state.release_unsent_outbox_claim(
                    release_id, "wrong-attempt", "waiting: rate limit",
                )
                assert (await state.get_outbox_item(release_id))["status"] == "sending"
                assert await state.release_unsent_outbox_claim(
                    release_id, first_attempt, "waiting: rate limit",
                )
                assert (await state.get_outbox_item(release_id))["status"] == "approved"
                second_attempt = await state.claim_postgres_outbox_for_delivery(release_id)
                assert second_attempt and second_attempt != first_attempt
                assert not await state.release_unsent_outbox_claim(
                    release_id, first_attempt, "stale",
                )
                assert not await state.update_outbox_item(
                    release_id, expected_status="sending", expected_attempt_id=first_attempt,
                    status="sent", message_id="stale@example.test",
                )
                assert (await state.get_outbox_item(release_id))["status"] == "sending"
                assert connection.execute(
                    "SELECT id,status,error_code FROM rflow.outbox_attempts WHERE outbox_id=%s",
                    (release_id,),
                ).fetchone() == (second_attempt, "claimed", "")
                assert await state.release_unsent_outbox_claim(
                    release_id, second_attempt, "review", status="pending_review",
                )
                assert not await state.claim_postgres_outbox_for_delivery(release_id)
                assert await state.approve_outbox(release_id) == 1
                third_attempt = await state.claim_postgres_outbox_for_delivery(release_id)
                assert third_attempt and third_attempt not in (first_attempt, second_attempt)
                connection.execute(
                    "UPDATE rflow.outbox SET kind='reply',approved_by='autopilot' WHERE id=%s",
                    (release_id,),
                )
                assert not await state.hold_automatic_inbox_reply(
                    release_id, "fixture", attempt_id=second_attempt,
                )
                assert await state.hold_automatic_inbox_reply(
                    release_id, "fixture", attempt_id=third_attempt,
                )
                assert (await state.get_outbox_item(release_id))["status"] == "pending_review"
                assert await state.approve_outbox(release_id) == 1
                fourth_attempt = await state.claim_postgres_outbox_for_delivery(release_id)
                assert fourth_attempt and fourth_attempt not in (first_attempt, second_attempt, third_attempt)
                assert await state.update_outbox_item(
                    release_id, expected_status="sending", expected_attempt_id=fourth_attempt,
                    status="unknown_delivery",
                )
                assert connection.execute(
                    "SELECT status FROM rflow.outbox_attempts WHERE outbox_id=%s", (release_id,),
                ).fetchone() == ("unknown_delivery",)
                assert not await state.release_unsent_outbox_claim(
                    release_id, fourth_attempt, "stale",
                )
                connection.execute(
                    "UPDATE rflow.outbox SET status='approved' WHERE id=%s", (release_id,),
                )
                assert not await state.claim_postgres_outbox_for_delivery(release_id)
            finally:
                connection.execute(
                    "UPDATE rflow.send_policy SET sending_enabled=%s,pause_all=%s,"
                    "manual_approval_required=%s WHERE id=1", previous_policy,
                )

            recovery_state = state
            demo_state = StateManager(state.db_path, environment="demo")
            stale_id = await recovery_state.add_outbox_item(
                prospect_id="fixture", to_email="stale@example.test", subject="Fixture",
                body="Fictional note.", send_at="", status="sending",
            )
            demo_id = await demo_state.add_outbox_item(
                prospect_id="fixture", to_email="demo@example.test", subject="Fixture",
                body="Fictional note.", send_at="", status="sending",
            )
            unknown_id = await recovery_state.add_outbox_item(
                prospect_id="fixture", to_email="unknown@example.test", subject="Fixture",
                body="Fictional note.", send_at="", status="unknown_delivery",
            )
            connection.execute(
                "UPDATE rflow.outbox SET updated_at='2000-01-01' WHERE id IN (%s,%s)",
                (stale_id, demo_id),
            )
            for attempt, item in (
                ("recovery-stale", stale_id), ("recovery-demo", demo_id),
                ("recovery-unknown", unknown_id),
            ):
                connection.execute(
                    """INSERT INTO rflow.outbox_attempts (id,outbox_id,idempotency_key,status)
                       VALUES (%s,%s,%s,'claimed')""", (attempt, item, "outbox:" + item),
                )
            assert await recovery_state.fail_stale_sending_outbox() >= 1
            assert (await recovery_state.get_outbox_item(stale_id))["status"] == "unknown_delivery"
            assert (await demo_state.get_outbox_item(demo_id))["status"] == "sending"
            assert connection.execute(
                "SELECT id,status FROM rflow.outbox_attempts WHERE id IN (%s,%s,%s) ORDER BY id",
                ("recovery-stale", "recovery-demo", "recovery-unknown"),
            ).fetchall() == [
                ("recovery-demo", "claimed"),
                ("recovery-stale", "unknown_delivery"),
                ("recovery-unknown", "claimed"),
            ]
            reconciled_id = await recovery_state.add_outbox_item(
                prospect_id=release_prospect_id, to_email=release_prospect.email,
                subject="Fixture reconciliation", body="Fictional note.", send_at="",
                status="sending", campaign_id="reconcile-fixture", kind="followup",
            )
            async with recovery_state._connect() as db:
                await db.execute(
                    """INSERT INTO outbox_attempts (id,outbox_id,idempotency_key,status)
                       VALUES (?,?,?,'unknown_delivery')""",
                    ("reconcile-attempt", reconciled_id, "outbox:" + reconciled_id),
                )
                await db.execute(
                    """UPDATE outbox SET status='unknown_delivery',
                       delivery_state='unknown_delivery' WHERE id=?""", (reconciled_id,),
                )
                await db.commit()
            assert await recovery_state.reconcile_unknown_outbox_delivery(
                reconciled_id, outcome="sent",
                evidence="Provider Sent folder checked and matched.", actor="Fixture Operator",
                provider_message_id="<reconciled@example.test>",
                sent_at="2026-01-03T00:00:00+00:00",
            )
            assert connection.execute(
                "SELECT status,provider_message_id FROM rflow.outbox_attempts WHERE outbox_id=%s",
                (reconciled_id,),
            ).fetchone() == ("sent", "<reconciled@example.test>")
            assert connection.execute(
                "SELECT delivery_state,message_id FROM rflow.messages WHERE id=%s",
                ("outbox-" + reconciled_id,),
            ).fetchone() == ("sent", "<reconciled@example.test>")
            reconciliation_audit = connection.execute(
                """SELECT details_json FROM rflow.actions
                   WHERE action_type='outbox_delivery_reconciled'""",
            ).fetchone()
            assert reconciliation_audit
            reconciliation_details = (
                json.loads(reconciliation_audit[0])
                if isinstance(reconciliation_audit[0], str) else reconciliation_audit[0]
            )
            assert reconciliation_details["outbox_id"] == reconciled_id
            assert reconciliation_details["actor"] == "Fixture Operator"

            for key, pool in list(storage.split("pg:" + app_dsn)[0]._pools.items()):
                if key[0] == id(asyncio.get_running_loop()):
                    await pool.close()

        asyncio.run(check_startup_and_crud())

        connection.execute(
            """UPDATE rflow.schema_migrations SET checksum=%s
               WHERE migration_id=%s""",
            ("0" * 64, migration.migration_id),
        )
        with pytest.raises(PostgresMigrationError, match="drifted"):
            apply_postgres_migration(connection, migration)
        connection.execute(
            """UPDATE rflow.schema_migrations SET checksum=%s
               WHERE migration_id=%s""",
            (migration.checksum, migration.migration_id),
        )

        assert connection.execute(
            "SELECT 1 FROM pg_database WHERE datname='rflow_phase6_upgrade_test'"
        ).fetchone() is None
        connection.execute("CREATE DATABASE rflow_phase6_upgrade_test")
        upgrade_dsn = f"host={host} dbname=rflow_phase6_upgrade_test user=postgres"
        with psycopg.connect(upgrade_dsn, autocommit=True) as upgrade_connection:
            baseline30 = build_baseline_migration(30, include_security=False)
            assert apply_postgres_migration(upgrade_connection, baseline30) is True
            assert apply_postgres_migration(upgrade_connection, baseline30) is False
            for from_version in range(30, SCHEMA_VERSION):
                if from_version == 46:
                    upgrade_connection.execute("SET search_path TO rflow, pg_catalog")
                    upgrade_connection.execute(OUTREACH_LEDGER_SCHEMA_SQL, prepare=False)
                if from_version == 50:
                    upgrade_connection.execute(
                        """INSERT INTO rflow.worker_registry
                           (id,environment,last_heartbeat,started_at)
                           VALUES ('fixture-worker','production','fixture','fixture')"""
                    )
                    upgrade_connection.execute(
                        """INSERT INTO rflow.circuit_breakers(id,environment)
                           VALUES ('fixture-breaker','production')"""
                    )
                step = build_incremental_migration(from_version)
                assert apply_postgres_migration(upgrade_connection, step) is True
                assert apply_postgres_migration(upgrade_connection, step) is False

            status = upgrade_connection.execute(
                "SELECT version FROM rflow.schema_status WHERE singleton=TRUE"
            ).fetchone()
            history = upgrade_connection.execute(
                """SELECT migration_id,source_version,checksum
                   FROM rflow.schema_migrations ORDER BY source_version"""
            ).fetchall()
            assert _migration_row(build_incremental_migration(46)) in history
            assert status == (SCHEMA_VERSION,)
            assert len(history) == SCHEMA_VERSION - 29
            upgrade_connection.execute(
                """INSERT INTO rflow.worker_registry(id,environment,last_heartbeat,started_at)
                   VALUES ('fixture-worker','demo','fixture','fixture')"""
            )
            upgrade_connection.execute(
                """INSERT INTO rflow.circuit_breakers(id,environment)
                   VALUES ('fixture-breaker','demo')"""
            )
            assert upgrade_connection.execute(
                "SELECT count(*) FROM rflow.worker_registry WHERE id='fixture-worker'"
            ).fetchone()[0] == 2
            assert upgrade_connection.execute(
                "SELECT count(*) FROM rflow.circuit_breakers WHERE id='fixture-breaker'"
            ).fetchone()[0] == 2
            validate_current_migration_history(
                [(row[0], row[1], row[2]) for row in history],
                SCHEMA_VERSION,
            )
            assert upgrade_connection.execute(
                """SELECT count(*) FROM pg_class c
                   JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE n.nspname='rflow' AND c.relkind='r'
                     AND c.relrowsecurity AND c.relforcerowsecurity"""
            ).fetchone()[0] == len(table_rows)

        connection.execute("CREATE DATABASE rflow_phase6_import_test")
        import_dsn = f"host={host} dbname=rflow_phase6_import_test user=postgres"
        with psycopg.connect(import_dsn, autocommit=True) as import_connection:
            empty_baseline = build_baseline_migration(include_seed_data=False)
            assert apply_postgres_migration(import_connection, empty_baseline) is True
            assert apply_postgres_migration(import_connection, empty_baseline) is False

            source_path = tmp_path / "synthetic-source.sqlite3"
            snapshot_path = tmp_path / "synthetic-current-snapshot.sqlite3"
            state = StateManager(str(source_path))

            async def create_synthetic_snapshot():
                await state.init_db()
                company_id = await state.add_company(Company(
                    name="Fixture Workshop",
                    domain="fixture-workshop.example",
                    website="https://fixture-workshop.example",
                    source="synthetic_fixture",
                    source_url="https://fixture-workshop.example/about",
                ))
                prospect_id = await state.add_prospect(Prospect(
                    company_id=company_id,
                    first_name="Taylor",
                    last_name="Example",
                    email="taylor@fixture-workshop.example",
                    email_verified=True,
                    email_status="verified",
                    source="synthetic_fixture",
                    source_url="https://fixture-workshop.example/team",
                    company="Fixture Workshop",
                ))
                return company_id, prospect_id

            company_id, prospect_id = asyncio.run(create_synthetic_snapshot())
            with sqlite3.connect(source_path) as source_db:
                with sqlite3.connect(snapshot_path) as snapshot_db:
                    source_db.backup(snapshot_db)
                    snapshot_db.execute("PRAGMA journal_mode=DELETE")

            import_connection.execute(
                """CREATE FUNCTION rflow.reject_synthetic_import()
                   RETURNS trigger LANGUAGE plpgsql AS $$
                   BEGIN RAISE EXCEPTION 'synthetic import rollback'; END $$"""
            )
            import_connection.execute(
                """CREATE TRIGGER reject_synthetic_import BEFORE INSERT
                   ON rflow.prospects FOR EACH ROW
                   EXECUTE FUNCTION rflow.reject_synthetic_import()"""
            )
            with pytest.raises(psycopg.errors.RaiseException, match="synthetic import rollback"):
                import_sqlite_snapshot(import_connection, snapshot_path)
            assert import_connection.execute(
                "SELECT count(*) FROM rflow.companies"
            ).fetchone()[0] == 0
            assert import_connection.execute(
                "SELECT count(*) FROM rflow.prospects"
            ).fetchone()[0] == 0
            import_connection.execute(
                "DROP TRIGGER reject_synthetic_import ON rflow.prospects"
            )
            import_connection.execute("DROP FUNCTION rflow.reject_synthetic_import()")

            import_connection.execute(
                """CREATE FUNCTION rflow.alter_synthetic_import()
                   RETURNS trigger LANGUAGE plpgsql AS $$
                   BEGIN NEW.first_name := 'Altered'; RETURN NEW; END $$"""
            )
            import_connection.execute(
                """CREATE TRIGGER alter_synthetic_import BEFORE INSERT
                   ON rflow.prospects FOR EACH ROW
                   EXECUTE FUNCTION rflow.alter_synthetic_import()"""
            )
            with pytest.raises(PostgresImportError, match="Content reconciliation failed for table prospects"):
                import_sqlite_snapshot(import_connection, snapshot_path)
            assert import_connection.execute(
                "SELECT count(*) FROM rflow.companies"
            ).fetchone() == (0,)
            import_connection.execute("DROP TRIGGER alter_synthetic_import ON rflow.prospects")
            import_connection.execute("DROP FUNCTION rflow.alter_synthetic_import()")

            result = import_sqlite_snapshot(import_connection, snapshot_path)
            assert result.table_counts["companies"] == 1
            assert result.table_counts["prospects"] == 1
            assert result.insert_order.index("companies") < result.insert_order.index("prospects")
            assert import_connection.execute(
                "SELECT id FROM rflow.companies"
            ).fetchone()[0] == company_id
            assert import_connection.execute(
                "SELECT id,company_id FROM rflow.prospects"
            ).fetchone() == (prospect_id, company_id)
            assert import_connection.execute(
                "SELECT historical_imported FROM rflow.schema_status WHERE singleton=TRUE"
            ).fetchone()[0] is False
            repeated = import_sqlite_snapshot(import_connection, snapshot_path)
            assert repeated.source_sha256 == result.source_sha256
            assert repeated.table_counts == result.table_counts
            import_connection.execute(
                "UPDATE rflow.companies SET name='synthetic mismatch' WHERE id=%s",
                (company_id,),
            )
            with pytest.raises(PostgresImportError, match="Content reconciliation failed for table companies"):
                import_sqlite_snapshot(import_connection, snapshot_path)
            assert import_connection.execute(
                "SELECT name FROM rflow.companies WHERE id=%s", (company_id,),
            ).fetchone() == ("synthetic mismatch",)
            import_connection.execute(
                "UPDATE rflow.companies SET name='Fixture Workshop' WHERE id=%s", (company_id,),
            )
            import_connection.execute("DELETE FROM rflow.prospects WHERE id=%s", (prospect_id,))
            with pytest.raises(PostgresImportError, match="Row-count reconciliation failed"):
                import_sqlite_snapshot(import_connection, snapshot_path)
            assert import_connection.execute(
                "SELECT count(*) FROM rflow.prospects"
            ).fetchone() == (0,)

        connection.execute("CREATE DATABASE rflow_phase6_legacy_snapshot_test")
        legacy_dsn = f"host={host} dbname=rflow_phase6_legacy_snapshot_test user=postgres"
        with psycopg.connect(legacy_dsn, autocommit=True) as legacy_connection:
            assert apply_postgres_migration(
                legacy_connection, build_baseline_migration(include_seed_data=False),
            )
            legacy_path = tmp_path / "synthetic-v46.sqlite3"
            _legacy_snapshot(legacy_path, 46)
            before = hashlib.sha256(legacy_path.read_bytes()).hexdigest()
            legacy_connection.execute(
                """CREATE FUNCTION rflow.reject_legacy_fixture() RETURNS trigger
                   LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'fixture rollback'; END $$"""
            )
            legacy_connection.execute(
                """CREATE TRIGGER reject_legacy_fixture BEFORE INSERT ON rflow.companies
                   FOR EACH ROW EXECUTE FUNCTION rflow.reject_legacy_fixture()"""
            )
            with pytest.raises(psycopg.errors.RaiseException, match="fixture rollback"):
                import_sqlite_v46_snapshot(legacy_connection, legacy_path)
            assert legacy_connection.execute(
                "SELECT count(*) FROM rflow.companies"
            ).fetchone() == (0,)
            assert hashlib.sha256(legacy_path.read_bytes()).hexdigest() == before
            legacy_connection.execute("DROP TRIGGER reject_legacy_fixture ON rflow.companies")
            legacy_connection.execute("DROP FUNCTION rflow.reject_legacy_fixture()")
            result = import_sqlite_v46_snapshot(legacy_connection, legacy_path)
            assert result.source_schema_version == 46
            assert result.source_sha256 == before == hashlib.sha256(legacy_path.read_bytes()).hexdigest()
            assert result.table_counts["companies"] == 1
            assert legacy_connection.execute(
                "SELECT id,name FROM rflow.companies"
            ).fetchone() == ("fixture", "Fictional company")
            assert legacy_connection.execute(
                "SELECT historical_imported FROM rflow.schema_status WHERE singleton=TRUE"
            ).fetchone() == (False,)
            repeated = import_sqlite_v46_snapshot(legacy_connection, legacy_path)
            assert repeated.source_sha256 == before
            assert repeated.table_counts == result.table_counts
            with sqlite3.connect(legacy_path) as snapshot:
                assert snapshot.execute("PRAGMA user_version").fetchone()[0] == 46

        connection.execute("CREATE DATABASE rflow_phase6_v30_snapshot_test")
        v30_dsn = f"host={host} dbname=rflow_phase6_v30_snapshot_test user=postgres"
        with psycopg.connect(v30_dsn, autocommit=True) as v30_connection:
            assert apply_postgres_migration(
                v30_connection, build_baseline_migration(include_seed_data=False),
            )
            v30_path = tmp_path / "synthetic-v30.sqlite3"
            _legacy_snapshot(v30_path, 30)
            with sqlite3.connect(v30_path) as snapshot:
                snapshot.execute(
                    "INSERT INTO companies(id,name,source) VALUES (?,?,?)",
                    ("demo-company", "Fictional demo", "demo"),
                )
                snapshot.execute(
                    "INSERT INTO prospects(id,company_id,email,source) VALUES (?,?,?,?)",
                    ("demo-prospect", "demo-company", "fixture@example.test", "demo"),
                )
                snapshot.execute(
                    "INSERT INTO outbox(id,prospect_id,to_email,status) VALUES (?,?,?,?)",
                    ("demo-outbox", "demo-prospect", "fixture@example.test", "sent"),
                )
                snapshot.execute(
                    "INSERT INTO suppressions(id,kind,value) VALUES (?,?,?)",
                    ("fixture-suppression", "address", "blocked@example.test"),
                )
            before = hashlib.sha256(v30_path.read_bytes()).hexdigest()
            result = import_sqlite_snapshot(v30_connection, v30_path)
            assert result.source_schema_version == 30
            assert result.source_sha256 == before
            assert v30_connection.execute(
                "SELECT sending_enabled,manual_approval_required,updated_at "
                "FROM rflow.send_policy WHERE id=1"
            ).fetchone() == (0, 1, "1970-01-01 00:00:00")
            for table, row_id in (
                ("companies", "demo-company"), ("prospects", "demo-prospect"),
                ("outbox", "demo-outbox"),
            ):
                assert v30_connection.execute(
                    f"SELECT environment FROM rflow.{table} WHERE id=%s", (row_id,),
                ).fetchone() == ("demo",)
            assert v30_connection.execute(
                "SELECT kind,value FROM rflow.suppressions WHERE id='fixture-suppression'"
            ).fetchone() == ("address", "blocked@example.test")
            time.sleep(1.1)
            repeated = import_sqlite_snapshot(v30_connection, v30_path)
            assert repeated.source_sha256 == before == hashlib.sha256(v30_path.read_bytes()).hexdigest()
            assert repeated.table_counts == result.table_counts
            assert v30_connection.execute(
                "SELECT historical_imported FROM rflow.schema_status WHERE singleton=TRUE"
            ).fetchone() == (False,)

        connection.execute("CREATE DATABASE rflow_phase6_component_import_test")
        component_dsn = f"host={host} dbname=rflow_phase6_component_import_test user=postgres"
        with psycopg.connect(component_dsn, autocommit=True) as component_connection:
            assert apply_postgres_migration(
                component_connection, build_baseline_migration(include_seed_data=False),
            )
            component_source = tmp_path / "synthetic-component.sqlite3"
            component_snapshot = tmp_path / "synthetic-component-snapshot.sqlite3"
            ledger_source = OutreachLedger(str(component_source))
            reservation = ledger_source.reserve_first_email("import@example.test")
            assert reservation.success
            assert ledger_source.suppress("blocked@example.test", "fixture")
            limiter_source = RateLimiter(str(component_source), min_delay_seconds=0)
            limiter_source.record_send("sender@example.test", "example.test")
            with sqlite3.connect(component_source) as component_db:
                with sqlite3.connect(component_snapshot) as component_copy:
                    component_db.backup(component_copy)
                    component_copy.execute("PRAGMA journal_mode=DELETE")

            old_queue = tmp_path / "synthetic-old-queue.sqlite3"
            with sqlite3.connect(old_queue) as queue_db:
                queue_db.executescript("""
                    CREATE TABLE outreach_sync_queue (
                        id TEXT PRIMARY KEY, event_type TEXT NOT NULL, entity_type TEXT NOT NULL,
                        entity_id TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}',
                        status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
                        last_attempt_at TIMESTAMP, next_retry_at TIMESTAMP, error_message TEXT DEFAULT '',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, synced_at TIMESTAMP
                    );
                    INSERT INTO outreach_sync_queue(id,event_type,entity_type,entity_id)
                    VALUES ('fixture-event','event','contact','fixture');
                """)

            components = {
                "ledger": component_snapshot,
                "sync_queue": old_queue,
                "rate_limiter": component_snapshot,
            }
            with pytest.raises(PostgresImportError, match="does not exist"):
                import_sqlite_snapshot(
                    component_connection, snapshot_path,
                    component_snapshots={"ledger": tmp_path / "missing.sqlite3"},
                )
            component_link = tmp_path / "component-link.sqlite3"
            component_link.symlink_to(component_snapshot)
            with pytest.raises(PostgresImportError, match="must not be a symlink"):
                import_sqlite_snapshot(
                    component_connection, snapshot_path,
                    component_snapshots={"ledger": component_link},
                )
            with pytest.raises(PostgresImportError, match="missing table"):
                import_sqlite_snapshot(
                    component_connection, snapshot_path,
                    component_snapshots={"sync_queue": component_snapshot},
                )
            negative_snapshot = tmp_path / "negative-counter.sqlite3"
            with sqlite3.connect(component_snapshot) as component_db:
                with sqlite3.connect(negative_snapshot) as negative_db:
                    component_db.backup(negative_db)
                    negative_db.execute("PRAGMA journal_mode=DELETE")
                    negative_db.execute("UPDATE rate_limit_counters SET count=-1")
            with pytest.raises(PostgresImportError, match="invalid rate-limit counters"):
                import_sqlite_snapshot(
                    component_connection, snapshot_path,
                    component_snapshots={"rate_limiter": negative_snapshot},
                )
            invalid_main = tmp_path / "synthetic-invalid-main.sqlite3"
            with sqlite3.connect(snapshot_path) as snapshot_db:
                with sqlite3.connect(invalid_main) as invalid_db:
                    snapshot_db.backup(invalid_db)
                    invalid_db.execute("PRAGMA journal_mode=DELETE")
                    invalid_db.execute(
                        """INSERT INTO rate_limit_counters
                           (id,counter_type,counter_key,date,count)
                           VALUES ('fixture','global','all','2000-01-01',?)""",
                        ("invalid",),
                    )
            with pytest.raises(PostgresImportError, match="invalid rate-limit counters"):
                import_sqlite_snapshot(component_connection, invalid_main)
            conflict_snapshot = tmp_path / "synthetic-conflict.sqlite3"
            with sqlite3.connect(snapshot_path) as snapshot_db:
                with sqlite3.connect(conflict_snapshot) as conflict_db:
                    snapshot_db.backup(conflict_db)
                    conflict_db.execute("PRAGMA journal_mode=DELETE")
                    conflict_db.execute(
                        """INSERT INTO outreach_contacts(id,normalized_email,original_email)
                           VALUES (?,?,?)""",
                        (reservation.contact_id, "import@example.test", "import@example.test"),
                    )
            with pytest.raises(PostgresImportError, match="Conflicting or invalid rows"):
                import_sqlite_snapshot(
                    component_connection, conflict_snapshot, component_snapshots=components,
                )
            assert component_connection.execute(
                "SELECT count(*) FROM rflow.companies"
            ).fetchone()[0] == 0
            assert component_connection.execute(
                "SELECT count(*) FROM rflow.outreach_contacts"
            ).fetchone()[0] == 0

            from rflow import postgres_import
            original_hash = postgres_import._snapshot_sha256
            hash_calls = 0
            sidecar = component_snapshot.with_name(component_snapshot.name + "-wal")

            def create_sidecar_during_import(path):
                nonlocal hash_calls
                digest = original_hash(path)
                if path == component_snapshot:
                    hash_calls += 1
                    if hash_calls == 3:
                        sidecar.touch()
                return digest

            with monkeypatch.context() as patch:
                patch.setattr(postgres_import, "_snapshot_sha256", create_sidecar_during_import)
                with pytest.raises(PostgresImportError, match="gained a sidecar"):
                    import_sqlite_snapshot(
                        component_connection, snapshot_path, component_snapshots=components,
                    )
            sidecar.unlink()
            assert component_connection.execute(
                "SELECT count(*) FROM rflow.companies"
            ).fetchone()[0] == 0
            assert component_connection.execute(
                "SELECT count(*) FROM rflow.outreach_contacts"
            ).fetchone()[0] == 0

            result = import_sqlite_snapshot(
                component_connection, snapshot_path, component_snapshots=components,
            )
            assert result.table_counts["outreach_contacts"] == 1
            assert result.table_counts["outreach_messages"] == 1
            assert result.table_counts["outreach_events"] == 2
            assert result.table_counts["outreach_suppressions"] == 1
            assert result.table_counts["outreach_sync_queue"] == 1
            assert result.table_counts["rate_limit_counters"] == 3
            assert set(result.component_sha256) == set(components)
            assert result.component_sha256["ledger"] == result.component_sha256["rate_limiter"]
            assert component_connection.execute(
                "SELECT claim_token,claim_expires_at FROM rflow.outreach_sync_queue"
            ).fetchone() == (None, None)
            assert component_connection.execute(
                "SELECT historical_imported FROM rflow.schema_status WHERE singleton=TRUE"
            ).fetchone()[0] is False
            component_connection.execute(
                "UPDATE rflow.rate_limit_counters SET last_action_at='2000-01-01'"
            )
            from rflow.agents.sender import Sender
            sender = object.__new__(Sender)
            sender.state = SimpleNamespace(
                db_path=f"pg:host={host} dbname=rflow_phase6_component_import_test user=rflow_app",
            )
            sender.config = SimpleNamespace(
                persona=SimpleNamespace(email="sender@example.test"),
                channels=SimpleNamespace(email=SimpleNamespace(max_hourly_sends=5)),
            )
            provider = SimpleNamespace(identity=SimpleNamespace(address="SENDER@example.test"))
            item = {"to_email": "recipient@EXAMPLE.test"}
            allowed, _ = asyncio.run(sender._reserve_postgres_rate_slot(provider, None, item, 50))
            assert allowed
            assert component_connection.execute(
                "SELECT count(*) FROM rflow.rate_limit_counters WHERE counter_type='hour_attempt'"
            ).fetchone() == (1,)
            allowed, reason = asyncio.run(sender._reserve_postgres_rate_slot(provider, None, item, 50))
            assert not allowed and "delay" in reason
            assert component_connection.execute(
                """SELECT count FROM rflow.rate_limit_counters
                   WHERE counter_type='sender' AND counter_key='sender@example.test'"""
            ).fetchone()[0] == 2
            assert not asyncio.run(sender._reserve_postgres_rate_slot(
                provider, None, {"to_email": "invalid"}, 50,
            ))[0]
            holds = []

            async def note_hold(reason):
                holds.append(reason)

            sender.state.note_sends_held = note_hold

            async def check_rate_outcomes():
                assert await sender._record_postgres_rate_result(True)
                assert await sender._record_postgres_rate_result(False)
                assert await sender._record_postgres_rate_result(False)
                assert not await sender._record_postgres_rate_result(False)

            asyncio.run(check_rate_outcomes())
            assert holds == ["Rate limiter paused after delivery failures"]
            assert RateLimiter(sender.state.db_path).is_paused()
    finally:
        connection.close()
