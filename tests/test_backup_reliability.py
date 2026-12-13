"""Reliability tests: fail-closed propagation, retention gating, manifest states.

Isolated temporary dirs and a stub rclone only; production is never touched.
"""

import json
import os
import subprocess
from pathlib import Path

SCRIPTS = Path("/opt/rflow/infrastructure/scripts")
BACKUP_ALL = SCRIPTS / "backup-all.sh"
REPLICATE = SCRIPTS / "replicate-offsite.sh"
SERVICE = Path("/etc/systemd/system/rflow-backup.service")
SERVICE_DROPIN = SERVICE.parent / "rflow-backup.service.d" / "10-canonical-backup-paths.conf"


def _run(script, env=None):
    return subprocess.run(["bash", str(script)], env={**os.environ, **(env or {})},
                          capture_output=True, text=True)


def _stub_scripts(d: Path, rcs: dict, retention_marker: Path = None):
    d.mkdir(exist_ok=True)
    for name in ("backup-sqlite.sh", "backup-postgres.sh", "backup-redis.sh", "backup-config.sh"):
        rc = rcs.get(name, 0)
        (d / name).write_text(f"#!/bin/bash\nexit {rc}\n"); (d / name).chmod(0o755)
    ret = "#!/bin/bash\n"
    if retention_marker is not None:
        ret += f"touch {retention_marker}\n"
    ret += f"exit {rcs.get('backup-retention.sh', 0)}\n"
    (d / "backup-retention.sh").write_text(ret); (d / "backup-retention.sh").chmod(0o755)
    (d / "replicate-offsite.sh").write_text(f"#!/bin/bash\nexit {rcs.get('replicate-offsite.sh', 0)}\n")
    (d / "replicate-offsite.sh").chmod(0o755)


def _all(tmp_path, rcs, marker=None):
    sdir = tmp_path / "scripts"
    _stub_scripts(sdir, rcs, marker)
    log = tmp_path / "all.log"
    r = _run(BACKUP_ALL, {"RFLOW_BACKUP_SCRIPTS": str(sdir), "RFLOW_BACKUP_LOG": str(log),
                          "RFLOW_BACKUP_FORCE_CONFIG": "1",
                          "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                          "RFLOW_RCLONE_REMOTE": "",
                          "RFLOW_OFFSITE_REQUIRED": "0",
                          "RFLOW_FAILURE_MARKER": str(tmp_path / "failure.json")})
    return r, log.read_text()


def test_all_success(tmp_path):
    r, log = _all(tmp_path, {})
    assert r.returncode == 0 and "Overall: SUCCESS" in log


def test_sqlite_failure(tmp_path):
    r, log = _all(tmp_path, {"backup-sqlite.sh": 1})
    assert r.returncode != 0 and "SQLite=FAILED" in log and "Overall: FAILED" in log


def test_postgres_failure(tmp_path):
    r, log = _all(tmp_path, {"backup-postgres.sh": 1})
    assert r.returncode != 0 and "PostgreSQL=FAILED" in log


def test_redis_failure(tmp_path):
    r, log = _all(tmp_path, {"backup-redis.sh": 1})
    assert r.returncode != 0 and "Redis=FAILED" in log


def test_config_failure(tmp_path):
    r, log = _all(tmp_path, {"backup-config.sh": 1})
    assert r.returncode != 0 and "Config=FAILED" in log


def test_multiple_failures_captured(tmp_path):
    r, log = _all(tmp_path, {"backup-sqlite.sh": 1, "backup-redis.sh": 1})
    assert r.returncode != 0
    assert "SQLite=FAILED" in log and "Redis=FAILED" in log and "PostgreSQL=SUCCESS" in log


def test_retention_skipped_after_failure(tmp_path):
    marker = tmp_path / "retention-ran"
    r, log = _all(tmp_path, {"backup-sqlite.sh": 1}, marker=marker)
    assert r.returncode != 0
    assert not marker.exists() and "Retention=SKIPPED" in log


