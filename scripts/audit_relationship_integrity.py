#!/usr/bin/env python3
"""Aggregate SQLite foreign-key violations without exposing row contents.

The optional blank-authorization normalization is limited to a marked copy
under the system temporary directory. It only changes empty decision-maker
IDs to SQL NULL; it does not guess or repair other relationships.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path

from rflow.disposable import validate_disposable_copy


def _open_readonly(database: Path) -> sqlite3.Connection:
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def inspect_database(database: Path, *, normalize_empty_decision_makers: bool = False) -> dict:
    if normalize_empty_decision_makers:
        validate_disposable_copy(database)
        with sqlite3.connect(database) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                """UPDATE draft_authorizations SET decision_maker_id=NULL
                   WHERE decision_maker_id=''"""
            )

    with _open_readonly(database) as db:
        tables = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        counts = {}
        if "draft_authorizations" in tables:
            counts["empty_decision_maker_ids"] = db.execute(
                "SELECT COUNT(*) FROM draft_authorizations WHERE decision_maker_id=''"
            ).fetchone()[0]
        violations = Counter(
            (table, parent)
            for table, _rowid, parent, _foreign_key_id
            in db.execute("PRAGMA foreign_key_check")
        )
        return {
            "foreign_key_violations": [
                {"table": table, "parent": parent, "count": count}
                for (table, parent), count in sorted(violations.items())
            ],
            "empty_decision_maker_ids": counts.get("empty_decision_maker_ids"),
            "normalized_empty_decision_maker_ids": normalize_empty_decision_makers,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument(
        "--normalize-empty-decision-makers",
        action="store_true",
        help="set blank decision_maker_id values to NULL on a marked disposable temp copy",
    )
    args = parser.parse_args(argv)
    try:
        result = inspect_database(
            args.database,
            normalize_empty_decision_makers=args.normalize_empty_decision_makers,
        )
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"ERROR: {type(error).__name__}: {error}")
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
