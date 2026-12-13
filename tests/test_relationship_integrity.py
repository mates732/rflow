import json
import sqlite3
import subprocess
import sys
import tempfile
import hashlib
from pathlib import Path

import pytest

from rflow.paths import PROJECT_ROOT

SCRIPT = PROJECT_ROOT / "scripts" / "audit_relationship_integrity.py"
RESTORE_SCRIPT = PROJECT_ROOT / "scripts" / "restore_fk_parents_from_snapshot.py"
MARKER_SUFFIX = ".rflow-disposable"
MARKER_CONTENT = "R FLOW disposable verification copy\n"


def _make_database(path: Path):
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.executescript(
            """
            CREATE TABLE companies (id TEXT PRIMARY KEY);
            CREATE TABLE contacts (id TEXT PRIMARY KEY);
            CREATE TABLE prospects (
                id TEXT PRIMARY KEY, company_id TEXT REFERENCES companies(id)
            );
            CREATE TABLE company_contacts (
                company_id TEXT REFERENCES companies(id),
                contact_id TEXT REFERENCES contacts(id)
            );
            CREATE TABLE draft_authorizations (
                id TEXT PRIMARY KEY,
                decision_maker_id TEXT REFERENCES contacts(id)
            );
            INSERT INTO prospects VALUES ('p1', 'orphan-company');
            INSERT INTO company_contacts VALUES ('company-1', 'orphan-contact');
            INSERT INTO draft_authorizations VALUES ('auth-blank-1', '');
            INSERT INTO draft_authorizations VALUES ('auth-blank-2', '');
            INSERT INTO draft_authorizations VALUES ('auth-orphan', 'orphan-contact');
            """
        )


def _run(database: Path, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--database", str(database), *args],
        capture_output=True, text=True,
    )


def _run_restore(target: Path, source: Path, *args):
    return subprocess.run(
        [
            sys.executable, str(RESTORE_SCRIPT),
            "--target", str(target), "--source", str(source), *args,
        ],
        capture_output=True, text=True,
    )


def _write_checksum(path: Path):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    Path(str(path) + ".sha256").write_text(f"{digest}  {path.name}\n")


def test_relationship_audit_reports_aggregate_counts_without_mutation(tmp_path):
    database = tmp_path / "source.db"
    _make_database(database)

    result = _run(database)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["empty_decision_maker_ids"] == 2
    assert {
        (item["table"], item["parent"], item["count"])
        for item in report["foreign_key_violations"]
    } == {
        ("company_contacts", "companies", 1),
        ("company_contacts", "contacts", 1),
        ("draft_authorizations", "contacts", 3),
        ("prospects", "companies", 1),
    }


def test_blank_decision_makers_normalize_only_on_marked_disposable_copy(tmp_path):
    temp_root = Path(tempfile.gettempdir()).resolve()
    database = temp_root / f"rflow-copy-{tmp_path.name}.db"
    _make_database(database)
    marker = Path(str(database) + MARKER_SUFFIX)
    marker.write_text(MARKER_CONTENT, encoding="utf-8")
    try:
        result = _run(database, "--normalize-empty-decision-makers")
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["normalized_empty_decision_maker_ids"] is True
        assert report["empty_decision_maker_ids"] == 0
        assert {
            (item["table"], item["parent"], item["count"])
            for item in report["foreign_key_violations"]
        } == {
            ("company_contacts", "companies", 1),
            ("company_contacts", "contacts", 1),
            ("draft_authorizations", "contacts", 1),
            ("prospects", "companies", 1),
        }
    finally:
        database.unlink(missing_ok=True)
        Path(str(database) + "-wal").unlink(missing_ok=True)
        Path(str(database) + "-shm").unlink(missing_ok=True)
        marker.unlink(missing_ok=True)


def test_normalization_refuses_unmarked_or_non_temp_database(tmp_path):
    database = tmp_path / "source.db"
    _make_database(database)

    result = _run(database, "--normalize-empty-decision-makers")

    assert result.returncode == 1
    assert "marked disposable copy" in result.stdout
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM draft_authorizations WHERE decision_maker_id=''"
        ).fetchone()[0] == 2


def test_parent_restore_requires_exact_row_in_checksummed_snapshot(tmp_path):
    temp_root = Path(tempfile.gettempdir()).resolve()
    target = temp_root / f"rflow-target-{tmp_path.name}.db"
    source = tmp_path / "source.db"
    _make_database(target)
    _make_database(source)
    with sqlite3.connect(source) as db:
        db.execute(
            "INSERT INTO contacts(id) VALUES ('orphan-contact')"
        )
        db.execute(
            "INSERT INTO companies(id) VALUES ('orphan-company')"
        )
        db.execute(
            "INSERT INTO companies(id) VALUES ('company-1')"
        )
    _write_checksum(source)
    marker = Path(str(target) + MARKER_SUFFIX)
    marker.write_text(MARKER_CONTENT, encoding="utf-8")
    try:
        result = _run_restore(target, source, "--apply")
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["applied"] is False
        assert report["available_parent_rows"] == {
            "companies": 2,
            "contacts": 1,
        }
        assert report["unresolved_foreign_key_violations"] == {
            "draft_authorizations->contacts:empty-or-unidentified": 2,
        }
        with sqlite3.connect(target) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        target.unlink(missing_ok=True)
        Path(str(target) + "-wal").unlink(missing_ok=True)
        Path(str(target) + "-shm").unlink(missing_ok=True)
        marker.unlink(missing_ok=True)


def test_parent_restore_applies_only_when_all_violations_are_evidenced(tmp_path):
    temp_root = Path(tempfile.gettempdir()).resolve()
    target = temp_root / f"rflow-target-{tmp_path.name}.db"
    source = tmp_path / "source.db"
    _make_database(target)
    _make_database(source)
    with sqlite3.connect(source) as db:
        db.executemany(
            "INSERT INTO contacts(id) VALUES (?)",
            [("orphan-contact",), ("company-contact",)],
        )
        db.executemany(
            "INSERT INTO companies(id) VALUES (?)",
            [("orphan-company",), ("company-1",)],
        )
    _write_checksum(source)
    marker = Path(str(target) + MARKER_SUFFIX)
    marker.write_text(MARKER_CONTENT, encoding="utf-8")
    try:
        normalized = _run(target, "--normalize-empty-decision-makers")
        assert normalized.returncode == 0, normalized.stderr
        result = _run_restore(target, source, "--apply")
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["applied"] is True
        assert report["unresolved_foreign_key_violations"] == {}
        with sqlite3.connect(target) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute(
                "SELECT id FROM contacts WHERE id='orphan-contact'"
            ).fetchone() == ("orphan-contact",)
    finally:
        target.unlink(missing_ok=True)
        Path(str(target) + "-wal").unlink(missing_ok=True)
        Path(str(target) + "-shm").unlink(missing_ok=True)
        marker.unlink(missing_ok=True)