def test_retention_failure_fails_overall(tmp_path):
    r, log = _run_all_with(
        tmp_path, {"backup-retention.sh": 1},
        {"offsite_state": "verified", "RFLOW_RCLONE_REMOTE": "rflow-crypt:test"},
    )
    assert r.returncode != 0 and "Retention=FAILED" in log


def test_local_failure_skips_offsite(tmp_path):
    marker = tmp_path / "offsite-ran"
    sdir = tmp_path / "scripts"
    _stub_scripts(sdir, {"backup-sqlite.sh": 1})
    (sdir / "replicate-offsite.sh").write_text(f"#!/bin/bash\ntouch {marker}\nexit 0\n")
    (sdir / "replicate-offsite.sh").chmod(0o755)
    log = tmp_path / "all.log"
    r = _run(BACKUP_ALL, {"RFLOW_BACKUP_SCRIPTS": str(sdir), "RFLOW_BACKUP_LOG": str(log),
                          "RFLOW_BACKUP_FORCE_CONFIG": "1",
                          "RFLOW_FAILURE_MARKER": str(tmp_path / "failure.json")})
    assert r.returncode != 0
    assert not marker.exists() and "Offsite=SKIPPED" in log.read_text()


# ── manifest offsite states ──

def _manifest_dir(tmp_path, state="pending"):
    d = tmp_path / "bk" / "db" / "sqlite"; d.mkdir(parents=True, exist_ok=True)
    m = {"filename": "rflow-x.db", "type": "sqlite", "offsite": state}
    (d / "rflow-x.db.json").write_text(json.dumps(m))
    return d


def test_required_offsite_unverified_manifest_fails_and_skips_retention(tmp_path):
    marker = tmp_path / "retention-ran"
    r, log = _run_all_with(
        tmp_path, {}, {
            "offsite_state": "pending",
            "RFLOW_RCLONE_REMOTE": "rflow-crypt:test",
            "RFLOW_OFFSITE_REQUIRED": "1",
        },
        marker=marker,
    )
    assert r.returncode != 0
    assert not marker.exists()
    assert "Offsite=FAILED" in log and "Retention=SKIPPED" in log
    failure = json.loads((tmp_path / "failure.json").read_text())
    assert failure["component"] == "offsite-verification"


def test_required_offsite_missing_manifest_fails(tmp_path):
    r, log = _run_all_with(
        tmp_path, {}, {
            "RFLOW_RCLONE_REMOTE": "rflow-crypt:test",
            "RFLOW_OFFSITE_REQUIRED": "1",
        },
    )
    assert r.returncode != 0
    assert "Offsite=FAILED" in log and "Overall: FAILED" in log


def _stub_rclone(tmp_path, copy_rc=0, check_rc=0):
    stub = tmp_path / "rclone"
    stub.write_text(
        "#!/bin/bash\n"
        f'if [ "$1" = "check" ]; then exit {check_rc}; fi\n'
        f"exit {copy_rc}\n")
    stub.chmod(0o755)
    return stub


def _rep(tmp_path, stub, verify=False, sync_manifest=False, extra_env=None):
    return _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "offsite:test", "RFLOW_RCLONE_BIN": str(stub),
                            "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                            "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log"),
                            "RFLOW_OFFSITE_VERIFY": "1" if verify else "0",
                            "RFLOW_OFFSITE_SYNC_MANIFEST": "1" if sync_manifest else "0",
                            **(extra_env or {})})


def test_manifest_pending_when_not_configured(tmp_path):
    d = _manifest_dir(tmp_path)
    _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "", "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                     "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log")})
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "pending"


def test_manifest_uploaded(tmp_path):
    d = _manifest_dir(tmp_path); stub = _stub_rclone(tmp_path, copy_rc=0)
    assert _rep(tmp_path, stub).returncode == 0
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "uploaded"


def test_manifest_verified(tmp_path):
    d = _manifest_dir(tmp_path); stub = _stub_rclone(tmp_path, copy_rc=0, check_rc=0)
    assert _rep(tmp_path, stub, verify=True).returncode == 0
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "verified"


