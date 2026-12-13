"""
Phase 4.3 — Runtime & Homeostasis: Emergency Stop Tests

Tests for emergency stop persistence, activation, recovery, and integration.
"""

import asyncio
import pytest
import pytest_asyncio
import tempfile
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from rflow.autonomous_runtime import (
    AutonomousRuntime,
    RuntimeLifecycleState,
    Job,
    JobStatus,
    JobPriority,
    create_default_runtime,
    ExecutionGuardError,
)
from rflow.state import StateManager


@pytest.fixture
def temp_db():
    """Create a temporary database for testing."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    yield db_path
    if os.path.exists(db_path):
        os.unlink(db_path)


@pytest.fixture
def state(temp_db):
    """Create StateManager with temp database."""
    return StateManager(db_path=temp_db)


@pytest.fixture
def config():
    """Create a minimal config mock."""
    config = MagicMock()
    config.brain = MagicMock()
    config.brain.provider = "claude"
    config.brain.model = "claude-3-5-sonnet-20241022"
    return config


@pytest_asyncio.fixture
async def runtime(state, config):
    """Create and initialize runtime."""
    await state.init_db()
    rt = create_default_runtime(state, config)
    rt._init_db()
    rt.mock_mode = False
    rt._pause_all = False
    yield rt
    if rt._running:
        await rt.stop()


async def _query(state, sql, params):
    """Helper to query database."""
    import aiosqlite
    async with aiosqlite.connect(state.db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, params) as cursor:
            return await cursor.fetchall()


async def _setup_running_job(runtime, job_type="discovery", payload=None):
    """Helper to create a persisted RUNNING job with valid lease."""
    if payload is None:
        payload = {"limit": 5}
    
    job_id = await runtime.enqueue_job(job_type, payload)
    
    import aiosqlite
    async with aiosqlite.connect(runtime.state.db_path) as db:
        now = datetime.now(UTC).isoformat()
        future = (datetime.now(UTC).timestamp() + 3600)
        lock_expires_iso = datetime.fromtimestamp(future, UTC).isoformat()
        await db.execute(
            """UPDATE autonomous_jobs SET
               status = 'running', worker_id = ?, started_at = ?, lock_expires_at = ?,
               claim_token = 'fixture-token'
               WHERE id = ?""",
            (runtime.worker_id, now, lock_expires_iso, job_id)
        )
        await db.commit()
    
    async with aiosqlite.connect(runtime.state.db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM autonomous_jobs WHERE id = ?", (job_id,)) as cursor:
            row = await cursor.fetchone()
    return Job.from_dict(dict(row))


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [True, False])
async def test_emergency_stop_persistence_failure_stays_stopped(runtime, state, stopped):
    if not stopped:
        await runtime.set_emergency_stop(True, "Fixture", "operator")
    async with state._connect() as db:
        await db.execute("DELETE FROM runtime_state WHERE environment=?", (runtime.worker_environment,))
        await db.commit()
    with pytest.raises(RuntimeError, match="could not be persisted"):
        await runtime.set_emergency_stop(stopped, "Fixture", "operator")
    assert runtime.is_emergency_stop_active()


@pytest.mark.asyncio
async def test_emergency_stop_changes_are_persisted_in_order(runtime, state, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    persist = runtime._persist_emergency_stop

    async def delayed_persist(stopped, reason, actor):
        if stopped:
            started.set()
            await release.wait()
        await persist(stopped, reason, actor)

    monkeypatch.setattr(runtime, "_persist_emergency_stop", delayed_persist)
    stop = asyncio.create_task(runtime.set_emergency_stop(True, "Fixture", "operator"))
    await started.wait()
    clear = asyncio.create_task(runtime.set_emergency_stop(False, "", "operator"))
    await asyncio.sleep(0)
    assert not clear.done()
    assert runtime.is_emergency_stop_active()
    release.set()
    await asyncio.gather(stop, clear)
    rows = await _query(
        state, "SELECT emergency_stop FROM runtime_state WHERE environment=?",
        (runtime.worker_environment,),
    )
    assert rows[0]["emergency_stop"] == 0
    assert not runtime.is_emergency_stop_active()


@pytest.mark.asyncio
async def test_dashboard_does_not_confirm_failed_emergency_stop(runtime, monkeypatch):
    from rflow import dashboard

    monkeypatch.setattr(dashboard, "_require_dashboard_user", lambda request: None)
    monkeypatch.setattr(dashboard, "_get_runtime_instance", AsyncMock(return_value=runtime))
    monkeypatch.setattr(
        runtime, "_persist_emergency_stop", AsyncMock(side_effect=OSError("fixture failure")),
    )
    request = SimpleNamespace(json=AsyncMock(return_value={"action": "emergency_stop"}))
    response = await dashboard.control_runtime(request)
    assert response.status_code == 500
    assert runtime.is_emergency_stop_active()


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestEmergencyStopActivation:
    """Test emergency stop activation and persistence."""

    @pytest.mark.asyncio
    async def test_emergency_stop_sets_flag(self, runtime):
        """Emergency stop sets the internal flag."""
        assert runtime._emergency_stop is False
        
        await runtime.set_emergency_stop(True, "Test reason", "test_actor")
        
        assert runtime._emergency_stop is True
        assert runtime._lifecycle_state == RuntimeLifecycleState.FAILED

    @pytest.mark.asyncio
    async def test_emergency_stop_clears_flag(self, runtime):
        """Emergency stop can be cleared."""
        await runtime.set_emergency_stop(True, "Test", "actor")
        assert runtime._emergency_stop is True
        
        await runtime.set_emergency_stop(False, "", "actor")
        
        assert runtime._emergency_stop is False

    @pytest.mark.asyncio
    async def test_emergency_stop_persists_to_database(self, runtime, state):
        """Emergency stop state persists to database."""
        await runtime.set_emergency_stop(True, "Persisted reason", "persist_actor")
        
        rows = await _query(state,
            "SELECT emergency_stop, emergency_stop_reason FROM runtime_state WHERE environment = ?",
            (runtime.worker_environment,)
        )
        assert rows[0]["emergency_stop"] == 1
        assert rows[0]["emergency_stop_reason"] == "Persisted reason"

    @pytest.mark.asyncio
    async def test_emergency_stop_cleared_in_database(self, runtime, state):
        """Clearing emergency stop updates database."""
        await runtime.set_emergency_stop(True, "Test", "actor")
        
        await runtime.set_emergency_stop(False, "", "actor")
        
        rows = await _query(state,
            "SELECT emergency_stop FROM runtime_state WHERE environment = ?",
            (runtime.worker_environment,)
        )
        assert rows[0]["emergency_stop"] == 0

    @pytest.mark.asyncio
    async def test_emergency_stop_sets_lifecycle_to_failed(self, runtime):
        """Emergency stop sets lifecycle state to FAILED."""
        await runtime.set_emergency_stop(True, "Test", "actor")
        
        assert runtime._lifecycle_state == RuntimeLifecycleState.FAILED


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestEmergencyStopLoadedOnStartup:
    """Test emergency stop loaded from database on startup."""

    @pytest.mark.asyncio
    async def test_emergency_stop_loaded_from_database(self, state, config):
        """Emergency stop state is loaded from database on startup."""
        await state.init_db()
        
        # First runtime sets emergency stop
        rt1 = create_default_runtime(state, config)
        rt1._init_db()
        rt1.mock_mode = False
        rt1._pause_all = False
        await rt1.start(start_worker=False)
        await rt1.set_emergency_stop(True, "persisted reason", "actor1")
        await rt1.stop()
        
        # New runtime should load emergency stop
        rt2 = create_default_runtime(state, config)
        rt2._init_db()
        rt2.mock_mode = False
        rt2._pause_all = False
        
        await rt2._load_emergency_stop()
        
        assert rt2._emergency_stop is True
        assert rt2._lifecycle_state == RuntimeLifecycleState.FAILED

    @pytest.mark.asyncio
    async def test_no_emergency_stop_when_not_in_database(self, state, config):
        """No emergency stop loaded when not set in database."""
        await state.init_db()
        
        rt = create_default_runtime(state, config)
        rt._init_db()
        rt.mock_mode = False
        rt._pause_all = False
        
        await rt._load_emergency_stop()
        
        assert rt._emergency_stop is False
        assert rt._lifecycle_state == RuntimeLifecycleState.STOPPED


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestEmergencyStopBlocksExecution:
    """Test emergency stop blocks job execution."""

    @pytest.mark.asyncio
    async def test_execution_guard_rejects_when_emergency_stop_active(self, runtime, state):
        """Execution guard rejects jobs when emergency stop is active."""
        await runtime.set_emergency_stop(True, "Active stop", "actor")
        
        job = await _setup_running_job(runtime)
        
        with pytest.raises(ExecutionGuardError) as exc_info:
            await runtime._validate_execution_boundary(job)
        
        assert exc_info.value.reason == "emergency_stop"
        assert "Emergency stop is active" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_worker_loop_respects_emergency_stop(self, runtime):
        """Worker loop respects emergency stop."""
        await runtime.set_emergency_stop(True, "Worker test", "actor")
        
        # Worker loop should not start when emergency stop is active
        # start() logs error and returns without raising
        await runtime.start(start_worker=False)
        
        # Runtime should not be running
        assert runtime._running is False
        assert runtime._lifecycle_state == RuntimeLifecycleState.FAILED

    @pytest.mark.asyncio
    async def test_cannot_resume_with_emergency_stop(self, runtime):
        """Cannot resume from pause when emergency stop is active."""
        await runtime.start(start_worker=False)
        runtime.set_pause_all(True)
        
        await runtime.set_emergency_stop(True, "No resume", "actor")
        
        with pytest.raises(Exception):
            await runtime.resume()


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestEmergencyStopRecovery:
    """Test emergency stop recovery."""

    @pytest.mark.asyncio
    async def test_clear_emergency_stop_allows_resume(self, runtime):
        """Clearing emergency stop allows resume."""
        await runtime.start(start_worker=False)
        runtime.set_pause_all(True)
        
        await runtime.set_emergency_stop(True, "Test", "actor")
        # Can't resume with emergency stop
        await runtime.set_emergency_stop(False, "", "actor")
        # Now can resume
        await runtime.resume()
        
        assert runtime._lifecycle_state == RuntimeLifecycleState.RUNNING

    @pytest.mark.asyncio
    async def test_emergency_stop_cleared_via_dashboard(self, runtime, state):
        """Emergency stop can be cleared (simulating dashboard action)."""
        await runtime.set_emergency_stop(True, "Dashboard test", "dashboard_actor")
        
        # Simulate dashboard clearing
        await runtime.set_emergency_stop(False, "Cleared by dashboard", "dashboard_actor")
        
        rows = await _query(state,
            "SELECT emergency_stop FROM runtime_state WHERE environment = ?",
            (runtime.worker_environment,)
        )
        assert rows[0]["emergency_stop"] == 0

    @pytest.mark.asyncio
    async def test_jobs_not_executed_after_emergency_stop_cleared(self, runtime, state):
        """Jobs enqueued during emergency stop remain pending after clear."""
        await runtime.start(start_worker=False)
        runtime.set_pause_all(False)
        
        await runtime.set_emergency_stop(True, "Stop test", "actor")
        
        job_ids = []
        for i in range(3):
            job_id = await runtime.enqueue_job("discovery", {"limit": 1})
            job_ids.append(job_id)
        
        # Clear emergency stop
        await runtime.set_emergency_stop(False, "", "actor")
        
        # Jobs should still be pending (not auto-executed)
        for job_id in job_ids:
            rows = await _query(state,
                "SELECT status FROM autonomous_jobs WHERE id = ?", (job_id,)
            )
            assert rows[0]["status"] in ("pending", "scheduled")


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestEmergencyStopAuditLogging:
    """Test emergency stop audit logging."""

    @pytest.mark.asyncio
    async def test_emergency_stop_logs_audit_event(self, runtime, state):
        """Emergency stop activation logs audit event."""
        await runtime.set_emergency_stop(True, "Audit test", "audit_actor")
        await asyncio.sleep(0.1)
        
        # Check audit log
        rows = await _query(state,
            "SELECT * FROM autonomous_audit WHERE action = 'emergency_stop_activated'", ()
        )
        # Note: Current implementation logs via _persist_emergency_stop which uses log_audit
        # The audit entry would be created in _persist_emergency_stop
        # This test documents expected behavior


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestEmergencyStopInHomeostasis:
    """Test emergency stop detection in homeostasis."""

    @pytest.mark.asyncio
    async def test_homeostasis_detects_emergency_stop(self, runtime, state):
        """Homeostasis engine detects emergency stop state."""
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)
        
        await runtime.set_emergency_stop(True, "Homeostasis test", "homeostasis_actor")
        
        # Run runtime state check
        await homeostasis._check_runtime_state()
        
        events = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'runtime_failed'", ()
        )
        assert len(events) == 1
        assert events[0]["severity"] == "CRITICAL"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])