"""Network-isolated restore and migration rehearsal for the canonical v43 backup.

Run explicitly with:
RUN_ISOLATED_POSTGRES_BACKUP_REHEARSAL=1 python3 -m pytest -q -s \
    tests/test_postgres_backup_rehearsal.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

import rflow.postgres_backend as postgres_backend
from rflow.postgres_schema import (
    _sqlite_schema,
    compile_postgres_v43_to_v44,
    compile_postgres_v44_to_v45,
    compile_postgres_v45_to_v46,
)
from rflow.state import MIGRATIONS

ARTIFACT = Path(
    "/opt/rflow/backups/db/postgres/"
    "pg_rflow_dev_20261205_184201.dump"
)
RUN_REHEARSAL = os.environ.get("RUN_ISOLATED_POSTGRES_BACKUP_REHEARSAL") == "1"

pytestmark = pytest.mark.skipif(
    not RUN_REHEARSAL,
    reason="set RUN_ISOLATED_POSTGRES_BACKUP_REHEARSAL=1 for the isolated restore",
)


def _run(*args: str, input_text: str | None = None, check: bool = True):
    return subprocess.run(
        args,
        input=input_text,
        check=check,
        capture_output=True,
        text=True,
    )


def _psql(container: str, database: str, sql: str):
    return _run(
        "docker", "exec", "--user", "postgres", container,
        "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
        "-d", database, "-A", "-t", "-F", "\t", "-c", sql,
    )


def _table_counts(
    container: str, database: str = "rflow_restore",
) -> dict[str, int]:
    result = _psql(
        container,
        database,
        """
        DO $$
        DECLARE item record; row_count bigint;
        BEGIN
            FOR item IN
                SELECT tablename FROM pg_tables
                WHERE schemaname='rflow' ORDER BY tablename
            LOOP
                EXECUTE format('SELECT count(*) FROM rflow.%I', item.tablename)
                    INTO row_count;
                RAISE NOTICE 'RFLOW_AGGREGATE:%:%', item.tablename, row_count;
            END LOOP;
        END $$;
        """,
    )
    counts = {}
    for line in result.stderr.splitlines():
        marker = "RFLOW_AGGREGATE:"
        if marker in line:
            table, count = line.split(marker, 1)[1].split(":", 1)
            counts[table] = int(count)
    if not counts:
        raise AssertionError("isolated restore produced no aggregate table counts")
    return counts


def _lines(
    container: str, query: str, database: str = "rflow_restore",
) -> set[str]:
    output = _psql(container, database, query).stdout
    return {line for line in output.splitlines() if line}


def _expected_schema():
    source = _sqlite_schema(len(MIGRATIONS))
    try:
        tables = {
            name for (name,) in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }
        columns = {
            f"{table}.{row[1]}"
            for table in tables
            for row in source.execute(f'PRAGMA table_info("{table}")')
        }
        columns.update(f"{table}.rflow_rowid" for table in tables)
        indexes = {
            name for (name,) in source.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
            )
        }
    finally:
        source.close()

    tables.add("schema_status")
    required_constraints = set().union(*(
        value for name, value in vars(postgres_backend).items()
        if name.startswith("REQUIRED_") and name.endswith("_CONSTRAINTS")
    ))
    return tables, columns, indexes, required_constraints


def _schema_gaps(
    container: str, database: str = "rflow_restore",
) -> dict[str, list[str]]:
    expected_tables, expected_columns, expected_indexes, expected_constraints = (
        _expected_schema()
    )
    actual_tables = _lines(
        container,
        "SELECT tablename FROM pg_tables WHERE schemaname='rflow' ORDER BY tablename",
        database,
    )
    actual_columns = _lines(
        container,
        "SELECT table_name || '.' || column_name FROM information_schema.columns "
        "WHERE table_schema='rflow'",
        database,
    )
    actual_indexes = _lines(
        container,
        "SELECT indexname FROM pg_indexes WHERE schemaname='rflow'",
        database,
    )
    actual_constraints = _lines(
        container,
        "SELECT constraint_name FROM information_schema.table_constraints "
        "WHERE constraint_schema='rflow'",
        database,
    )
    expected_import_tables = {
        "contacts", "contact_addresses", "reconciliation_queue",
        "legacy_import_runs", "legacy_lead_imports", "legacy_outreach_events",
        "legacy_messages", "legacy_source_map", "sent_notifications",
        "decision_maker_evidence", "draft_authorizations", "prospect_scores",
    }
    expected_policies = {
        f"{table}.{policy}"
        for table in expected_tables
        for policy in ("rflow_app_access", "rflow_owner_access")
    } | {f"{table}.rflow_import_access" for table in expected_import_tables}
    actual_policies = _lines(
        container,
        "SELECT tablename || '.' || policyname FROM pg_policies "
        "WHERE schemaname='rflow'",
        database,
    )
    actual_rls = _lines(
        container,
        "SELECT relation.relname FROM pg_class relation "
        "JOIN pg_namespace namespace ON namespace.oid=relation.relnamespace "
        "WHERE namespace.nspname='rflow' AND relation.relkind='r' "
        "AND relation.relrowsecurity AND relation.relforcerowsecurity",
        database,
    )
    return {
        "tables": sorted(expected_tables - actual_tables),
        "columns": sorted(expected_columns - actual_columns),
        "indexes": sorted(expected_indexes - actual_indexes),
        "constraints": sorted(expected_constraints - actual_constraints),
        "policies": sorted(expected_policies - actual_policies),
        "rls": sorted(expected_tables - actual_rls),
    }


def _version_state(
    container: str, database: str = "rflow_restore",
) -> tuple[int, bool]:
    result = _psql(
        container,
        database,
        "SELECT version || E'\\t' || historical_imported "
        "FROM rflow.schema_status WHERE singleton=TRUE",
    )
    version, imported = result.stdout.strip().split("\t")
    return int(version), imported.lower() == "true"


def test_canonical_postgres_v43_backup_migration_rehearsal():
    docker = shutil.which("docker")
    if not docker:
        pytest.fail("Docker is required for the network-isolated PostgreSQL 16 rehearsal")
    artifact = ARTIFACT.resolve(strict=True)
    if artifact != ARTIFACT or not artifact.is_file():
        pytest.fail("the approved PostgreSQL backup path must resolve to the exact artifact")
    _run(docker, "image", "inspect", "postgres:16-alpine")

    container = f"rflow-pg16-rehearsal-{uuid.uuid4().hex[:12]}"
    created = False
    try:
        _run(
            docker, "run", "--detach", "--name", container, "--network", "none",
            "--pull=never", "--memory=1g", "--pids-limit=256",
            "--tmpfs", "/var/lib/postgresql/data:rw,nosuid,size=1g",
            "--mount", f"type=bind,source={artifact},target=/backup.dump,readonly",
            "--env", "POSTGRES_HOST_AUTH_METHOD=trust",
            "--env", "POSTGRES_INITDB_ARGS=--auth-local=trust",
            "postgres:16-alpine",
        )
        created = True
        network = _run(
            docker, "inspect", "--format", "{{.HostConfig.NetworkMode}}", container
        ).stdout.strip()
        if network != "none":
            pytest.fail("isolated PostgreSQL container is not network-disabled")

        ready = False
        for _ in range(120):
            probe = _run(
                docker, "exec", "--user", "postgres", container,
                "pg_isready", "-U", "postgres", "-d", "postgres", check=False,
            )
            if probe.returncode == 0:
                time.sleep(1)
                stable = _run(
                    docker, "exec", "--user", "postgres", container,
                    "psql", "-X", "-U", "postgres", "-d", "postgres",
                    "-A", "-t", "-c", "SELECT 1", check=False,
                )
                if stable.returncode == 0 and stable.stdout.strip() == "1":
                    ready = True
                    break
            time.sleep(0.25)
        if not ready:
            pytest.fail("isolated PostgreSQL 16 container did not become ready")

        roles_and_database = """
        CREATE ROLE rflow_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
        CREATE ROLE rflow_migrator NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
        CREATE ROLE rflow_app LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
        CREATE ROLE rflow_authorizer LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
        """
        _psql(container, "postgres", roles_and_database)
        _psql(container, "postgres", "CREATE DATABASE rflow_restore")
        _run(
            docker, "exec", "--user", "postgres", container,
            "pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
            "-U", "postgres", "-d", "rflow_restore", "/backup.dump",
        )

        initial_version, initial_imported = _version_state(container)
        initial_counts = _table_counts(container)
        if initial_version != 43:
            pytest.fail(f"expected backup schema v43, found v{initial_version}")

        migration_chain = (
            compile_postgres_v43_to_v44(),
            compile_postgres_v44_to_v45(),
            compile_postgres_v45_to_v46(),
        )
        failed_migration = None
        for upgrade in migration_chain:
            result = _run(
                docker, "exec", "-i", "--user", "postgres", container,
                "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
                "-d", "rflow_restore", "-f", "-",
                input_text=upgrade.sql,
                check=False,
            )
            if result.returncode:
                relevant = [
                    line.strip() for line in result.stderr.splitlines()
                    if "R FLOW v" in line or "ERROR:" in line
                ]
                failed_migration = {
                    "target_version": upgrade.source_version,
                    "diagnostic": relevant[-1] if relevant else
                        f"psql exited with status {result.returncode}",
                }
                break

        final_version, final_imported = _version_state(container)
        final_counts = _table_counts(container)
        gaps = _schema_gaps(container)
        preserved_existing_counts = all(
            final_counts.get(table) == count
            for table, count in initial_counts.items()
        )
        if not preserved_existing_counts:
            pytest.fail("a migration changed an existing table's aggregate row count")
        if failed_migration and (
            final_version != initial_version or final_imported != initial_imported
        ):
            pytest.fail("failed migration changed schema status despite transaction rollback")

        summary = {
            "artifact": artifact.name,
            "container_image": "postgres:16-alpine",
            "network_mode": network,
            "storage": "temporary tmpfs; source backup bind-mounted read-only",
            "initial_schema_version": initial_version,
            "initial_historical_imported": initial_imported,
            "initial_table_counts": initial_counts,
            "migration_failure": failed_migration,
            "final_schema_version": final_version,
            "final_historical_imported": final_imported,
            "final_table_counts": final_counts,
            "existing_table_counts_preserved": preserved_existing_counts,
            "v46_schema_gaps": gaps,
            "data_integrity_verified": False,
            "application_invariants_verified": False,
        }
        print(json.dumps(summary, sort_keys=True))
    finally:
        if created:
            removed = _run(docker, "rm", "--force", container, check=False)
            if removed.returncode:
                raise RuntimeError("failed to remove the isolated PostgreSQL rehearsal container")
