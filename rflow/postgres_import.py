"""Fail-closed rehearsal import of a closed SQLite snapshot."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rflow.postgres_migrations import (
    PostgresMigrationError,
    validate_current_migration_history,
)
from rflow.postgres_schema import SCHEMA_NAME, SCHEMA_VERSION, _migration_statements
from rflow.state import MIGRATIONS


class PostgresImportError(RuntimeError):
    """A SQLite snapshot or PostgreSQL target is unsafe for import."""


@dataclass(frozen=True)
class PostgresImportResult:
    source_sha256: str
    table_counts: dict[str, int]
    insert_order: tuple[str, ...]
    source_schema_version: int
    component_sha256: dict[str, str] = field(default_factory=dict)


_COMPONENT_TABLES = {
    "ledger": (
        "outreach_contacts", "outreach_messages", "outreach_events",
        "outreach_suppressions", "outreach_followups", "outreach_followup_draft_queue",
    ),
    "sync_queue": ("outreach_sync_queue",),
    "rate_limiter": ("rate_limit_counters", "rate_limit_state"),
}
_OPTIONAL_COMPONENT_COLUMNS = {
    "outreach_sync_queue": {"claim_token", "claim_expires_at"},
}
_REHEARSED_UPGRADE_TARGET_VERSION = 55
_UNKNOWN_POLICY_SEED_TIME = "1970-01-01 00:00:00"
_V31_POLICY_SEED = "INSERT OR IGNORE INTO send_policy(id) VALUES (1);"


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _snapshot_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source_file:
        for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_only_snapshot(
    path: Path, *, require_current_version: bool = True,
) -> tuple[sqlite3.Connection, str]:
    requested = Path(path)
    if requested.is_symlink():
        raise PostgresImportError("SQLite snapshot must not be a symlink.")
    try:
        resolved = requested.resolve(strict=True)
    except FileNotFoundError as exc:
        raise PostgresImportError("SQLite snapshot does not exist.") from exc
    if not resolved.is_file():
        raise PostgresImportError("SQLite snapshot must be a regular file.")
    for suffix in ("-wal", "-shm", "-journal"):
        if resolved.with_name(resolved.name + suffix).exists():
            raise PostgresImportError(
                "SQLite snapshot has a sidecar file; use a closed, checkpointed snapshot."
            )

    snapshot_hash = _snapshot_sha256(resolved)
    uri = resolved.as_uri() + "?mode=ro&immutable=1"
    source = sqlite3.connect(uri, uri=True)
    ready = False
    try:
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        checks = [row[0] for row in source.execute("PRAGMA quick_check")]
        if checks != ["ok"]:
            raise PostgresImportError("SQLite snapshot failed PRAGMA quick_check.")
        if (require_current_version
                and source.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION):
            raise PostgresImportError(
                f"SQLite snapshot must be schema version {SCHEMA_VERSION}."
            )
        if source.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise PostgresImportError("SQLite snapshot contains foreign-key violations.")
        ready = True
        return source, snapshot_hash
    finally:
        if not ready:
            source.close()


def _source_tables(source: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in source.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def _upgrade_snapshot_copy(
    source: sqlite3.Connection,
) -> tuple[sqlite3.Connection, tempfile.TemporaryDirectory | None, int]:
    """Upgrade v30+ only on a private disposable copy, never on the source."""
    version = source.execute("PRAGMA user_version").fetchone()[0]
    if not 30 <= version <= SCHEMA_VERSION:
        raise PostgresImportError(
            f"SQLite snapshot must be schema version 30 through {SCHEMA_VERSION}."
        )
    if version == SCHEMA_VERSION:
        return source, None, version
    if SCHEMA_VERSION != _REHEARSED_UPGRADE_TARGET_VERSION:
        raise PostgresImportError(
            "Legacy snapshot upgrade is unavailable until the new migration chain is verified."
        )

    directory = tempfile.TemporaryDirectory(prefix="rflow-import-")
    copy = None
    ready = False
    try:
        copy = sqlite3.connect(Path(directory.name) / "snapshot.sqlite3")
        source.backup(copy)
        copy.execute("BEGIN IMMEDIATE")
        for target in range(version + 1, SCHEMA_VERSION + 1):
            policy_seed_replaced = False
            for statement in _migration_statements(MIGRATIONS[target - 1]):
                if target == 31 and statement.strip() == _V31_POLICY_SEED:
                    copy.execute(
                        "INSERT OR IGNORE INTO send_policy(id,updated_at) VALUES (1,?)",
                        (_UNKNOWN_POLICY_SEED_TIME,),
                    )
                    policy_seed_replaced = True
                else:
                    copy.execute(statement)
            if target == 31 and not policy_seed_replaced:
                raise PostgresImportError("The v31 policy seed has changed; refusing upgrade.")
            copy.execute(f"PRAGMA user_version = {target}")
        if copy.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise PostgresImportError("Upgraded snapshot contains foreign-key violations.")
        if [row[0] for row in copy.execute("PRAGMA quick_check")] != ["ok"]:
            raise PostgresImportError("Upgraded snapshot failed PRAGMA quick_check.")
        copy.commit()
        copy.execute("PRAGMA query_only=ON")
        copy.execute("BEGIN")
        ready = True
        return copy, directory, version
    except sqlite3.Error as exc:
        raise PostgresImportError("SQLite snapshot could not be upgraded safely.") from exc
    finally:
        if not ready:
            if copy is not None:
                copy.close()
            directory.cleanup()


def _source_insert_order(
    source: sqlite3.Connection,
    tables: list[str],
) -> tuple[str, ...]:
    table_set = set(tables)
    dependencies: dict[str, set[str]] = {table: set() for table in tables}
    for table in tables:
        for row in source.execute(f"PRAGMA foreign_key_list({_quote_identifier(table)})"):
            parent = row[2]
            if parent in table_set and parent != table:
                dependencies[table].add(parent)

    ordered: list[str] = []
    while dependencies:
        ready = sorted(
            table for table, parents in dependencies.items()
            if not parents.intersection(dependencies)
        )
        if not ready:
            raise PostgresImportError(
                "SQLite schema has cyclic table dependencies; refusing import."
            )
        ordered.extend(ready)
        for table in ready:
            dependencies.pop(table)
    return tuple(ordered)


def _source_columns(source: sqlite3.Connection, table: str) -> list[str]:
    return [
        row[1]
        for row in source.execute(f"PRAGMA table_info({_quote_identifier(table)})")
    ]


def _validate_rate_counters(source: sqlite3.Connection) -> None:
    if source.execute(
        "SELECT 1 FROM rate_limit_counters "
        "WHERE typeof(count) != 'integer' OR count < 0 LIMIT 1"
    ).fetchone():
        raise PostgresImportError("SQLite snapshot has invalid rate-limit counters.")


def _source_order_by(source: sqlite3.Connection, table: str, columns: list[str]) -> str:
    primary_key = sorted(
        (
            (row[5], row[1])
            for row in source.execute(f"PRAGMA table_info({_quote_identifier(table)})")
            if row[5]
        )
    )
    order_columns = [column for _, column in primary_key] or columns
    return ", ".join(_quote_identifier(column) for column in order_columns)


def _verify_target(connection: Any, source: sqlite3.Connection, tables: list[str]) -> bool:
    role = connection.execute(
        """SELECT current_user, roles.rolsuper,
                  pg_has_role(current_user, 'rflow_owner', 'MEMBER')
           FROM pg_roles AS roles WHERE roles.rolname=current_user"""
    ).fetchone()
    if not role or not (role[1] or role[2]):
        raise PostgresImportError(
            "Import connection must be a superuser or a member of rflow_owner."
        )
    if connection.execute(
        "SELECT to_regnamespace(%s) IS NOT NULL", (SCHEMA_NAME,),
    ).fetchone()[0] is not True:
        raise PostgresImportError("Target rflow schema is missing.")

    status = connection.execute(
        f"SELECT version,historical_imported FROM {SCHEMA_NAME}.schema_status "
        "WHERE singleton=TRUE"
    ).fetchone()
    if status != (SCHEMA_VERSION, False):
        raise PostgresImportError(
            f"Target must be v{SCHEMA_VERSION} with historical_imported still false."
        )
    history = connection.execute(
        f"SELECT migration_id,source_version,checksum FROM {SCHEMA_NAME}.schema_migrations"
    ).fetchall()
    try:
        validate_current_migration_history(
            [(row[0], int(row[1]), row[2]) for row in history],
            SCHEMA_VERSION,
        )
    except PostgresMigrationError as exc:
        raise PostgresImportError("Target migration history is invalid.") from exc

    target_tables = {
        row[0]
        for row in connection.execute(
            """SELECT table_name FROM information_schema.tables
               WHERE table_schema=%s AND table_type='BASE TABLE'
                 AND table_name NOT IN ('schema_status','schema_migrations')""",
            (SCHEMA_NAME,),
        ).fetchall()
    }
    if target_tables != set(tables):
        raise PostgresImportError(
            f"Target application table inventory does not match SQLite v{SCHEMA_VERSION}."
        )

    populated = False
    for table in tables:
        source_columns = _source_columns(source, table)
        target_columns = {
            row[0]
            for row in connection.execute(
                """SELECT column_name FROM information_schema.columns
                   WHERE table_schema=%s AND table_name=%s""",
                (SCHEMA_NAME, table),
            ).fetchall()
        }
        if target_columns != set(source_columns) | {"rflow_rowid"}:
            raise PostgresImportError(f"Target column inventory differs for table {table}.")
        exists = connection.execute(
            f"SELECT EXISTS (SELECT 1 FROM {SCHEMA_NAME}.{_quote_identifier(table)} LIMIT 1)"
        ).fetchone()[0]
        populated = populated or exists
    return populated


def _reconcile_content(
    connection: Any,
    source: sqlite3.Connection,
    components: dict[str, tuple[sqlite3.Connection, str, Path]],
    tables: list[str],
    batch_size: int,
) -> None:
    """Compare complete typed row multisets, including repeated identical rows."""
    for table in tables:
        columns = _source_columns(source, table)
        column_sql = ", ".join(_quote_identifier(column) for column in columns)
        target = f"{SCHEMA_NAME}.{_quote_identifier(table)}"
        connection.execute(
            f"CREATE TEMP TABLE rflow_reconcile ON COMMIT DROP AS "
            f"SELECT {column_sql} FROM {target} WITH NO DATA"
        )
        sources = [source] + [
            component_source
            for component, (component_source, _, _) in components.items()
            if table in _COMPONENT_TABLES[component]
        ]
        for table_source in sources:
            source_columns = _source_columns(table_source, table)
            source_sql = ", ".join(_quote_identifier(column) for column in source_columns)
            placeholders = ", ".join("%s" for _ in source_columns)
            cursor = table_source.execute(f"SELECT {source_sql} FROM {_quote_identifier(table)}")
            with connection.cursor() as target_cursor:
                while rows := cursor.fetchmany(batch_size):
                    target_cursor.executemany(
                        f"INSERT INTO rflow_reconcile ({source_sql}) VALUES ({placeholders})",
                        rows,
                    )
        difference = connection.execute(
            f"""SELECT EXISTS (
                    (SELECT {column_sql} FROM {target}
                     EXCEPT ALL SELECT {column_sql} FROM rflow_reconcile)
                    UNION ALL
                    (SELECT {column_sql} FROM rflow_reconcile
                     EXCEPT ALL SELECT {column_sql} FROM {target})
                )"""
        ).fetchone()[0]
        connection.execute("DROP TABLE rflow_reconcile")
        if difference:
            raise PostgresImportError(f"Content reconciliation failed for table {table}.")


def _verify_isolated_test_connection(connection: Any) -> None:
    host = getattr(connection.info, "host", None)
    database = getattr(connection.info, "dbname", None)
    if not isinstance(host, str):
        raise PostgresImportError("SQLite snapshot import is restricted to isolated local tests.")
    socket_path = Path(host)
    if (
        not socket_path.is_absolute()
        or socket_path.parent != Path("/tmp")
        or not socket_path.name.startswith("rflow-phase6-pg17-")
        or socket_path.is_symlink()
        or not isinstance(database, str)
        or not database.startswith("rflow_phase6_")
    ):
        raise PostgresImportError("SQLite snapshot import is restricted to isolated local tests.")
    local_socket, version_num = connection.execute(
        "SELECT inet_server_addr() IS NULL, current_setting('server_version_num')::integer"
    ).fetchone()
    if not local_socket or version_num // 10000 != 17:
        raise PostgresImportError(
            "SQLite snapshot import requires a local PostgreSQL 17 test socket."
        )


def import_sqlite_snapshot(
    connection: Any,
    snapshot_path: str | Path,
    *,
    batch_size: int = 1000,
    component_snapshots: dict[str, str | Path] | None = None,
) -> PostgresImportResult:
    """Rehearse a closed SQLite snapshot and optional separate stores locally."""
    if batch_size < 1:
        raise ValueError("batch_size must be positive.")
    _verify_isolated_test_connection(connection)
    original, initial_hash = _read_only_snapshot(
        Path(snapshot_path), require_current_version=False,
    )
    source = original
    temporary = None
    components: dict[str, tuple[sqlite3.Connection, str, Path]] = {}
    try:
        source, temporary, source_version = _upgrade_snapshot_copy(original)
        tables = _source_tables(source)
        insert_order = _source_insert_order(source, tables)
        if "rate_limit_counters" in tables:
            _validate_rate_counters(source)
        table_counts = {
            table: int(source.execute(
                f"SELECT COUNT(*) FROM {_quote_identifier(table)}"
            ).fetchone()[0])
            for table in tables
        }
        for component, path in (component_snapshots or {}).items():
            if component not in _COMPONENT_TABLES:
                raise PostgresImportError(f"Unknown SQLite snapshot component: {component}.")
            component_source, digest = _read_only_snapshot(
                Path(path), require_current_version=False,
            )
            resolved = Path(path).resolve(strict=True)
            components[component] = (component_source, digest, resolved)
            if resolved == Path(snapshot_path).resolve(strict=True):
                raise PostgresImportError("A component snapshot cannot be the main snapshot.")
            available_tables = set(_source_tables(component_source))
            for table in _COMPONENT_TABLES[component]:
                if table not in available_tables or table not in tables:
                    raise PostgresImportError(f"Component {component} is missing table {table}.")
                actual = set(_source_columns(component_source, table))
                expected = set(_source_columns(source, table))
                optional = _OPTIONAL_COMPONENT_COLUMNS.get(table, set())
                if actual - expected or expected - actual - optional:
                    raise PostgresImportError(
                        f"Component {component} has incompatible columns for {table}."
                    )
                if table == "rate_limit_counters":
                    _validate_rate_counters(component_source)
                table_counts[table] += int(component_source.execute(
                    f"SELECT COUNT(*) FROM {_quote_identifier(table)}"
                ).fetchone()[0])
        with connection.transaction():
            connection.execute("SET LOCAL ROLE rflow_owner")
            populated = _verify_target(connection, source, tables)
            connection.execute(
                "LOCK TABLE " + ", ".join(
                    f"{SCHEMA_NAME}.{_quote_identifier(table)}" for table in tables
                ) + " IN SHARE ROW EXCLUSIVE MODE"
            )
            populated = _verify_target(connection, source, tables)

            import psycopg
            for table in (() if populated else insert_order):
                sources = [source] + [
                    component_source
                    for component, (component_source, _, _) in components.items()
                    if table in _COMPONENT_TABLES[component]
                ]
                for table_source in sources:
                    columns = _source_columns(table_source, table)
                    column_sql = ", ".join(_quote_identifier(column) for column in columns)
                    placeholders = ", ".join("%s" for _ in columns)
                    insert_sql = (
                        f"INSERT INTO {SCHEMA_NAME}.{_quote_identifier(table)} "
                        f"({column_sql}) VALUES ({placeholders})"
                    )
                    select_sql = (
                        f"SELECT {column_sql} FROM {_quote_identifier(table)} "
                        f"ORDER BY {_source_order_by(table_source, table, columns)}"
                    )
                    cursor = table_source.execute(select_sql)
                    try:
                        with connection.cursor() as target_cursor:
                            while rows := cursor.fetchmany(batch_size):
                                target_cursor.executemany(insert_sql, rows)
                    except psycopg.IntegrityError as exc:
                        raise PostgresImportError(
                            f"Conflicting or invalid rows while importing table {table}."
                        ) from exc

            identity_columns = connection.execute(
                """SELECT table_name,column_name
                   FROM information_schema.columns
                   WHERE table_schema=%s AND is_identity='YES'
                   ORDER BY table_name,column_name""",
                (SCHEMA_NAME,),
            ).fetchall()
            for table, column in (() if populated else identity_columns):
                sequence = connection.execute(
                    "SELECT pg_get_serial_sequence(%s,%s)",
                    (f"{SCHEMA_NAME}.{table}", column),
                ).fetchone()[0]
                maximum = connection.execute(
                    f"SELECT MAX({_quote_identifier(column)}) "
                    f"FROM {SCHEMA_NAME}.{_quote_identifier(table)}"
                ).fetchone()[0]
                if sequence and maximum is not None:
                    connection.execute(
                        "SELECT setval(%s::regclass,%s,true)",
                        (sequence, maximum),
                    )

            for table, expected_count in table_counts.items():
                actual_count = connection.execute(
                    f"SELECT COUNT(*) FROM {SCHEMA_NAME}.{_quote_identifier(table)}"
                ).fetchone()[0]
                if actual_count != expected_count:
                    raise PostgresImportError(
                        f"Row-count reconciliation failed for table {table}."
                    )
            _reconcile_content(connection, source, components, tables, batch_size)

            resolved_path = Path(snapshot_path).resolve(strict=True)
            final_hash = _snapshot_sha256(resolved_path)
            if final_hash != initial_hash:
                raise PostgresImportError("SQLite snapshot changed during import.")
            for suffix in ("-wal", "-shm", "-journal"):
                if resolved_path.with_name(resolved_path.name + suffix).exists():
                    raise PostgresImportError("SQLite snapshot gained a sidecar during import.")
            for _, digest, path in components.values():
                if _snapshot_sha256(path) != digest:
                    raise PostgresImportError("A component snapshot changed during import.")
                for suffix in ("-wal", "-shm", "-journal"):
                    if path.with_name(path.name + suffix).exists():
                        raise PostgresImportError("A component snapshot gained a sidecar during import.")
    finally:
        if source is not original:
            source.close()
        original.close()
        if temporary is not None:
            temporary.cleanup()
        for component_source, _, _ in components.values():
            component_source.close()

    return PostgresImportResult(
        source_sha256=initial_hash,
        table_counts=table_counts,
        insert_order=insert_order,
        source_schema_version=source_version,
        component_sha256={component: digest for component, (_, digest, _) in components.items()},
    )


def import_sqlite_v46_snapshot(
    connection: Any,
    snapshot_path: str | Path,
    *,
    batch_size: int = 1000,
) -> PostgresImportResult:
    """Backward-compatible alias for :func:`import_sqlite_snapshot`."""
    return import_sqlite_snapshot(connection, snapshot_path, batch_size=batch_size)
