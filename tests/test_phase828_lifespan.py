"""Integration tests for the actual dashboard lifespan and follow-up scheduler."""

import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    main = root / "main" / f"{uuid4().hex}.db"
    ledger = root / "ledger" / f"{uuid4().hex}.db"
    monkeypatch.setenv("RFLOW_ENV", "test")
    monkeypatch.setenv("RFLOW_TEST_ROOT", str(root))
    monkeypatch.setenv("RFLOW_DB_PATH", str(main))
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(ledger))
    return main, ledger


def seed_due_followup(path):
    from rflow.outreach_ledger import OutreachLedger

    ledger = OutreachLedger(str(path))
    reservation = ledger.reserve_first_email("person@example.com", "Example Co")
    assert reservation.success
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_messages SET subject=?, body=? WHERE id=?",
            ("Original subject", "Original context", reservation.message_id),
        )
    assert ledger.mark_sent(reservation.message_id, sent_at=datetime(2020, 1, 6, tzinfo=timezone.utc))
    [due] = ledger.get_due_followups()
    return ledger, due


@pytest.mark.parametrize("decision,expected", [
    ("pass", "processed"), ("blocked", "rejected"), ("error", "rejected"),
])
def test_lifespan_followup_pipeline(isolated_db, monkeypatch, decision, expected):
    from rflow import dashboard, followup_scheduler
    from rflow.outreach_ledger import OutreachLedger
    from rflow.quality_gate import QGDecision

    main, ledger_path = isolated_db
    ledger, due = seed_due_followup(ledger_path)
    completed = threading.Event()
    claimed = []
    original_claim = OutreachLedger.claim_followup
    original_processed = OutreachLedger.mark_followup_processed
    original_rejected = OutreachLedger.mark_followup_rejected

    def claim(self, followup_id, *args, **kwargs):
        result = original_claim(self, followup_id, *args, **kwargs)
        claimed.append((followup_id, result))
        return result

    def processed(self, *args, **kwargs):
        result = original_processed(self, *args, **kwargs)
        completed.set()
        return result

    def rejected(self, *args, **kwargs):
        result = original_rejected(self, *args, **kwargs)
        completed.set()
        return result

    monkeypatch.setattr(OutreachLedger, "claim_followup", claim)
    monkeypatch.setattr(OutreachLedger, "mark_followup_processed", processed)
    monkeypatch.setattr(OutreachLedger, "mark_followup_rejected", rejected)

    brain = SimpleNamespace(think_json=AsyncMock(return_value={
        "subject": "Follow-up", "body": "A fictional follow-up.",
        "decision": "generate",
    }))
    review = AsyncMock()
    if decision == "error":
        review.side_effect = RuntimeError("Quality Gate unavailable")
    else:
        review.return_value = SimpleNamespace(decision=QGDecision(decision))
    monkeypatch.setattr("rflow.brain.Brain", lambda *args: brain)
    monkeypatch.setattr("rflow.quality_gate.EmailQualityGate",
                        lambda *args: SimpleNamespace(review_email=review))
    monkeypatch.setattr("rflow.config.load_config", lambda *args: SimpleNamespace(brain=None))
    monkeypatch.setattr("rflow.state._notify_operator", AsyncMock())
    smtp = Mock(side_effect=AssertionError("SMTP must not be used"))
    monkeypatch.setattr("smtplib.SMTP", smtp)
    monkeypatch.setattr("smtplib.SMTP_SSL", smtp)

    sync_paths = []

    class FakeSync:
        def __init__(self, **kwargs):
            sync_paths.append(kwargs["db_path"])

        async def start(self):
            pass

        async def stop(self):
            pass

    monkeypatch.setattr("rflow.sync_heartbeat.OutreachSyncHeartbeat", FakeSync)
    schedulers = []

    class ObservedScheduler(followup_scheduler.FollowupScheduler):
        async def start(self):
            schedulers.append(self)
            await super().start()
            self.started_task = self._task

    monkeypatch.setattr(followup_scheduler, "FollowupScheduler", ObservedScheduler)

    with TestClient(dashboard.app, base_url="http://127.0.0.1") as client:
        assert len(schedulers) == 1
        assert sync_paths == [str(ledger_path)]
        assert schedulers[0].db_path == str(main)
        assert schedulers[0].ledger_db_path == str(ledger_path)
        assert schedulers[0].get_status()["running"]
        assert completed.wait(15), "Scheduler did not finish its first cycle"
        assert claimed == [(due["id"], True)]
        brain.think_json.assert_awaited_once()
        prompt = brain.think_json.await_args.args[0]
        assert "Original subject" in prompt and "Original context" in prompt
        review.assert_awaited_once()
        with sqlite3.connect(ledger_path) as conn:
            row = conn.execute(
                "SELECT status, draft_id FROM outreach_followups WHERE id=?", (due["id"],)
            ).fetchone()
        assert row[0] == expected
        headers = {"Authorization": f"Bearer {dashboard.token_store.get()}"}
        response = client.get("/api/outreach/followups", headers=headers)
        deadline = time.monotonic() + 5
        while expected == "processed" and not response.json() and time.monotonic() < deadline:
            time.sleep(0.01)
            response = client.get("/api/outreach/followups", headers=headers)
        assert response.status_code == 200
        drafts = response.json()
        if expected == "processed":
            assert len(drafts) == 1
            assert drafts[0]["draft_id"] == row[1] and row[1]
            assert drafts[0]["status"] == "pending_review"
        else:
            assert not row[1] and drafts == []
        stats = client.portal.call(schedulers[0].process_due_followups)
        assert stats["processed"] == 0
        brain.think_json.assert_awaited_once()
        assert main.exists()
        smtp.assert_not_called()
    assert not schedulers[0].get_status()["running"]
    assert schedulers[0]._task is None
    assert schedulers[0].started_task.done()
    smtp.assert_not_called()


