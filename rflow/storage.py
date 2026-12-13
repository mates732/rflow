"""Where rFlow's database is, and how to open it.

A database is named by a locator: a SQLite file path (the default, and all a
self-hosted install ever uses), ``:memory:``, or ``<prefix>:<name>`` for a
storage backend registered by an extension, such as a server keeping each
workspace in a shared database.

A backend is registered under its prefix, either in code with
``register_backend`` or through the ``rflow.storage`` entry point group (the
entry point's name is the prefix, its value a zero-argument callable, such as
a class, returning the backend). Entry points load on first use, so a plain install
pays nothing.

A backend hands back a connection shaped like aiosqlite's (``execute``,
``executemany``, ``executescript``, ``commit``, ``close``, ``row_factory``),
so the stores keep one code path. A backend that manages its own schema says
so: ``StateManager.init_db`` then asks it to check the schema instead of
running the SQLite migrations.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlsplit

BUSY_TIMEOUT_SECONDS = 30.0
ENTRY_POINT_GROUP = "rflow.storage"


class IntegrityError(sqlite3.IntegrityError):
    """A constraint failed in a backend other than SQLite. Subclasses sqlite3's,
    so the stores' ``except sqlite3.IntegrityError`` handlers keep working."""


@runtime_checkable
class StorageBackend(Protocol):
    async def connect(self, name: str, *, timeout: float) -> Any:
        """An open, aiosqlite-shaped connection to the database called ``name``."""

    async def check_schema(self, name: str) -> None:
        """Raise if the schema is missing or behind. Never migrates."""

    def exists(self, name: str) -> bool:
        """Whether the database is there."""


_BACKENDS: dict[str, StorageBackend] = {}
_ENTRY_POINTS_LOADED = False


def database_locator(default: str | Path) -> str:
    """Choose an explicit backend and refuse production SQLite fallback."""
    dsn = os.environ.get("RFLOW_DATABASE_URL", "").strip()
    production = os.environ.get("RFLOW_ENV", "").strip().lower() == "production"
    sqlite_path = os.environ.get("RFLOW_SQLITE_PATH", "").strip()
    if production and dsn and sqlite_path:
        raise ValueError(
            "Production must configure exactly one of RFLOW_DATABASE_URL "
            "or RFLOW_SQLITE_PATH."
        )
    if production and sqlite_path:
        return _production_sqlite_path(default, sqlite_path)
    if not dsn:
        if production:
            raise RuntimeError(
                "RFLOW_DATABASE_URL is required in production; refusing local "
                "SQLite fallback. Set RFLOW_SQLITE_PATH explicitly to use an "
                "existing mounted SQLite database."
            )
        return str(default)

    parsed = urlsplit(dsn)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname:
        raise ValueError("RFLOW_DATABASE_URL must be a PostgreSQL connection URL.")
    if production and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        sslmode = parse_qs(parsed.query).get("sslmode", [""])[0].lower()
        if sslmode != "verify-full":
            raise ValueError(
                "Production PostgreSQL connections must set sslmode=verify-full."
            )
    return f"pg:{dsn}"


def _production_sqlite_path(default: str | Path, configured: str) -> str:
    """Accept only the existing database at the explicit persistent data path."""
    candidate = Path(configured).expanduser()
    expected = Path(default).expanduser()
    home = Path(os.environ.get("RFLOW_HOME") or expected.parent.parent).expanduser()
    expected_home_path = home / "data" / "rflow.db"

    if (
        not candidate.is_absolute()
        or candidate != expected
        or candidate != expected_home_path
    ):
        raise ValueError(
            "RFLOW_SQLITE_PATH must name RFLOW_HOME/data/rflow.db."
        )

    for path in (*reversed(candidate.parents), candidate):
        if path.is_symlink():
            raise ValueError("Production SQLite paths must not contain symlinks.")
    if not candidate.is_file():
        raise ValueError(
            "RFLOW_SQLITE_PATH must point to an existing regular database file."
        )
    return str(candidate)


def register_backend(prefix: str, backend: StorageBackend) -> None:
    """Route locators ``<prefix>:<name>`` to ``backend``. Re-registering replaces."""
    if not prefix or not prefix.isidentifier():
        raise ValueError("a storage prefix is a short name like 'pg'")
    if not isinstance(backend, StorageBackend):
        raise TypeError("a storage backend needs connect, check_schema and exists")
    _BACKENDS[prefix] = backend


def unregister_backend(prefix: str) -> None:
    _BACKENDS.pop(prefix, None)


def _load_entry_points() -> None:
    global _ENTRY_POINTS_LOADED
    if _ENTRY_POINTS_LOADED:
        return
    _ENTRY_POINTS_LOADED = True
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        if ep.name in _BACKENDS:
            continue
        register_backend(ep.name, ep.load()())


def split(locator) -> tuple[StorageBackend | None, str]:
    """The backend a locator names (None for SQLite) and the name it gives it."""
    text = str(locator)
    prefix, sep, rest = text.partition(":")
    if not sep or text == ":memory:" or not prefix.isidentifier() or len(prefix) == 1:
        # A path, :memory:, or a Windows drive letter (C:\\...).
        return None, text
    _load_entry_points()
    if prefix == "pg" and prefix not in _BACKENDS:
        from rflow.postgres_backend import PostgresBackend

        register_backend(prefix, PostgresBackend())
    backend = _BACKENDS.get(prefix)
    if backend is None:
        raise LookupError(f"no storage backend is registered for '{prefix}:'")
    return backend, rest


def manages_schema(locator) -> bool:
    """True when a backend, not the SQLite migrations, owns this database's schema."""
    return split(locator)[0] is not None


@asynccontextmanager
async def connect(locator, *, timeout: float = BUSY_TIMEOUT_SECONDS) -> AsyncIterator[Any]:
    """Open the database a locator names, enforce SQLite foreign keys, and close it."""
    backend, name = split(locator)
    if backend is None:
        import aiosqlite

        db = await aiosqlite.connect(name, timeout=timeout)
    else:
        db = await backend.connect(name, timeout=timeout)
    try:
        if backend is None:
            async with db.execute("PRAGMA foreign_keys=ON"):
                pass
        yield db
    finally:
        await db.close()


async def check_schema(locator) -> None:
    backend, name = split(locator)
    if backend is not None:
        await backend.check_schema(name)


@contextmanager
def connect_sync(locator, *, timeout: float = BUSY_TIMEOUT_SECONDS):
    """Open a synchronous connection for legacy read-only report helpers."""
    backend, name = split(locator)
    if backend is None:
        uri = Path(name).expanduser().resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=timeout)
    else:
        connector = getattr(backend, "connect_sync", None)
        if connector is None:
            raise TypeError("the configured storage backend has no synchronous connector")
        db = connector(name, timeout=timeout)
    try:
        yield db
    finally:
        db.close()


def exists(locator) -> bool:
    """Whether the database is there: the file for SQLite, the backend's answer otherwise."""
    backend, name = split(locator)
    return Path(name).exists() if backend is None else backend.exists(name)
