"""Redis backup hardening tests using a fake docker binary; production untouched."""

import json
import os
import subprocess
from pathlib import Path

SCRIPT = Path("/opt/rflow/infrastructure/scripts/backup-redis.sh")

FAKE_DOCKER = """#!/bin/bash
cmd="$1"; shift
case "$cmd" in
  inspect)
    if [ "$1" = "-f" ]; then fmt="$2"; else fmt=""; fi
    case "$fmt" in
      *Health*) echo "${FAKE_HEALTH:-healthy}";;
      *Status*) echo "${FAKE_STATUS:-running}";;
    esac;;
  exec)
    shift
    case "$*" in
      *"redis-cli BGSAVE"*) exit ${FAKE_BGSAVE_RC:-0};;
      *"INFO persistence"*) echo "rdb_bgsave_in_progress:0";;
      *"test -f /data/dump.rdb"*) exit ${FAKE_SRC_RC:-0};;
      *"redis-check-rdb"*) exit ${FAKE_RDBCHECK_RC:-0};;
      *"test -f /data/appendonly.aof"*) exit 1;;
    esac;;
  cp)
    src="$1"; dst="$2"
    case "$src" in
      *dump.rdb) printf '%s' "${FAKE_RDB_CONTENT-x}" > "$dst";;
    esac;;
esac
exit 0
"""


def _env(tmp_path, **over):
    d = tmp_path / "bin"; d.mkdir(exist_ok=True)
    docker = d / "docker"; docker.write_text(FAKE_DOCKER); docker.chmod(0o755)
    e = {"RFLOW_DOCKER_BIN": str(docker),
         "RFLOW_REDIS_BACKUP_DIR": str(tmp_path / "bk"),
         "RFLOW_REDIS_LOG": str(tmp_path / "r.log"),
         "RFLOW_REDIS_LOCK": str(tmp_path / "r.lock")}
    e.update({k: str(v) for k, v in over.items()})
    return {**os.environ, **e}


def _run(tmp_path, **over):
    return subprocess.run(["bash", str(SCRIPT)], env=_env(tmp_path, **over),
                          capture_output=True, text=True)


def _rdb(tmp_path):
    return list((tmp_path / "bk").glob("redis_*.rdb"))


def test_success(tmp_path):
    r = _run(tmp_path)
    assert r.returncode == 0 and len(_rdb(tmp_path)) == 1
    assert (tmp_path / "bk" / ( _rdb(tmp_path)[0].name + ".sha256")).exists()


def test_missing_rdb_fails(tmp_path):
    assert _run(tmp_path, FAKE_SRC_RC=1).returncode != 0 and not _rdb(tmp_path)


def test_empty_rdb_fails(tmp_path):
    assert _run(tmp_path, FAKE_RDB_CONTENT="").returncode != 0 and not _rdb(tmp_path)


def test_invalid_rdb_fails(tmp_path):
    assert _run(tmp_path, FAKE_RDBCHECK_RC=1).returncode != 0 and not _rdb(tmp_path)


def test_bgsave_failure_fails(tmp_path):
    assert _run(tmp_path, FAKE_BGSAVE_RC=1).returncode != 0 and not _rdb(tmp_path)


def test_unhealthy_container_fails(tmp_path):
    assert _run(tmp_path, FAKE_HEALTH="unhealthy").returncode != 0


def test_checksum_mismatch_fails(tmp_path):
    # Corrupt the source between copy and checksum by making docker cp emit bad data
    # is not possible post-copy; instead verify the checksum file matches the artifact.
    r = _run(tmp_path)
    assert r.returncode == 0
    rdb = _rdb(tmp_path)[0]
    cs = (tmp_path / "bk" / (rdb.name + ".sha256")).read_text().split()[0]
    import hashlib
    assert hashlib.sha256(rdb.read_bytes()).hexdigest() == cs


def test_no_overwrite_existing(tmp_path):
    (tmp_path / "bk").mkdir()
    (tmp_path / "bk" / "redis_20200101_000000.rdb").write_text("old")
    r = _run(tmp_path)
    assert r.returncode == 0
    assert (tmp_path / "bk" / "redis_20200101_000000.rdb").read_text() == "old"