"""Consistent, private backups for local SQLite databases."""

import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from sellbird.storage import split


def backup_database(source: str | os.PathLike, destination: str | os.PathLike) -> Path:
    """Create a verified SQLite snapshot without overwriting an earlier backup."""
    backend, name = split(source)
    if backend is not None or name == ":memory:":
        raise ValueError("Database backup supports local SQLite files only")

    source_path = Path(name).expanduser().resolve(strict=True)
    destination_path = Path(destination).expanduser()
    destination_parent = destination_path.parent.resolve(strict=True)
    destination_path = destination_parent / destination_path.name
    if destination_path.resolve() == source_path:
        raise ValueError("Backup destination must differ from the database")
    if destination_path.exists():
        raise FileExistsError(destination_path)

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination_path.name}.", suffix=".tmp", dir=destination_parent)
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        source_uri = source_path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True, timeout=30)) as source_db:
            with closing(sqlite3.connect(temporary_path, timeout=30)) as backup_db:
                source_db.backup(backup_db)
                result = backup_db.execute("PRAGMA integrity_check").fetchall()
                if result != [("ok",)]:
                    raise sqlite3.DatabaseError(f"Backup integrity check failed: {result!r}")
                backup_db.commit()
        os.link(temporary_path, destination_path)
        return destination_path
    finally:
        temporary_path.unlink(missing_ok=True)
