import os
import sqlite3
import stat
import subprocess

import pytest

from sellbird.backup import backup_database
from sellbird.paths import PROJECT_ROOT


def test_backup_is_consistent_private_and_non_overwriting(tmp_path):
    source = tmp_path / "source.db"
    destination = tmp_path / "backups" / "snapshot.db"
    destination.parent.mkdir(mode=0o700)
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE examples (value TEXT NOT NULL)")
        db.execute("INSERT INTO examples VALUES ('fictional')")
        db.commit()
        result = backup_database(source, destination)

    assert result == destination
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    with sqlite3.connect(destination) as db:
        assert db.execute("SELECT value FROM examples").fetchall() == [("fictional",)]
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    with pytest.raises(FileExistsError):
        backup_database(source, destination)
    with sqlite3.connect(destination) as db:
        assert db.execute("SELECT value FROM examples").fetchall() == [("fictional",)]


def test_snapshot_restores_a_separate_rehearsal_copy(tmp_path):
    source = tmp_path / "source.db"
    snapshot = tmp_path / "snapshot.db"
    rehearsal = tmp_path / "rehearsal.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE examples (value TEXT NOT NULL)")
        db.execute("INSERT INTO examples VALUES ('before')")
        db.commit()

    backup_database(source, snapshot)
    backup_database(snapshot, rehearsal)
    with sqlite3.connect(rehearsal) as db:
        db.execute("INSERT INTO examples VALUES ('rehearsal-only')")
        db.commit()
    with sqlite3.connect(snapshot) as saved, sqlite3.connect(rehearsal) as restored:
        saved.backup(restored)

    with sqlite3.connect(rehearsal) as db:
        assert db.execute("SELECT value FROM examples").fetchall() == [("before",)]
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


@pytest.mark.parametrize("source", [":memory:", "missing_backend:database"])
def test_backup_refuses_non_file_databases(source, tmp_path):
    with pytest.raises((ValueError, LookupError)):
        backup_database(source, tmp_path / "backup.db")


def test_backup_refuses_the_source_as_destination(tmp_path):
    source = tmp_path / "source.db"
    with sqlite3.connect(source):
        pass

    with pytest.raises(ValueError, match="differ"):
        backup_database(source, source)


@pytest.mark.parametrize("fail_upload", [False, True])
def test_offsite_backup_keeps_local_dump_until_restic_succeeds(tmp_path, fail_upload):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_tools = {
        "date": "#!/bin/sh\nprintf '20260101T000000Z\\n'\n",
        "pg_dump": """#!/bin/sh
for arg do
    case "$arg" in --file=*) output="${arg#--file=}";; esac
done
printf synthetic-dump > "$output"
""",
        "pg_restore": "#!/bin/sh\nexit 0\n",
        "restic": """#!/bin/sh
printf '%s\\n' "$*" >> "$RESTIC_CALLS"
if [ "$1" = backup ]; then
    for arg do dump="$arg"; done
    test -s "$dump" || exit 12
    test "${FAIL_RESTIC_BACKUP:-0}" != 1 || exit 1
fi
""",
    }
    for name, contents in fake_tools.items():
        executable = bin_dir / name
        executable.write_text(contents, encoding="utf-8")
        executable.chmod(0o700)

    backup_dir = tmp_path / "staging"
    calls = tmp_path / "restic-calls"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PGSERVICE": "synthetic-backup",
        "BACKUP_DIR": str(backup_dir),
        "BACKUP_TIMESTAMP": "20260101T000000Z",
        "RESTIC_REPOSITORY": "synthetic-repository",
        "RESTIC_PASSWORD_FILE": str(tmp_path / "restic-password"),
        "RESTIC_CALLS": str(calls),
        "FAIL_RESTIC_BACKUP": "1" if fail_upload else "0",
    }
    (tmp_path / "restic-password").write_text("synthetic", encoding="utf-8")
    script = PROJECT_ROOT / "ops" / "postgres" / "backup-offsite.sh"
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False,
    )
    dump = backup_dir / "rflow-20260101T000000Z.dump"

    if fail_upload:
        assert result.returncode != 0
        assert dump.is_file()
        assert calls.read_text(encoding="utf-8").splitlines()[0].startswith(
            "backup --no-cache --tag rflow "
        )
    else:
        assert result.returncode == 0, result.stderr
        assert not dump.exists()
        assert calls.read_text(encoding="utf-8").splitlines() == [
            f"backup --no-cache --tag rflow {dump}",
            "forget --no-cache --tag rflow --keep-daily 7 "
            "--keep-weekly 4 --keep-monthly 12 --prune",
        ]
