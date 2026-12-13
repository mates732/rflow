"""Versioned, checksummed PostgreSQL schema migrations.

The SQLite migration chain remains the application-schema source of truth.
This module compiles that chain into PostgreSQL DDL and only applies it to a
database whose schema state and migration history match the expected lineage.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from rflow.postgres_schema import (
    SCHEMA_NAME,
    SCHEMA_VERSION,
    CompiledSchema,
    compile_postgres_baseline,
)


class PostgresMigrationError(RuntimeError):
    """A PostgreSQL migration is unsafe, incomplete, or has drifted."""


@dataclass(frozen=True)
class PostgresMigration:
    migration_id: str
    from_version: int | None
    source_version: int
    checksum: str
    sql: str
    requires_roles: bool


def _migration_record_sql(migration_id: str, version: int, checksum: str) -> str:
    if not re.fullmatch(r"[a-z0-9_]+", migration_id):
        raise ValueError("Invalid PostgreSQL migration identifier.")
    if not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise ValueError("Invalid PostgreSQL migration checksum.")
    return f"""
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM {SCHEMA_NAME}.schema_migrations
        WHERE migration_id = '{migration_id}' AND checksum <> '{checksum}'
    ) THEN
        RAISE EXCEPTION 'R FLOW migration checksum mismatch for {migration_id}';
    END IF;
    INSERT INTO {SCHEMA_NAME}.schema_migrations
        (migration_id, source_version, checksum)
    VALUES ('{migration_id}', {version}, '{checksum}')
    ON CONFLICT (migration_id) DO NOTHING;
