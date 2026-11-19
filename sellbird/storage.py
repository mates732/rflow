"""Where Sellbird's database is, and how to open it.

A database is named by a locator: a SQLite file path (the default, and all a
self-hosted install ever uses), ``:memory:``, or ``<prefix>:<name>`` for a
storage backend registered by an extension, such as a server keeping each
workspace in a shared database.

A backend is registered under its prefix, either in code with
``register_backend`` or through the ``sellbird.storage`` entry point group (the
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
ENTRY_POINT_GROUP = "sellbird.storage"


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
    """Choose PostgreSQL when configured and refuse SQLite fallback in production."""
    dsn = os.environ.get("SELLBIRD_DATABASE_URL", "").strip()
    production = os.environ.get("SELLBIRD_ENV", "").strip().lower() == "production"
    if not dsn:
        if production:
            raise RuntimeError(
                "SELLBIRD_DATABASE_URL is required in production; refusing local SQLite."
            )
        return str(default)

    parsed = urlsplit(dsn)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname:
        raise ValueError("SELLBIRD_DATABASE_URL must be a PostgreSQL connection URL.")
    if production and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        sslmode = parse_qs(parsed.query).get("sslmode", [""])[0].lower()
        if sslmode != "verify-full":
            raise ValueError(
                "Production PostgreSQL connections must set sslmode=verify-full."
            )
    return f"pg:{dsn}"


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
        from sellbird.postgres_backend import PostgresBackend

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
    """Open the database a locator names, and close it after."""
    backend, name = split(locator)
    if backend is None:
        import aiosqlite

        db = await aiosqlite.connect(name, timeout=timeout)
    else:
        db = await backend.connect(name, timeout=timeout)
    try:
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
