"""Runtime database locations and test-mode path validation."""

import os
from pathlib import Path

from rflow import storage
from rflow.paths import PROJECT_ROOT


def validate_sqlite_path(
    path: str | Path,
    *,
    test_mode: bool = False,
    test_root: str | Path | None = None,
) -> str:
    """Keep test databases inside the explicitly permitted temporary directory."""
    text = str(path)
    if not (test_mode or os.environ.get("RFLOW_ENV", "").strip().lower() == "test"):
        return text
    root = str(test_root) if test_root is not None else os.environ.get("RFLOW_TEST_ROOT", "")
    if not root or not Path(root).is_absolute() or not Path(text).is_absolute():
        raise ValueError("Test SQLite paths require an absolute test root and database path")
    root_path = Path(root).resolve()
    db_path = Path(text).resolve()
    production_path = (PROJECT_ROOT / "data" / "rflow.db").resolve()
    if (
        root_path == Path(root_path.anchor)
        or db_path == root_path
        or not db_path.is_relative_to(root_path)
        or production_path.is_relative_to(root_path)
        or db_path == production_path
        or (db_path.exists() and production_path.exists() and db_path.samefile(production_path))
    ):
        raise ValueError("Test database must be inside RFLOW_TEST_ROOT and not be a production database")
    return str(db_path)


def main_sqlite_path(default: str | Path) -> str:
    configured = os.environ.get("RFLOW_DB_PATH")
    if configured is not None and not configured.strip():
        raise ValueError("RFLOW_DB_PATH cannot be empty")
    return validate_sqlite_path(configured if configured is not None else default)


def main_locator(default: str | Path) -> str:
    locator = storage.database_locator(main_sqlite_path(default))
    if storage.manages_schema(locator):
        if os.environ.get("RFLOW_ENV", "").strip().lower() == "test":
            raise ValueError("Test mode requires an isolated SQLite database")
        return locator
    return validate_sqlite_path(locator)


def ledger_path(main: str) -> str:
    configured = os.environ.get("RFLOW_LEDGER_DB_PATH")
    if configured is None:
        configured = os.environ.get("RFLOW_DB")
    if configured is not None and not configured.strip():
        raise ValueError("Outreach ledger database path cannot be empty")
    if configured is None:
        if str(main).startswith("pg:"):
            raise ValueError(
                "PostgreSQL outreach ledger must be explicitly configured after "
                "reconciling existing ledger history"
            )
        configured = main
    if str(main).startswith("pg:") and not str(configured).startswith("pg:"):
        raise ValueError("PostgreSQL mode cannot use a SQLite outreach ledger")
    if str(configured).startswith("pg:"):
        return str(configured)
    return validate_sqlite_path(configured)
