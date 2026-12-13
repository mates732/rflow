"""Tests for the WAL-safe SQLite backup and retention (scripts/*.sh).

All tests run against throwaway temporary directories/databases; the live
production database and production backup directories are never touched.
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

SCRIPTS = Path("/opt/rflow/infrastructure/scripts")
SQLITE_BACKUP = SCRIPTS / "backup-sqlite.sh"
BACKUP_ALL = SCRIPTS / "backup-all.sh"
RETENTION = SCRIPTS / "backup-retention.sh"

TABLES = ["companies", "prospects", "outbox", "contacts",
          "knowledge_entries", "observations"]


def _make_source(path: Path, version: int = 46, rows: int = 3, wal: bool = True):
    db = sqlite3.connect(path)
    if wal:
        db.execute("pragma journal_mode=WAL")
    for t in TABLES:
        db.execute(f'CREATE TABLE "{t}" (id INTEGER PRIMARY KEY, v TEXT)')
        db.executemany(f'INSERT INTO "{t}" (v) VALUES (?)', [(f"r{i}",) for i in range(rows)])
    db.execute(f"pragma user_version={version}")
    db.commit()
    db.close()


def _run(script: Path, env: dict):
    return subprocess.run(["bash", str(script)], env={**os.environ, **env},
                          capture_output=True, text=True)


def _env(tmp_path: Path, source: Path):
    return {
        "RFLOW_SQLITE_SOURCE": str(source),
        "RFLOW_SQLITE_BACKUP_DIR": str(tmp_path / "backups"),
        "RFLOW_SQLITE_LOG": str(tmp_path / "backup-sqlite.log"),
        "RFLOW_SQLITE_LOCK": str(tmp_path / "backup.lock"),
        "RFLOW_SQLITE_EXPECTED_VERSION": "46",
    }


def _valid_pairs(d: Path):
    out = []
    for p in d.glob("rflow-*.db"):
        cs = p.with_name(p.name + ".sha256")
        if not cs.exists() or p.stat().st_size == 0 or cs.stat().st_size == 0:
            continue
        expected = cs.read_text().split()[0]
        if expected == hashlib.sha256(p.read_bytes()).hexdigest():
            out.append(p)
    return out


# ── backup-sqlite.sh ──

def test_successful_wal_backup(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src, version=46, rows=3, wal=True)
    r = _run(SQLITE_BACKUP, _env(tmp_path, src))
    assert r.returncode == 0, r.stderr
    backups = list((tmp_path / "backups").glob("rflow-*.db"))
    assert len(backups) == 1
    bak = backups[0]
    assert bak.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "backups").stat().st_mode & 0o777 == 0o700
    assert Path(str(bak) + ".sha256").exists()
    db = sqlite3.connect(f"file:{bak}?mode=ro", uri=True)
    c = db.cursor()
    assert c.execute("pragma integrity_check").fetchone()[0] == "ok"
    assert c.execute("pragma user_version").fetchone()[0] == 46
    for t in TABLES:
        assert c.execute(f'select count(*) from "{t}"').fetchone()[0] == 3
    db.close()
    assert not list((tmp_path / "backups").glob(".rflow-*.tmp.db"))


def test_default_schema_version_accepts_current_v52(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src, version=52, rows=1, wal=True)
    env = _env(tmp_path, src)
    env.pop("RFLOW_SQLITE_EXPECTED_VERSION")

    r = _run(SQLITE_BACKUP, env)

    assert r.returncode == 0, r.stderr
    backup = _valid_pairs(tmp_path / "backups")[0]
    with sqlite3.connect(f"file:{backup}?mode=ro", uri=True) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 52
    manifest = Path(str(backup) + ".json")
    assert json.loads(manifest.read_text())["schema_version"] == 52


def test_invalid_expected_schema_version_fails_closed(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src, version=46)
    env = _env(tmp_path, src)
    env["RFLOW_SQLITE_EXPECTED_VERSION"] = "latest"

    r = _run(SQLITE_BACKUP, env)

    assert r.returncode != 0
    assert "must be a positive integer" in r.stderr
    assert not list((tmp_path / "backups").glob("rflow-*.db"))


def test_failed_verification_removes_temp(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src, version=45)  # wrong schema version -> verification fails
    r = _run(SQLITE_BACKUP, _env(tmp_path, src))
    assert r.returncode != 0
    assert not list((tmp_path / "backups").glob("rflow-*.db"))
    assert not list((tmp_path / "backups").glob(".rflow-*.tmp.db"))


def test_failed_creation_missing_source(tmp_path):
    r = _run(SQLITE_BACKUP, _env(tmp_path, tmp_path / "nope.db"))
    assert r.returncode != 0
    assert not list((tmp_path / "backups").glob("rflow-*.db"))


def test_no_overwrite_existing_backup(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src)
    assert _run(SQLITE_BACKUP, _env(tmp_path, src)).returncode == 0
    first = _valid_pairs(tmp_path / "backups")[0]
    first_bytes = first.read_bytes()
    first_hash = Path(str(first) + ".sha256").read_text()
    # Second run must not overwrite the first backup or its checksum.
    assert _run(SQLITE_BACKUP, _env(tmp_path, src)).returncode == 0
    assert first.read_bytes() == first_bytes
    assert Path(str(first) + ".sha256").read_text() == first_hash
    assert len(_valid_pairs(tmp_path / "backups")) == 2


def test_collision_timestamp_preserved(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src)
    backups = tmp_path / "backups"
    backups.mkdir()
    ts = subprocess.check_output(["date", "+%Y%m%d-%H%M%S"]).decode().strip()
    sentinel = backups / f"rflow-{ts}.db"
    sentinel.write_bytes(b"SENTINEL-DO-NOT-OVERWRITE")
    assert _run(SQLITE_BACKUP, _env(tmp_path, src)).returncode == 0
    assert sentinel.read_bytes() == b"SENTINEL-DO-NOT-OVERWRITE"
    assert len(list(backups.glob("rflow-*.db"))) >= 2  # a new file was created


def test_orphan_db_detected(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src)
    backups = tmp_path / "backups"; backups.mkdir()
    (backups / "rflow-orphan.db").write_bytes(b"x")
    _run(SQLITE_BACKUP, _env(tmp_path, src))
    log = (tmp_path / "backup-sqlite.log").read_text()
    assert "orphan .db without checksum" in log


def test_orphan_sha_detected(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src)
    backups = tmp_path / "backups"; backups.mkdir()
    (backups / "rflow-orphan.db.sha256").write_text("deadbeef\n")
    _run(SQLITE_BACKUP, _env(tmp_path, src))
    log = (tmp_path / "backup-sqlite.log").read_text()
    assert "orphan .sha256 without database" in log


def test_stale_tmp_detected(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src)
    backups = tmp_path / "backups"; backups.mkdir()
    (backups / ".rflow-stale.tmp.db").write_bytes(b"x")
    _run(SQLITE_BACKUP, _env(tmp_path, src))
    log = (tmp_path / "backup-sqlite.log").read_text()
    assert "stale temp file" in log


def test_concurrent_lock(tmp_path):
    src = tmp_path / "src.db"
    _make_source(src)
    env = _env(tmp_path, src)
    lock = env["RFLOW_SQLITE_LOCK"]
    holder = subprocess.Popen(["flock", lock, "sleep", "3"])
    time.sleep(0.4)
    try:
        r = _run(SQLITE_BACKUP, env)
        assert r.returncode != 0
        assert "already running" in r.stderr
    finally:
        holder.wait()


# ── backup-retention.sh ──

def _make_pair(d: Path, name: str, valid, mtime: float):
    db = d / f"{name}.db"
    db.write_bytes(b"DB:" + name.encode() * 10)
    cs = d / f"{name}.db.sha256"
    if valid is True:
        h = hashlib.sha256(db.read_bytes()).hexdigest()
        cs.write_text(f"{h}  {db}\n")
    elif valid is False:  # present but wrong checksum
        cs.write_text("0" * 64 + f"  {db}\n")
    # valid is None -> checksumless (no .sha256)
    os.utime(db, (mtime, mtime))
    if cs.exists():
        os.utime(cs, (mtime, mtime))


def _run_retention(tmp_path: Path, sqlite_dir: Path):
    env = {
        "RFLOW_SQLITE_BACKUP_DIR": str(sqlite_dir),
        "RFLOW_RETENTION_LOG": str(tmp_path / "ret.log"),
        "RFLOW_PG_BACKUP_DIR": str(tmp_path / "pg"),
        "RFLOW_REDIS_BACKUP_DIR": str(tmp_path / "redis"),
        "RFLOW_CONFIG_BACKUP_DIR": str(tmp_path / "cfg"),
    }
    return _run(RETENTION, env)


def test_retention_8_valid(tmp_path):
    d = tmp_path / "sqlite"; d.mkdir()
    base = time.time() - 1000
    names = []
    for i in range(8):
        name = f"rflow-0000{i}"
        _make_pair(d, name, True, base + i)
        names.append(name)
    _run_retention(tmp_path, d)
    remaining = {p.stem for p in _valid_pairs(d)}
    assert len(remaining) == 7
    assert names[0] not in remaining  # oldest valid removed
    assert names[-1] in remaining    # newest kept


def test_retention_6_valid_plus_invalid(tmp_path):
    d = tmp_path / "sqlite"; d.mkdir()
    base = time.time() - 1000
    for i in range(6):
        _make_pair(d, f"rflow-v{i}", True, base + i)
    _make_pair(d, "rflow-bad1", None, base + 10)   # checksumless
    _make_pair(d, "rflow-bad2", False, base + 11)  # wrong checksum
    (d / "rflow-bad3.db.sha256").write_text("00\n")  # orphan sha
    _run_retention(tmp_path, d)
    assert len(_valid_pairs(d)) == 6               # all valid kept (<=7)
    assert (d / "rflow-bad1.db").exists()       # invalid preserved
    assert (d / "rflow-bad2.db").exists()
    assert (d / "rflow-bad3.db.sha256").exists()


def test_retention_checksumless_newer(tmp_path):
    d = tmp_path / "sqlite"; d.mkdir()
    base = time.time() - 1000
    for i in range(5):
        _make_pair(d, f"rflow-v{i}", True, base + i)      # older valid
    _make_pair(d, "rflow-new1", None, base + 100)         # newer checksumless
    _make_pair(d, "rflow-new2", None, base + 101)
    _run_retention(tmp_path, d)
    assert len(_valid_pairs(d)) == 5                 # valid not pushed out
    assert (d / "rflow-new1.db").exists()         # checksumless preserved


def test_retention_single_valid(tmp_path):
    d = tmp_path / "sqlite"; d.mkdir()
    _make_pair(d, "rflow-only", True, time.time() - 500)
    for i in range(4):
        _make_pair(d, f"rflow-bad{i}", None, time.time() - 400 + i)
    _run_retention(tmp_path, d)
    assert (d / "rflow-only.db").exists()         # last valid never deleted
    assert len(_valid_pairs(d)) == 1


def test_retention_invalid_checksum_preserved(tmp_path):
    d = tmp_path / "sqlite"; d.mkdir()
    base = time.time() - 1000
    for i in range(8):                               # 8 valid -> one must go
        _make_pair(d, f"rflow-v{i}", True, base + i)
    _make_pair(d, "rflow-wrong", False, base + 50)
    _run_retention(tmp_path, d)
    assert (d / "rflow-wrong.db").exists()        # invalid preserved
    assert (d / "rflow-wrong.db.sha256").exists()
    assert len(_valid_pairs(d)) == 7


# ── backup-all.sh propagation ──

def _stub_scripts(dirpath: Path, sqlite_rc: int):
    dirpath.mkdir()
    for name in ("backup-postgres.sh", "backup-redis.sh", "backup-config.sh"):
        p = dirpath / name; p.write_text("#!/bin/bash\nexit 0\n"); p.chmod(0o755)
    (dirpath / "backup-retention.sh").write_text("#!/bin/bash\nexit 0\n")
    (dirpath / "backup-retention.sh").chmod(0o755)
    s = dirpath / "backup-sqlite.sh"; s.write_text(f"#!/bin/bash\nexit {sqlite_rc}\n"); s.chmod(0o755)


def test_backup_all_propagates_sqlite_failure(tmp_path):
    sdir = tmp_path / "scripts"; _stub_scripts(sdir, sqlite_rc=1)
    log = tmp_path / "all.log"
    r = _run(BACKUP_ALL, {"RFLOW_BACKUP_SCRIPTS": str(sdir), "RFLOW_BACKUP_LOG": str(log),
                          "RFLOW_FAILURE_MARKER": str(tmp_path / "failure.json")})
    assert r.returncode != 0
    assert "completed with ERRORS" in log.read_text()


def test_backup_all_success(tmp_path):
    sdir = tmp_path / "scripts"; _stub_scripts(sdir, sqlite_rc=0)
    log = tmp_path / "all.log"
    r = _run(BACKUP_ALL, {"RFLOW_BACKUP_SCRIPTS": str(sdir), "RFLOW_BACKUP_LOG": str(log),
                          "RFLOW_FAILURE_MARKER": str(tmp_path / "failure.json")})
    assert r.returncode == 0, r.stderr
    assert "=== Full backup completed ===" in log.read_text()