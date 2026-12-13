"""Tests for recovery pair discovery, verification, manifest, offsite replication.

All tests use isolated temporary directories and a stub rclone; production data
and real remotes are never touched.
"""

import hashlib
import os
import sqlite3
import subprocess
from pathlib import Path

SCRIPTS = Path("/opt/rflow/infrastructure/scripts")
VERIFY = SCRIPTS / "verify-backup.sh"
DISCOVER = SCRIPTS / "discover-latest-backup.sh"
SQLITE_BACKUP = SCRIPTS / "backup-sqlite.sh"
REPLICATE = SCRIPTS / "replicate-offsite.sh"

TABLES = ["companies", "prospects", "outbox", "contacts",
          "knowledge_entries", "observations"]


def _run(script, env=None, args=None):
    return subprocess.run(["bash", str(script)] + (args or []),
                          env={**os.environ, **(env or {})},
                          capture_output=True, text=True)


def _make_db(path: Path, version=52, rows=2, wal=True):
    db = sqlite3.connect(path)
    if wal:
        db.execute("pragma journal_mode=WAL")
    for t in TABLES:
        db.execute(f'CREATE TABLE "{t}" (id INTEGER PRIMARY KEY, v TEXT)')
        db.executemany(f'INSERT INTO "{t}" (v) VALUES (?)', [(f"r{i}",) for i in range(rows)])
    db.execute(f"pragma user_version={version}")
    db.commit(); db.close()


def _pair(d: Path, name="rflow-20260101-000000", version=52, checksum=True, corrupt=False):
    db = d / f"{name}.db"
    if corrupt:
        db.write_bytes(b"this is not a sqlite database")
    else:
        _make_db(db, version=version)
    if checksum:
        h = hashlib.sha256(db.read_bytes()).hexdigest()
        (d / f"{name}.db.sha256").write_text(f"{h}  {db}\n")
    return db


# ── verify-backup.sh ──

def test_verify_valid(tmp_path):
    db = _pair(tmp_path)
    r = _run(VERIFY, args=[str(db)])
    assert r.returncode == 0 and r.stdout.strip() == "OK"


def test_verify_missing_checksum(tmp_path):
    db = _pair(tmp_path, checksum=False)
    assert _run(VERIFY, args=[str(db)]).returncode != 0


def test_verify_bad_checksum(tmp_path):
    db = _pair(tmp_path)
    Path(str(db) + ".sha256").write_text("0" * 64 + f"  {db}\n")
    assert _run(VERIFY, args=[str(db)]).returncode != 0


def test_verify_corrupt_db(tmp_path):
    db = _pair(tmp_path, corrupt=True)  # checksum matches garbage
    assert _run(VERIFY, args=[str(db)]).returncode != 0


def test_verify_wrong_version(tmp_path):
    db = _pair(tmp_path, version=51)
    assert _run(VERIFY, args=[str(db)]).returncode != 0


# ── discover-latest-backup.sh ──

def test_discover_valid(tmp_path):
    db = _pair(tmp_path)
    r = _run(DISCOVER, args=[str(tmp_path)])
    assert r.returncode == 0 and r.stdout.strip() == str(db)


def test_discover_newest_invalid_older_valid(tmp_path):
    _pair(tmp_path, "rflow-20260101-000000", version=52)          # older valid
    bad = _pair(tmp_path, "rflow-20260102-000000", corrupt=True)  # newer corrupt
    r = _run(DISCOVER, args=[str(tmp_path)])
    assert r.returncode == 0
    assert r.stdout.strip().endswith("rflow-20260101-000000.db")
    assert bad.exists()


def test_discover_none_valid(tmp_path):
    _pair(tmp_path, corrupt=True)
    assert _run(DISCOVER, args=[str(tmp_path), "46"]).returncode != 0


# ── manifest ──

def _backup_env(tmp_path, src):
    return {"RFLOW_SQLITE_SOURCE": str(src),
            "RFLOW_SQLITE_BACKUP_DIR": str(tmp_path / "backups"),
            "RFLOW_SQLITE_LOG": str(tmp_path / "b.log"),
            "RFLOW_SQLITE_LOCK": str(tmp_path / "b.lock"),
            "RFLOW_SQLITE_EXPECTED_VERSION": "52"}


def test_manifest_success(tmp_path):
    src = tmp_path / "src.db"; _make_db(src)
    assert _run(SQLITE_BACKUP, _backup_env(tmp_path, src)).returncode == 0
    db = next((tmp_path / "backups").glob("rflow-*.db"))
    m = Path(str(db) + ".json")
    assert m.exists()
    import json
    data = json.loads(m.read_text())
    assert data["type"] == "sqlite" and data["schema_version"] == 52
    assert data["verification"] == "ok" and len(data["sha256"]) == 64
    assert "host" in data and "timestamp" in data
    text = m.read_text().lower()
    for bad in ("password", "token", "secret", "@"):
        assert bad not in text


def test_manifest_absent_on_failure(tmp_path):
    src = tmp_path / "src.db"; _make_db(src, version=51)  # verification fails
    assert _run(SQLITE_BACKUP, _backup_env(tmp_path, src)).returncode != 0
    assert not list((tmp_path / "backups").glob("rflow-*.json"))


# ── replicate-offsite.sh ──

def _stub_rclone(tmp_path, rc=0):
    args = tmp_path / "rclone-args.txt"
    stub = tmp_path / "rclone"
    stub.write_text(f'#!/bin/bash\necho "$@" >> {args}\nexit {rc}\n')
    stub.chmod(0o755)
    return stub, args


def test_offsite_not_configured(tmp_path):
    r = _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "", "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log")})
    assert r.returncode == 0


def test_offsite_required_not_configured(tmp_path):
    r = _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "", "RFLOW_OFFSITE_REQUIRED": "1",
                         "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log")})
    assert r.returncode != 0


def test_offsite_success_non_destructive(tmp_path):
    stub, args = _stub_rclone(tmp_path, rc=0)
    src = tmp_path / "bk"; src.mkdir()
    r = _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "offsite:test", "RFLOW_RCLONE_BIN": str(stub),
                         "RFLOW_BACKUP_SRC": str(src), "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log")})
    assert r.returncode == 0
    a = args.read_text()
    assert "copy" in a and "--ignore-existing" in a and " sync" not in a


def test_offsite_failure_keeps_local(tmp_path):
    stub, _ = _stub_rclone(tmp_path, rc=1)
    src = tmp_path / "bk"; src.mkdir()
    local = src / "rflow-x.db"; local.write_bytes(b"KEEP")
    r = _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "offsite:test", "RFLOW_RCLONE_BIN": str(stub),
                         "RFLOW_BACKUP_SRC": str(src), "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log")})
    assert r.returncode != 0
    assert local.read_bytes() == b"KEEP"  # local backup intact after failure