def _manifest_sync_fixture(tmp_path, remote_payload=None):
    d = _manifest_dir(tmp_path)
    name = "rflow-x.db"
    (d / name).write_text("synthetic backup")
    (d / f"{name}.sha256").write_text("synthetic checksum\n")
    remote = tmp_path / "remote-manifest.json"
    payload = json.loads((d / f"{name}.json").read_text())
    if remote_payload is not None:
        payload.update(remote_payload)
    remote.write_text(json.dumps(payload))
    calls = tmp_path / "rclone-calls.txt"
    stub = tmp_path / "rclone"
    stub.write_text(
        "#!/bin/bash\n"
        "set -eu\n"
        'printf "%s\\n" "$*" >> "$FAKE_RCLONE_CALLS"\n'
        'case "$1" in\n'
        '  copy|check) exit 0 ;;\n'
        '  cat) cat "$FAKE_REMOTE_MANIFEST" ;;\n'
        '  copyto) cp "$2" "$FAKE_REMOTE_MANIFEST" ;;\n'
        '  *) exit 2 ;;\n'
        'esac\n'
    )
    stub.chmod(0o755)
    env = {
        "FAKE_RCLONE_CALLS": str(calls),
        "FAKE_REMOTE_MANIFEST": str(remote),
    }
    return d, remote, calls, stub, env


def test_remote_manifest_sync_is_explicitly_opt_in(tmp_path):
    d, remote, calls, stub, env = _manifest_sync_fixture(tmp_path)

    result = _rep(tmp_path, stub, verify=True, extra_env=env)

    assert result.returncode == 0
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "verified"
    assert json.loads(remote.read_text())["offsite"] == "pending"
    assert "cat " not in calls.read_text()
    assert "copyto " not in calls.read_text()


def test_remote_manifest_sync_updates_only_matching_pending_metadata(tmp_path):
    d, remote, calls, stub, env = _manifest_sync_fixture(tmp_path)

    result = _rep(tmp_path, stub, verify=True, sync_manifest=True, extra_env=env)

    assert result.returncode == 0
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "verified"
    assert json.loads(remote.read_text())["offsite"] == "verified"
    recorded_calls = calls.read_text()
    assert "cat " in recorded_calls
    assert "copyto " in recorded_calls


def test_remote_manifest_sync_refuses_unrelated_remote_metadata(tmp_path):
    d, remote, calls, stub, env = _manifest_sync_fixture(
        tmp_path, remote_payload={"unexpected": "different"}
    )
    before = remote.read_text()

    result = _rep(tmp_path, stub, verify=True, sync_manifest=True, extra_env=env)

    assert result.returncode != 0
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "verified"
    assert remote.read_text() == before
    assert "copyto " not in calls.read_text()


def test_manifest_failed(tmp_path):
    d = _manifest_dir(tmp_path); stub = _stub_rclone(tmp_path, copy_rc=1)
    assert _rep(tmp_path, stub).returncode != 0
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "failed"


def test_manifest_verified_not_downgraded(tmp_path):
    d = _manifest_dir(tmp_path)
    (d / "rflow-x.db.json").write_text(json.dumps(
        {"filename": "rflow-x.db", "type": "sqlite", "offsite": "verified"}))
    stub = _stub_rclone(tmp_path, copy_rc=1)
    _rep(tmp_path, stub)
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "verified"


def test_manifest_no_secrets(tmp_path):
    d = _manifest_dir(tmp_path); stub = _stub_rclone(tmp_path)
    _rep(tmp_path, stub)
    text = (d / "rflow-x.db.json").read_text().lower()
    for bad in ("password", "token", "secret", "@"):
        assert bad not in text


# ── systemd unit (static) ──