END $$;
"""


def _record_migration(
    compiled: CompiledSchema,
    *,
    migration_id: str,
    from_version: int | None,
    requires_roles: bool,
) -> PostgresMigration:
    checksum = hashlib.sha256(compiled.sql.encode("utf-8")).hexdigest()
    lines = compiled.sql.splitlines()
    if not lines or lines[0].strip().upper() != "BEGIN;" or lines[-1].strip().upper() != "COMMIT;":
        raise PostgresMigrationError("Compiled migration is missing its transaction boundary.")
    lines.insert(-1, _migration_record_sql(
        migration_id, compiled.source_version, checksum,
    ).strip())
    return PostgresMigration(
        migration_id=migration_id,
        from_version=from_version,
        source_version=compiled.source_version,
        checksum=checksum,
        sql="\n".join(lines) + "\n",
        requires_roles=requires_roles,
    )


@lru_cache(maxsize=4)
def build_baseline_migration(
    version: int = SCHEMA_VERSION,
    *,
    include_security: bool = True,
    include_seed_data: bool = True,
) -> PostgresMigration:
    """Compile a fresh, complete application schema baseline."""
    if version not in {30, 46, 47, 48, 49, 50, 51, SCHEMA_VERSION - 1, SCHEMA_VERSION}:
        raise ValueError("Only v30 and the supported recent schema baselines are supported.")
    if not include_seed_data and version not in {
        46, 47, 48, 49, 50, 51, SCHEMA_VERSION - 1, SCHEMA_VERSION,
    }:
        raise ValueError(
            f"Seedless baselines are supported only for v{SCHEMA_VERSION - 1} "
            "and the current schema version."
        )
    migration_id = f"0001_rflow_v{version}_initial"
    compiled = compile_postgres_baseline(
        version=version,
        include_security=include_security,
        include_seed_data=include_seed_data,
    )
    return _record_migration(
        compiled,
        migration_id=(
            migration_id if include_seed_data
            else migration_id.removesuffix("_initial") + "_empty_initial"
        ),
        from_version=None,
        requires_roles=include_security,
    )


@lru_cache(maxsize=16)
def build_incremental_migration(from_version: int) -> PostgresMigration:
    """Build the official PostgreSQL migration from an existing version."""
    if not 30 <= from_version < SCHEMA_VERSION:
        raise ValueError(
            f"Incremental PostgreSQL migrations are supported from v30 through v{SCHEMA_VERSION - 1}."
        )
    from rflow import postgres_schema

    to_version = from_version + 1
    compiler = getattr(
        postgres_schema,
        f"compile_postgres_v{from_version}_to_v{to_version}",
        None,
    )
    if compiler is None:
        raise PostgresMigrationError(
            f"No PostgreSQL migration compiler exists for v{from_version} to v{to_version}."
        )
    compiled = compiler()
    return _record_migration(
        compiled,
        migration_id=f"{to_version:04d}_v{from_version}_to_v{to_version}",
        from_version=from_version,
        requires_roles=True,
    )


@lru_cache(maxsize=1)
def _known_checksums() -> dict[str, tuple[int, str]]:
    migrations = [
        build_baseline_migration(30, include_security=False),
        build_baseline_migration(46, include_security=True),
        build_baseline_migration(46, include_security=True, include_seed_data=False),
        build_baseline_migration(47, include_security=True),
        build_baseline_migration(47, include_security=True, include_seed_data=False),
        build_baseline_migration(48, include_security=True),
        build_baseline_migration(48, include_security=True, include_seed_data=False),
        build_baseline_migration(49, include_security=True),
        build_baseline_migration(49, include_security=True, include_seed_data=False),
        build_baseline_migration(50, include_security=True),
        build_baseline_migration(50, include_security=True, include_seed_data=False),
        build_baseline_migration(51, include_security=True),
        build_baseline_migration(51, include_security=True, include_seed_data=False),
        build_baseline_migration(SCHEMA_VERSION - 1, include_security=True),
        build_baseline_migration(
            SCHEMA_VERSION - 1, include_security=True, include_seed_data=False,
        ),
        build_baseline_migration(SCHEMA_VERSION, include_security=True),
        build_baseline_migration(
            SCHEMA_VERSION, include_security=True, include_seed_data=False,
        ),
        *(build_incremental_migration(version) for version in range(30, SCHEMA_VERSION)),
    ]
    return {
        migration.migration_id: (migration.source_version, migration.checksum)
        for migration in migrations
    }


def validate_migration_history(
    rows: list[tuple[str, int, str]],
    current_version: int,
) -> None:
    """Reject unknown, altered, incomplete, or out-of-order migration history."""
    known = _known_checksums()
    applied: dict[str, tuple[int, str]] = {}
    for migration_id, source_version, checksum in rows:
        if migration_id in applied:
            raise PostgresMigrationError("PostgreSQL migration history contains duplicates.")
        expected = known.get(migration_id)
        if expected is None or expected != (source_version, checksum):
            raise PostgresMigrationError("PostgreSQL migration history is unknown or has drifted.")
        applied[migration_id] = (source_version, checksum)

    baselines = [
        migration_id for migration_id in applied
        if migration_id in {
            "0001_rflow_v30_initial",
            "0001_rflow_v46_initial",
            "0001_rflow_v46_empty_initial",
            "0001_rflow_v47_initial",
            "0001_rflow_v47_empty_initial",
            "0001_rflow_v48_initial",
            "0001_rflow_v48_empty_initial",
            "0001_rflow_v49_initial",
            "0001_rflow_v49_empty_initial",
            "0001_rflow_v50_initial",
            "0001_rflow_v50_empty_initial",
            "0001_rflow_v51_initial",
            "0001_rflow_v51_empty_initial",
            f"0001_rflow_v{SCHEMA_VERSION - 1}_initial",
            f"0001_rflow_v{SCHEMA_VERSION - 1}_empty_initial",
            f"0001_rflow_v{SCHEMA_VERSION}_initial",
            f"0001_rflow_v{SCHEMA_VERSION}_empty_initial",
        }
    ]
    if len(baselines) != 1:
        raise PostgresMigrationError("PostgreSQL migration history has no unique known baseline.")
    baseline_id = baselines[0]
    baseline_version = applied[baseline_id][0]
    if baseline_version not in {
        30, 46, 47, 48, 49, 50, 51, SCHEMA_VERSION - 1, SCHEMA_VERSION,
    }:
        raise PostgresMigrationError("PostgreSQL migration baseline is unsupported.")
    expected_versions = set(range(baseline_version + 1, current_version + 1))

    if baseline_version > current_version:
        raise PostgresMigrationError("PostgreSQL migration history is ahead of schema_status.")
    actual_versions = {
        version for version, _ in applied.values() if version != baseline_version
    }
    if actual_versions != expected_versions:
        raise PostgresMigrationError("PostgreSQL migration history is incomplete.")
    if max((version for version, _ in applied.values()), default=0) != current_version:
        raise PostgresMigrationError("PostgreSQL migration history does not match schema_status.")


def _read_schema_version(connection: Any) -> int | None:
    exists = connection.execute(
        "SELECT to_regnamespace(%s) IS NOT NULL",
        (SCHEMA_NAME,),
    ).fetchone()[0]
    if not exists:
        return None
    status_exists = connection.execute(
        """SELECT to_regclass(%s) IS NOT NULL""",
        (f"{SCHEMA_NAME}.schema_status",),
    ).fetchone()[0]
    if not status_exists:
        raise PostgresMigrationError(
            "The existing rflow schema has no schema_status; refusing to alter it."
        )
    history_exists = connection.execute(
        "SELECT to_regclass(%s) IS NOT NULL",
        (f"{SCHEMA_NAME}.schema_migrations",),
    ).fetchone()[0]
    if not history_exists:
        raise PostgresMigrationError(
            "The existing rflow schema has no migration history; refusing to alter it."
        )
    row = connection.execute(
        f"SELECT version FROM {SCHEMA_NAME}.schema_status WHERE singleton=TRUE"
    ).fetchone()
    if not row:
        raise PostgresMigrationError(
            "The existing rflow schema has no singleton schema_status row."
        )
    return int(row[0])


def _verify_database_prerequisites(connection: Any, *, require_roles: bool) -> None:
    version_num = int(connection.execute(
        "SELECT current_setting('server_version_num')::integer"
    ).fetchone()[0])
    if version_num // 10000 != 17:
        raise PostgresMigrationError(
            "R FLOW PostgreSQL migrations require PostgreSQL 17."
        )
    if not require_roles:
        return

    role_rows = connection.execute(
        """SELECT rolname,rolcanlogin,rolsuper,rolbypassrls,rolcreatedb,
                  rolcreaterole,rolreplication,rolinherit
           FROM pg_roles
           WHERE rolname = ANY(%s)""",
        (["rflow_app", "rflow_owner", "rflow_migrator", "rflow_authorizer"],),
    ).fetchall()
    roles = {row[0]: tuple(bool(value) for value in row[1:]) for row in role_rows}
    missing = {
        "rflow_app", "rflow_owner", "rflow_migrator", "rflow_authorizer",
    } - roles.keys()
    if missing:
        raise PostgresMigrationError(
            "Required R FLOW roles must be provisioned by the database owner before migration."
        )

    app = roles["rflow_app"]
    owner = roles["rflow_owner"]
    migrator = roles["rflow_migrator"]
    authorizer = roles["rflow_authorizer"]
    if app != (True, False, False, False, False, False, False):
        raise PostgresMigrationError("rflow_app is not a restricted NOINHERIT login role.")
    if owner != (False, False, False, False, False, False, False):
        raise PostgresMigrationError("rflow_owner is not a restricted NOLOGIN owner role.")
    if migrator != (False, False, False, False, False, False, False):
        raise PostgresMigrationError("rflow_migrator is not a restricted NOLOGIN role.")
    if authorizer != (True, False, False, False, False, False, False):
        raise PostgresMigrationError(
            "rflow_authorizer is not a restricted NOINHERIT login role."
        )

    memberships = connection.execute(
        """SELECT member_role.rolname, parent_role.rolname
           FROM pg_auth_members membership
           JOIN pg_roles member_role ON member_role.oid=membership.member
           JOIN pg_roles parent_role ON parent_role.oid=membership.roleid
           WHERE member_role.rolname = ANY(%s)""",
        (["rflow_app", "rflow_migrator", "rflow_authorizer"],),
    ).fetchall()
    if memberships:
        raise PostgresMigrationError(
            "Application, migrator, and authorizer roles must not inherit database roles."
        )

    admin = connection.execute(
        """SELECT current_user,r.rolsuper,r.rolbypassrls,
                  has_database_privilege(current_user,current_database(),'CREATE'),
                  pg_has_role(current_user,'rflow_owner','MEMBER')
           FROM pg_roles r WHERE r.rolname=current_user"""
    ).fetchone()
    if not admin or not (admin[1] or admin[4]) or not admin[3]:
        raise PostgresMigrationError(
            "Migration connection must have approved schema-owner and database CREATE privileges."
        )


def _recorded_checksum(connection: Any, migration: PostgresMigration) -> bool:
    table_exists = connection.execute(
        "SELECT to_regclass(%s) IS NOT NULL",
        (f"{SCHEMA_NAME}.schema_migrations",),
    ).fetchone()[0]
    if not table_exists:
        return False
    row = connection.execute(
        f"""SELECT source_version,checksum FROM {SCHEMA_NAME}.schema_migrations
            WHERE migration_id=%s""",
        (migration.migration_id,),
    ).fetchone()
    if not row:
        return False
    if int(row[0]) != migration.source_version or row[1] != migration.checksum:
        raise PostgresMigrationError(
            f"Recorded checksum or version does not match {migration.migration_id}."
        )
    return True


def _execute_migration(connection: Any, migration: PostgresMigration) -> None:
    lines = migration.sql.splitlines()
    body = "\n".join(lines[1:-1])
    connection.execute(body, prepare=False)


def apply_postgres_migration(connection: Any, migration: PostgresMigration) -> bool:
    """Apply one migration atomically; return False for a verified no-op."""
    if not isinstance(migration, PostgresMigration):
        raise TypeError("migration must be a PostgresMigration.")

    with connection.transaction():
        _verify_database_prerequisites(connection, require_roles=migration.requires_roles)
        current_version = _read_schema_version(connection)
        if current_version is not None:
            rows = connection.execute(
                f"""SELECT migration_id,source_version,checksum
                    FROM {SCHEMA_NAME}.schema_migrations"""
            ).fetchall()
            validate_migration_history(
                [(row[0], int(row[1]), row[2]) for row in rows],
                current_version,
            )

        if migration.from_version is None:
            if current_version is not None:
                if current_version != migration.source_version or not _recorded_checksum(
                    connection, migration,
                ):
                    raise PostgresMigrationError(
                        "Existing rflow schema does not match this checksummed baseline; "
                        "refusing to alter it."
                    )
                return False
        else:
            if current_version is None:
                raise PostgresMigrationError(
                    "The rflow schema is missing; apply a clean baseline before upgrades."
                )
            if current_version != migration.from_version:
                if current_version >= migration.source_version and _recorded_checksum(
                    connection, migration,
                ):
                    return False
                raise PostgresMigrationError(
                    f"Migration requires schema v{migration.from_version}; "
                    f"found v{current_version}."
                )
            if _recorded_checksum(connection, migration):
                raise PostgresMigrationError(
                    "Migration history records this migration but schema_status is behind."
                )

        _execute_migration(connection, migration)
        after_version = _read_schema_version(connection)
        if after_version != migration.source_version or not _recorded_checksum(
            connection, migration,
        ):
            raise PostgresMigrationError(
                "Migration did not atomically update schema_status and its checksum record."
            )
    return True


def validate_current_migration_history(
    rows: list[tuple[str, int, str]],
    current_version: int,
) -> None:
    """Validate all recorded checksums and require the current version to be tracked."""
    validate_migration_history(rows, current_version)
    if current_version == SCHEMA_VERSION:
        current_ids = {
            migration_id for migration_id, version, _ in rows
            if version == current_version
        }
        expected_ids = {
            f"0001_rflow_v{SCHEMA_VERSION}_initial",
            f"0001_rflow_v{SCHEMA_VERSION}_empty_initial",
            f"{SCHEMA_VERSION:04d}_v{SCHEMA_VERSION - 1}_to_v{SCHEMA_VERSION}",
        }
        if not current_ids.intersection(expected_ids):
            raise PostgresMigrationError(
                "Current PostgreSQL schema version has no matching migration checksum."
            )

