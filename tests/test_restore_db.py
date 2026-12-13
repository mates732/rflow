import hashlib
import sqlite3
import subprocess
from pathlib import Path

import pytest

from rflow.paths import PROJECT_ROOT

RESTORE = PROJECT_ROOT / "scripts" / "restore-db.sh"


def _backup(path: Path, *, version: int = 52, orphan: bool = False) -> Path:
    with sqlite3.connect(path) as database:
        database.executescript(
            """
            CREATE TABLE parents (id TEXT PRIMARY KEY);
            CREATE TABLE children (
                id TEXT PRIMARY KEY,
                parent_id TEXT REFERENCES parents(id)
            );
            INSERT INTO parents VALUES ('parent-1');
            INSERT INTO children VALUES ('child-1', 'parent-1');
            """
        )
        if orphan:
            database.execute(
                "INSERT INTO children VALUES ('orphan-1', 'missing-parent')"
            )
        database.execute(f"PRAGMA user_version={version}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    Path(str(path) + ".sha256").write_text(
        f"{digest}  {path.name}\n", encoding="ascii",
    )
    return path


def _restore(source: Path, target: Path, *, expected_version: int = 52):
    return subprocess.run(
        [
            "bash", str(RESTORE), str(source), str(target),
            str(expected_version),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_restore_verified_backup_to_new_target(tmp_path):
    source = _backup(tmp_path / "source.db")
    target = tmp_path / "restored.db"

    result = _restore(source, target)

    assert result.returncode == 0, result.stderr
    assert "RESTORE_OK schema=v52 integrity=ok foreign_key_violations=0" in result.stdout
    assert target.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as database:
        assert database.execute("PRAGMA user_version").fetchone()[0] == 52
        assert database.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert database.execute("SELECT id FROM children").fetchone() == ("child-1",)


@pytest.mark.parametrize("checksum", [None, "0" * 64])
def test_restore_refuses_missing_or_mismatched_checksum(tmp_path, checksum):
    source = _backup(tmp_path / "source.db")
    target = tmp_path / "restored.db"
    checksum_path = Path(str(source) + ".sha256")
    if checksum is None:
        checksum_path.unlink()
    else:
        checksum_path.write_text(checksum, encoding="ascii")

    result = _restore(source, target)

    assert result.returncode == 1
    expected = "sidecar is missing" if checksum is None else "SHA-256 verification failed"
    assert expected in result.stderr
    assert not target.exists()


def test_restore_refuses_wrong_schema_version(tmp_path):
    source = _backup(tmp_path / "source.db", version=51)
    target = tmp_path / "restored.db"

    result = _restore(source, target)

    assert result.returncode == 1
    assert "schema must be v52" in result.stderr
    assert not target.exists()


def test_restore_refuses_existing_target_without_modifying_it(tmp_path):
    source = _backup(tmp_path / "source.db")
    target = tmp_path / "restored.db"
    target.write_bytes(b"keep existing target")

    result = _restore(source, target)

    assert result.returncode == 1
    assert "target already exists" in result.stderr
    assert target.read_bytes() == b"keep existing target"


def test_restore_refuses_nonempty_unchecksummed_wal_sidecar(tmp_path):
    source = _backup(tmp_path / "source.db")
    Path(str(source) + "-wal").write_bytes(b"unverified WAL data")
    target = tmp_path / "restored.db"

    result = _restore(source, target)

    assert result.returncode == 1
    assert "unchecksummed non-empty WAL" in result.stderr
    assert not target.exists()


def test_restore_reports_foreign_key_violations_without_rewriting_them(tmp_path):
    source = _backup(tmp_path / "source.db", orphan=True)
    target = tmp_path / "restored.db"

    result = _restore(source, target)

    assert result.returncode == 0, result.stderr
    assert "foreign_key_violations=1" in result.stdout
    with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as database:
        assert len(list(database.execute("PRAGMA foreign_key_check"))) == 1