def test_service_is_fail_closed_oneshot():
    txt = SERVICE.read_text()
    assert "Type=oneshot" in txt
    assert "User=youruser" in txt
    assert "ExecStart=/opt/rflow/infrastructure/scripts/backup-all.sh" in txt
    assert "EnvironmentFile=/opt/rflow/infrastructure/backups.env" in txt
    dropin = SERVICE_DROPIN.read_text()
    assert (
        "Environment=RFLOW_SQLITE_SOURCE=/opt/rflow/data/rflow.db"
        in dropin
    )
    assert (
        "Environment=RFLOW_BACKUP_SCRIPTS=/opt/rflow/infrastructure/scripts"
        in dropin
    )


def test_replicate_crypt_remote_verified(tmp_path):
    d = tmp_path / "bk" / "db" / "sqlite"; d.mkdir(parents=True)
    (d / "rflow-x.db.json").write_text(json.dumps(
        {"filename": "rflow-x.db", "type": "sqlite", "offsite": "pending"}))
    stub = tmp_path / "rclone"
    stub.write_text('#!/bin/bash\nif [ "$1" = "check" ]; then exit 0; fi\nexit 0\n')
    stub.chmod(0o755)
    r = _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "rflow-crypt:", "RFLOW_RCLONE_BIN": str(stub),
                         "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                         "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log"),
                         "RFLOW_OFFSITE_VERIFY": "1"})
    assert r.returncode == 0
    assert json.loads((d / "rflow-x.db.json").read_text())["offsite"] == "verified"


def test_reject_unencrypted_remote(tmp_path):
    args = tmp_path / "args.txt"
    stub = tmp_path / "rclone"
    stub.write_text(f'#!/bin/bash\necho "$@" >> {args}\nexit 0\n'); stub.chmod(0o755)
    r = _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "onedrive:", "RFLOW_RCLONE_BIN": str(stub),
                         "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                         "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log")})
    assert r.returncode != 0
    assert not args.exists()  # rclone never invoked


def test_invalid_binary_path(tmp_path):
    r = _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "rflow-crypt:",
                         "RFLOW_RCLONE_BIN": "/nonexistent/rclone",
                         "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                         "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log")})
    assert r.returncode != 0


def test_no_upload_when_unconfigured(tmp_path):
    args = tmp_path / "args.txt"
    stub = tmp_path / "rclone"
    stub.write_text(f'#!/bin/bash\necho "$@" >> {args}\nexit 0\n'); stub.chmod(0o755)
    r = _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "", "RFLOW_RCLONE_BIN": str(stub),
                         "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                         "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log")})
    assert r.returncode == 0
    assert not args.exists()  # no rclone call, no upload


def _run_all_with(tmp_path, rcs, extra_env, marker=None):
    sdir = tmp_path / "scripts"
    _stub_scripts(sdir, rcs, marker)
    log = tmp_path / "all.log"
    backup_root = tmp_path / "bk"
    if extra_env.get("offsite_state"):
        _manifest_dir(tmp_path, extra_env["offsite_state"])
    env = {
        "RFLOW_BACKUP_SCRIPTS": str(sdir),
        "RFLOW_BACKUP_LOG": str(log),
        "RFLOW_BACKUP_FORCE_CONFIG": "1",
        "RFLOW_BACKUP_SRC": str(backup_root),
        "RFLOW_RCLONE_REMOTE": "",
        "RFLOW_OFFSITE_REQUIRED": "0",
        "RFLOW_FAILURE_MARKER": str(tmp_path / "failure.json"),
        **{key: value for key, value in extra_env.items() if key != "offsite_state"},
    }
    r = _run(BACKUP_ALL, env)
    return r, log.read_text()


def test_skip_retention_override_never_invokes_retention(tmp_path):
    marker = tmp_path / "retention-ran"
    r, log = _run_all_with(tmp_path, {}, {"RFLOW_SKIP_RETENTION": "1"}, marker=marker)
    assert r.returncode == 0
    assert not marker.exists()
    assert "Retention=SKIPPED (explicit override)" in log