def test_followup_database_error_is_503(isolated_db, monkeypatch):
    from rflow import dashboard

    monkeypatch.setattr("rflow.sync_heartbeat.OutreachSyncHeartbeat.start", AsyncMock())
    monkeypatch.setattr("rflow.sync_heartbeat.OutreachSyncHeartbeat.stop", AsyncMock())
    monkeypatch.setattr("rflow.followup_scheduler.FollowupScheduler.start", AsyncMock())
    monkeypatch.setattr("rflow.followup_scheduler.FollowupScheduler.stop", AsyncMock())
    with TestClient(dashboard.app, base_url="http://127.0.0.1") as client:
        missing = isolated_db[0].parent / "missing.db"
        api = dashboard.app.state.outreach_api
        configured_path = api.db_path
        api.db_path = str(missing)
        response = client.get(
            "/api/outreach/followups",
            headers={"Authorization": f"Bearer {dashboard.token_store.get()}"},
        )
        assert response.status_code == 503
        assert not missing.exists()
        api.db_path = configured_path
        monkeypatch.setattr(
            api.ledger,
            "processed_followup_draft_ids",
            Mock(side_effect=sqlite3.OperationalError("simulated ledger outage")),
        )
        response = client.get(
            "/api/outreach/followups",
            headers={"Authorization": f"Bearer {dashboard.token_store.get()}"},
        )
        assert response.status_code == 503


def test_production_path_and_symlink_are_rejected(isolated_db, tmp_path, monkeypatch):
    from rflow.outreach_ledger import OutreachLedger
    from rflow.paths import PROJECT_ROOT
    from rflow.state import StateManager

    production = PROJECT_ROOT / "data" / "rflow.db"
    alias = tmp_path / "alias.db"
    alias.symlink_to(production)
    for path in (production, alias):
        monkeypatch.setenv("RFLOW_DB_PATH", str(path))
        with pytest.raises(ValueError):
            StateManager()
        with pytest.raises(ValueError):
            OutreachLedger(str(path))
    monkeypatch.setenv("RFLOW_DB_PATH", "relative.db")
    with pytest.raises(ValueError):
        StateManager()


def test_invalid_ledger_configuration_aborts_startup(isolated_db, monkeypatch, tmp_path):
    from rflow import dashboard

    outside = tmp_path.parent / f"{uuid4().hex}.db"
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(outside))
    with pytest.raises(ValueError):
        with TestClient(dashboard.app, base_url="http://127.0.0.1"):
            pass
    assert not outside.exists()


