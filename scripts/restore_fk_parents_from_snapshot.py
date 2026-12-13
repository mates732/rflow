#!/usr/bin/env python3
"""Restore only exact foreign-key parent rows from a checksummed snapshot.

The target must be a marked disposable copy in the system temp directory.
The source is opened read-only and must have a matching SHA-256 sidecar.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from rflow.disposable import validate_disposable_copy


def _readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _verify_source_checksum(source: Path) -> str:
    if source.is_symlink() or not source.is_file():
        raise ValueError("source must be an existing regular snapshot file")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    checksum = Path(str(source) + ".sha256")
    if not checksum.is_file():
        raise ValueError("source snapshot checksum sidecar is missing")
    expected = checksum.read_text(encoding="utf-8").split()[0]
    if expected != digest:
        raise ValueError("source snapshot checksum does not match")
    return digest


def _source_rows_for_violations(
    target: sqlite3.Connection, source: sqlite3.Connection,
) -> tuple[dict[tuple[str, str, str], tuple], Counter]:
    available: dict[tuple[str, str, str], tuple] = {}
    unresolved: Counter = Counter()
    for child, rowid, parent, foreign_key_id in target.execute(
        "PRAGMA foreign_key_check"
    ):
        foreign_keys = [
            row for row in target.execute(
                f"PRAGMA foreign_key_list({_quote(child)})"
            )
            if row[0] == foreign_key_id
        ]
        if len(foreign_keys) != 1:
            raise ValueError("unsupported or ambiguous foreign-key definition")
        fk = foreign_keys[0]
        if fk[1] != 0:
            raise ValueError("composite foreign keys are not supported")
        child_column, parent_column = fk[3], fk[4]
        if rowid is None or not child_column or not parent_column:
            raise ValueError("foreign-key row cannot be identified safely")

        child_row = target.execute(
            f"SELECT {_quote(child_column)} FROM {_quote(child)} WHERE rowid=?",
            (rowid,),
        ).fetchone()
        if child_row is None or child_row[0] in (None, ""):
            unresolved[(child, parent, "empty-or-unidentified")] += 1
            continue

        parent_columns = [
            row[1] for row in target.execute(
                f"PRAGMA table_info({_quote(parent)})"
            )
        ]
        source_columns = [
            row[1] for row in source.execute(
                f"PRAGMA table_info({_quote(parent)})"
            )
        ]
        if not parent_columns or parent_columns != source_columns:
            raise ValueError("parent table schema differs from the verified snapshot")
        parent_row = source.execute(
            f"SELECT * FROM {_quote(parent)} WHERE {_quote(parent_column)}=?",
            (child_row[0],),
        ).fetchone()
        if parent_row is None:
            unresolved[(child, parent, "parent-absent-from-snapshot")] += 1
            continue
        available[(parent, parent_column, str(child_row[0]))] = parent_row
    return available, unresolved


def restore_from_snapshot(
    target_path: Path, source_path: Path, *, apply: bool = False,
) -> dict:
    validate_disposable_copy(target_path)
    if target_path.resolve(strict=True) == source_path.resolve(strict=True):
        raise ValueError("target and source snapshots must be different files")
    source_digest = _verify_source_checksum(source_path)

    with closing(_readonly(source_path)) as source, closing(
        sqlite3.connect(target_path)
    ) as target:
        if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("source snapshot failed integrity_check")
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("target copy failed integrity_check")

        rows, unresolved = _source_rows_for_violations(target, source)
        planned = Counter(parent for parent, _column, _value in rows)
        report = {
            "source_sha256": source_digest,
            "available_parent_rows": dict(sorted(planned.items())),
            "unresolved_foreign_key_violations": {
                f"{child}->{parent}:{reason}": count
                for (child, parent, reason), count in sorted(unresolved.items())
            },
            "applied": False,
        }
        if not apply or unresolved:
            return report

        target.execute("PRAGMA foreign_keys=ON")
        try:
            target.execute("BEGIN IMMEDIATE")
            for (parent, _column, _value), row in rows.items():
                columns = [
                    item[1] for item in target.execute(
                        f"PRAGMA table_info({_quote(parent)})"
                    )
                ]
                placeholders = ",".join("?" for _ in columns)
                target.execute(
                    f"INSERT INTO {_quote(parent)} "
                    f"({','.join(_quote(column) for column in columns)}) "
                    f"VALUES ({placeholders})",
                    row,
                )
            remaining = target.execute("PRAGMA foreign_key_check").fetchall()
            if remaining:
                raise ValueError("parent restoration did not resolve every violation")
            target.commit()
        except Exception:
            target.rollback()
            raise
        report["applied"] = True
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="restore exact missing parent rows only when every violation is resolvable",
    )
    args = parser.parse_args(argv)
    try:
        report = restore_from_snapshot(
            args.target, args.source, apply=args.apply,
        )
    except (OSError, sqlite3.Error, ValueError) as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