def test_skip_retention_still_replicates(tmp_path):
    args = tmp_path / "offsite-args"
    sdir = tmp_path / "scripts"
    _stub_scripts(sdir, {})
    (sdir / "replicate-offsite.sh").write_text(f"#!/bin/bash\necho ran >> {args}\nexit 0\n")
    (sdir / "replicate-offsite.sh").chmod(0o755)
    _manifest_dir(tmp_path, "verified")
    log = tmp_path / "all.log"
    r = _run(BACKUP_ALL, {"RFLOW_BACKUP_SCRIPTS": str(sdir), "RFLOW_BACKUP_LOG": str(log),
                          "RFLOW_BACKUP_FORCE_CONFIG": "1", "RFLOW_SKIP_RETENTION": "1",
                          "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                          "RFLOW_RCLONE_REMOTE": "rflow-crypt:test",
                          "RFLOW_FAILURE_MARKER": str(tmp_path / "failure.json")})
    assert r.returncode == 0 and args.exists() and "Offsite=SUCCESS" in log.read_text()


def test_skip_retention_local_failure_skips_both(tmp_path):
    marker = tmp_path / "retention-ran"
    r, log = _run_all_with(tmp_path, {"backup-sqlite.sh": 1},
                           {"RFLOW_SKIP_RETENTION": "1"}, marker=marker)
    assert r.returncode != 0
    assert not marker.exists()
    assert "Retention=SKIPPED (explicit override)" in log and "Offsite=SKIPPED" in log


def test_default_behavior_runs_retention(tmp_path):
    marker = tmp_path / "retention-ran"
    r, log = _run_all_with(
        tmp_path, {}, {"offsite_state": "verified", "RFLOW_RCLONE_REMOTE": "rflow-crypt:test"},
        marker=marker,
    )
    assert r.returncode == 0 and marker.exists() and "Retention=SUCCESS" in log


def test_non_one_values_do_not_bypass(tmp_path):
    for val in ("0", "", "true", "2"):
        marker = tmp_path / f"retention-ran-{val or 'empty'}"
        r, log = _run_all_with(
            tmp_path, {},
            {
                "RFLOW_SKIP_RETENTION": val,
                "offsite_state": "verified",
                "RFLOW_RCLONE_REMOTE": "rflow-crypt:test",
            },
            marker=marker,
        )
        assert r.returncode == 0 and marker.exists() and "Retention=SUCCESS" in log


# ── scoped per-artifact offsite verification ──

def _artifact_dir(tmp_path, name="rflow-x.db"):
    d = tmp_path / "bk" / "db" / "sqlite"; d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("data")
    (d / f"{name}.sha256").write_text("hash")
    (d / f"{name}.json").write_text(json.dumps(
        {"filename": name, "type": "sqlite", "offsite": "pending"}))
    return d


def _rec_stub(tmp_path, check_rc=0, copy_rc=0):
    args = tmp_path / "args.txt"
    stub = tmp_path / "rclone"
    stub.write_text(
        "#!/bin/bash\n"
        f'echo "$@" >> {args}\n'
        f'if [ "$1" = "check" ]; then exit {check_rc}; fi\n'
        f"exit {copy_rc}\n")
    stub.chmod(0o755)
    return stub, args


def _verify(tmp_path, stub):
    return _run(REPLICATE, {"RFLOW_RCLONE_REMOTE": "rflow-crypt:", "RFLOW_RCLONE_BIN": str(stub),
                            "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
                            "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log"),
                            "RFLOW_OFFSITE_VERIFY": "1"})


def _offsite(tmp_path, name="rflow-x.db"):
    return json.loads((tmp_path / "bk" / "db" / "sqlite" / f"{name}.json").read_text())["offsite"]


def test_scoped_verify_success(tmp_path):
    _artifact_dir(tmp_path); stub, _ = _rec_stub(tmp_path, check_rc=0)
    assert _verify(tmp_path, stub).returncode == 0
    assert _offsite(tmp_path) == "verified"


def test_scoped_verify_uses_one_way_and_exact_file(tmp_path):
    _artifact_dir(tmp_path); stub, args = _rec_stub(tmp_path, check_rc=0)
    _verify(tmp_path, stub)
    text = args.read_text()
    assert "--one-way" in text
    assert "rflow-x.db" in text and "first-restore-test" not in text