def test_test_mode_requires_a_permitted_root(isolated_db, monkeypatch):
    from rflow.state import StateManager

    monkeypatch.delenv("RFLOW_TEST_ROOT")
    with pytest.raises(ValueError):
        StateManager()


def test_import_does_not_open_or_create_any_database(isolated_db):
    main, ledger = isolated_db
    result = subprocess.run(
        [sys.executable, "-c", "import rflow.dashboard"],
        env=os.environ.copy(), capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert not main.exists() and not ledger.exists()
    assert not main.parent.exists() and not ledger.parent.exists()


def test_ledger_defaults_and_legacy_override(isolated_db, monkeypatch, tmp_path):
    from rflow.database_config import ledger_path

    main, _ = isolated_db
    monkeypatch.delenv("RFLOW_LEDGER_DB_PATH")
    assert ledger_path(str(main)) == str(main)
    legacy = tmp_path / "legacy.db"
    monkeypatch.setenv("RFLOW_DB", str(legacy))
    assert ledger_path(str(main)) == str(legacy)


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
def test_postgres_ledger_locator_bypasses_sqlite_path_handling(
    tmp_path, monkeypatch, scheme,
):
    from rflow import database_config, outreach_ledger, storage
    from rflow.outreach_ledger import OutreachLedger

    root = tmp_path.resolve()
    monkeypatch.chdir(root)
    monkeypatch.setenv("RFLOW_ENV", "test")
    monkeypatch.setenv("RFLOW_TEST_ROOT", str(root))
    monkeypatch.setenv(
        "RFLOW_DATABASE_URL",
        f"{scheme}://user:password@db.example.test:5432/outreach",
    )
    locator = storage.database_locator(root / "main.db")
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", locator)

    reject_sqlite_path = Mock(side_effect=AssertionError("SQLite validation was called"))
    monkeypatch.setattr(database_config, "validate_sqlite_path", reject_sqlite_path)
    monkeypatch.setattr(outreach_ledger, "validate_sqlite_path", reject_sqlite_path)

    connection = Mock()
    backend = SimpleNamespace(connect_sync=Mock(return_value=connection))
    monkeypatch.setattr(
        "rflow.postgres_backend.PostgresBackend",
        lambda: backend,
    )

    assert database_config.ledger_path(str(root / "main.db")) == locator
    ledger = OutreachLedger(locator)

    assert ledger.db_path == locator
    backend.connect_sync.assert_not_called()
    assert ledger._connect() is connection
    backend.connect_sync.assert_called_once_with(
        locator.removeprefix("pg:"), timeout=30.0,
    )
    assert not Path(locator).parent.exists()
    reject_sqlite_path.assert_not_called()


def test_postgres_main_requires_explicit_ledger_without_sqlite_fallback(monkeypatch, tmp_path):
    from rflow.database_config import ledger_path

    monkeypatch.delenv("RFLOW_LEDGER_DB_PATH", raising=False)
    monkeypatch.delenv("RFLOW_DB", raising=False)
    locator = "pg:postgresql://localhost/example"
    with pytest.raises(ValueError, match="reconciling existing ledger history"):
        ledger_path(locator)
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", locator)
    assert ledger_path(locator) == locator

    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(tmp_path / "ledger.db"))
    with pytest.raises(ValueError, match="cannot use a SQLite outreach ledger"):
        ledger_path(locator)
    assert not (tmp_path / "ledger.db").exists()


def test_sqlite_ledger_locator_still_uses_path_validation(tmp_path, monkeypatch):
    from rflow import database_config, outreach_ledger
    from rflow.outreach_ledger import OutreachLedger

    root = tmp_path.resolve()
    monkeypatch.setenv("RFLOW_ENV", "test")
    monkeypatch.setenv("RFLOW_TEST_ROOT", str(root))
    path = root / "nested" / "ledger.db"

    config_validator = Mock(wraps=database_config.validate_sqlite_path)
    monkeypatch.setattr(database_config, "validate_sqlite_path", config_validator)
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(path))
    assert database_config.ledger_path(str(root / "main.db")) == str(path)
    config_validator.assert_called_once_with(str(path))

    ledger_validator = Mock(wraps=outreach_ledger.validate_sqlite_path)
    monkeypatch.setattr(outreach_ledger, "validate_sqlite_path", ledger_validator)
    ledger = OutreachLedger(str(path))
    assert ledger.db_path == str(path)
    ledger_validator.assert_called_once_with(str(path))
    assert path.parent.is_dir()


def test_invalid_sqlite_ledger_paths_remain_rejected(tmp_path, monkeypatch):
    from rflow import database_config
    from rflow.outreach_ledger import OutreachLedger

    root = tmp_path.resolve()
    monkeypatch.setenv("RFLOW_ENV", "test")
    monkeypatch.setenv("RFLOW_TEST_ROOT", str(root))
    invalid_path = root.parent / f"{root.name}-outside" / "ledger.db"

    with pytest.raises(ValueError, match="inside RFLOW_TEST_ROOT"):
        OutreachLedger(str(invalid_path))

    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(invalid_path))
    with pytest.raises(ValueError, match="inside RFLOW_TEST_ROOT"):
        database_config.ledger_path(str(root / "main.db"))


def test_unusable_main_path_fails_without_fallback(isolated_db, monkeypatch, tmp_path):
    from rflow import dashboard

    parent = tmp_path / "not-a-directory"
    parent.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("RFLOW_DB_PATH", str(parent / "main.db"))
    with pytest.raises(OSError):
        with TestClient(dashboard.app, base_url="http://127.0.0.1"):
            pass
    assert not isolated_db[0].exists()


def test_followup_route_without_lifespan_does_not_create_database(isolated_db):
    from rflow import dashboard

    client = TestClient(dashboard.app, base_url="http://127.0.0.1")
    response = client.get(
        "/api/outreach/followups",
        headers={"Authorization": f"Bearer {dashboard.token_store.get()}"},
    )
    assert response.status_code == 503
    assert not isolated_db[0].exists()
    with sqlite3.connect(isolated_db[1]) as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='outreach_followups'"
        ).fetchone()


def test_followup_api_uses_configured_storage_backend():
    from rflow import storage
    from rflow.outreach_dashboard_api import OutreachDashboardAPI

    class Backend:
        closed = False

        async def connect(self, name, *, timeout):
            raise AssertionError("Synchronous connector expected")

        async def check_schema(self, name):
            pass

        def exists(self, name):
            return True

        def connect_sync(self, name, *, timeout):
            assert name == "workspace"
            return self

        def execute(self, sql):
            return self

        def fetchall(self):
            return [{"id": "draft", "prospect_id": "prospect", "subject": "Subject",
                     "body": "Body", "status": "pending_review", "created_at": "2020-01-01"}]

        def close(self):
            self.closed = True

    backend = Backend()
    storage.register_backend("phase830", backend)
    try:
        drafts = OutreachDashboardAPI(db_path="phase830:workspace").followups()
        assert drafts[0]["draft_id"] == "draft"
        assert drafts[0]["status"] == "pending_review"
        assert backend.closed
    finally:
        storage.unregister_backend("phase830")


def test_atomic_claim_and_lease_expiry(isolated_db):
    _, path = isolated_db
    ledger, due = seed_due_followup(path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda worker: ledger.claim_followup(due["id"], worker),
                                ("worker-a", "worker-b")))
    assert sorted(results) == [False, True]
    with ledger._connect() as conn:
        owner = conn.execute(
            "SELECT claimed_by FROM outreach_followups WHERE id=?", (due["id"],)
        ).fetchone()[0]
    assert owner in ("worker-a", "worker-b")
    assert not ledger.reclaim_expired_claim(due["id"], "worker-c")
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_followups SET claim_expires_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", due["id"]),
        )
    assert ledger.reclaim_expired_claim(due["id"], "worker-c")
    assert not ledger.reclaim_expired_claim(due["id"], "worker-d")
    with ledger._connect() as conn:
        assert conn.execute(
            "SELECT claimed_by FROM outreach_followups WHERE id=?", (due["id"],)
        ).fetchone()[0] == "worker-c"