def test_scoped_verify_ignores_remote_only_dir(tmp_path):
    # Remote-only content is never referenced; one-way check passes.
    _artifact_dir(tmp_path); stub, args = _rec_stub(tmp_path, check_rc=0)
    _verify(tmp_path, stub)
    assert _offsite(tmp_path) == "verified"
    assert "first-restore-test" not in args.read_text()


def test_scoped_verify_missing_remote_fails(tmp_path):
    _artifact_dir(tmp_path); stub, _ = _rec_stub(tmp_path, check_rc=1)
    assert _verify(tmp_path, stub).returncode == 0
    assert _offsite(tmp_path) == "uploaded"


def test_scoped_verify_missing_remote_fails_when_required(tmp_path):
    _artifact_dir(tmp_path)
    stub, _ = _rec_stub(tmp_path, check_rc=1)
    result = _run(REPLICATE, {
        "RFLOW_RCLONE_REMOTE": "rflow-crypt:test",
        "RFLOW_RCLONE_BIN": str(stub),
        "RFLOW_BACKUP_SRC": str(tmp_path / "bk"),
        "RFLOW_OFFSITE_LOG": str(tmp_path / "o.log"),
        "RFLOW_OFFSITE_VERIFY": "1",
        "RFLOW_OFFSITE_REQUIRED": "1",
    })
    assert result.returncode != 0
    assert _offsite(tmp_path) == "uploaded"


def test_scoped_verify_mismatch_fails(tmp_path):
    _artifact_dir(tmp_path); stub, _ = _rec_stub(tmp_path, check_rc=1)
    _verify(tmp_path, stub)
    assert _offsite(tmp_path) != "verified"


def test_scoped_verify_never_verified_on_failure(tmp_path):
    _artifact_dir(tmp_path); stub, _ = _rec_stub(tmp_path, check_rc=1)
    _verify(tmp_path, stub)
    assert _offsite(tmp_path) == "uploaded"


def test_copy_remains_ignore_existing(tmp_path):
    _artifact_dir(tmp_path); stub, args = _rec_stub(tmp_path, check_rc=0)
    _verify(tmp_path, stub)
    assert "--ignore-existing" in args.read_text()


# ── failure marker / alerting ──

def _marker_run(tmp_path, rcs, marker):
    sdir = tmp_path / "scripts"
    _stub_scripts(sdir, rcs)
    log = tmp_path / "all.log"
    r = _run(BACKUP_ALL, {"RFLOW_BACKUP_SCRIPTS": str(sdir), "RFLOW_BACKUP_LOG": str(log),
                          "RFLOW_BACKUP_FORCE_CONFIG": "1",
                          "RFLOW_FAILURE_MARKER": str(marker),
                          "RFLOW_BACKUP_SRC": str(tmp_path / "backup-data")})
    return r, log.read_text()


def test_failure_marker_created_on_local_failure(tmp_path):
    marker = tmp_path / "failure.json"
    r, _ = _marker_run(tmp_path, {"backup-sqlite.sh": 1}, marker)
    assert r.returncode != 0 and marker.exists()
    m = json.loads(marker.read_text())
    assert m["component"] == "sqlite" and m["reason"] and m["timestamp"]


def test_failure_marker_not_created_on_success(tmp_path):
    marker = tmp_path / "failure.json"
    r, _ = _marker_run(tmp_path, {}, marker)
    assert r.returncode == 0 and not marker.exists()


def test_failure_marker_persists_after_later_success(tmp_path):
    marker = tmp_path / "failure.json"
    _marker_run(tmp_path, {"backup-sqlite.sh": 1}, marker)
    assert marker.exists()
    _marker_run(tmp_path, {}, marker)  # subsequent success must not clear it
    assert marker.exists()


def test_failure_marker_no_secrets(tmp_path):
    marker = tmp_path / "failure.json"
    _marker_run(tmp_path, {"backup-redis.sh": 1}, marker)
    text = marker.read_text().lower()
    for bad in ("password", "token", "secret", "oauth"):
        assert bad not in text