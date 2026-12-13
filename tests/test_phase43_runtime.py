"""
Phase 4.3 — Runtime & Homeostasis: Core Runtime Lifecycle Tests

Tests for RuntimeLifecycleState transitions, startup/shutdown, and persistence.
"""

import asyncio
import pytest
import pytest_asyncio
import tempfile
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from rflow.autonomous_runtime import (
    AutonomousRuntime,
    RuntimeLifecycleState,
    VALID_LIFECYCLE_TRANSITIONS,
    Job,
    JobStatus,
    JobPriority,
    WorkerStatus,
    create_default_runtime,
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
    yield rt
    if rt._running:
        await rt.stop()


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimeLifecycleState:
    """Test RuntimeLifecycleState enum and valid transitions."""

    def test_lifecycle_states_exist(self):
        """All expected lifecycle states are defined."""
        expected = {
            "STOPPED", "STARTING", "RUNNING", "DEGRADED",
            "PAUSING", "PAUSED", "STOPPING", "FAILED"
        }
        actual = {s.name for s in RuntimeLifecycleState}
        assert actual == expected

    def test_valid_transitions_from_stopped(self):
        """STOPPED can only transition to STARTING."""
        assert VALID_LIFECYCLE_TRANSITIONS[RuntimeLifecycleState.STOPPED] == {
            RuntimeLifecycleState.STARTING
        }

    def test_valid_transitions_from_starting(self):
        """STARTING can transition to RUNNING or FAILED."""
        assert VALID_LIFECYCLE_TRANSITIONS[RuntimeLifecycleState.STARTING] == {
            RuntimeLifecycleState.RUNNING, RuntimeLifecycleState.FAILED
        }

    def test_valid_transitions_from_running(self):
        """RUNNING can transition to PAUSING, STOPPING, or DEGRADED."""
        assert VALID_LIFECYCLE_TRANSITIONS[RuntimeLifecycleState.RUNNING] == {
            RuntimeLifecycleState.PAUSING,
            RuntimeLifecycleState.STOPPING,
            RuntimeLifecycleState.DEGRADED,
        }

    def test_valid_transitions_from_degraded(self):
        """DEGRADED can transition to RUNNING, PAUSING, STOPPING, or FAILED."""
        assert VALID_LIFECYCLE_TRANSITIONS[RuntimeLifecycleState.DEGRADED] == {
            RuntimeLifecycleState.RUNNING,
            RuntimeLifecycleState.PAUSING,
            RuntimeLifecycleState.STOPPING,
            RuntimeLifecycleState.FAILED,
        }

    def test_valid_transitions_from_pausing(self):
        """PAUSING can transition to PAUSED or FAILED."""
        assert VALID_LIFECYCLE_TRANSITIONS[RuntimeLifecycleState.PAUSING] == {
            RuntimeLifecycleState.PAUSED, RuntimeLifecycleState.FAILED
        }

    def test_valid_transitions_from_paused(self):
        """PAUSED can transition to STARTING or STOPPING."""
        assert VALID_LIFECYCLE_TRANSITIONS[RuntimeLifecycleState.PAUSED] == {
            RuntimeLifecycleState.STARTING, RuntimeLifecycleState.STOPPING
        }

    def test_valid_transitions_from_stopping(self):
        """STOPPING can transition to STOPPED or FAILED."""
        assert VALID_LIFECYCLE_TRANSITIONS[RuntimeLifecycleState.STOPPING] == {
            RuntimeLifecycleState.STOPPED, RuntimeLifecycleState.FAILED
        }

    def test_valid_transitions_from_failed(self):
        """FAILED can only transition to STOPPED."""
        assert VALID_LIFECYCLE_TRANSITIONS[RuntimeLifecycleState.FAILED] == {
            RuntimeLifecycleState.STOPPED
        }


@pytest.mark.asyncio
@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimeLifecycleTransitions:
    """Test runtime lifecycle state transitions."""

    @pytest.mark.asyncio
    async def test_initial_state_stopped(self, runtime):
        """Runtime starts in STOPPED state."""
        assert runtime._lifecycle_state == RuntimeLifecycleState.STOPPED

    @pytest.mark.asyncio
    async def test_start_transitions_to_starting_then_running(self, runtime):
        """start() transitions STOPPED -> STARTING -> RUNNING."""
        await runtime.start(start_worker=False)
        
        assert runtime._lifecycle_state == RuntimeLifecycleState.RUNNING
        assert runtime._running is True

    @pytest.mark.asyncio
    async def test_start_idempotent(self, runtime):
        """Multiple start() calls don't error."""
        await runtime.start(start_worker=False)
        await runtime.start(start_worker=False)
        
        assert runtime._lifecycle_state == RuntimeLifecycleState.RUNNING

    @pytest.mark.asyncio
    async def test_stop_transitions_to_stopping_then_stopped(self, runtime):
        """stop() transitions RUNNING -> STOPPING -> STOPPED."""
        await runtime.start(start_worker=False)
        await runtime.stop()
        
        assert runtime._lifecycle_state == RuntimeLifecycleState.STOPPED
        assert runtime._running is False

    @pytest.mark.asyncio
    async def test_stop_idempotent(self, runtime):
        """Multiple stop() calls don't error."""
        await runtime.start(start_worker=False)
        await runtime.stop()
        await runtime.stop()
        
        assert runtime._lifecycle_state == RuntimeLifecycleState.STOPPED

    @pytest.mark.asyncio
    async def test_pause_transitions_running_to_paused(self, runtime):
        """pause() transitions RUNNING -> PAUSING -> PAUSED."""
        await runtime.start(start_worker=False)
        await runtime.pause()
        
        assert runtime._lifecycle_state == RuntimeLifecycleState.PAUSED
        assert runtime._pause_all is True

    @pytest.mark.asyncio
    async def test_resume_transitions_paused_to_running(self, runtime):
        """resume() transitions PAUSED -> STARTING -> RUNNING."""
        await runtime.start(start_worker=False)
        await runtime.pause()
        await runtime.resume()
        
        assert runtime._lifecycle_state == RuntimeLifecycleState.RUNNING
        assert runtime._pause_all is False

    @pytest.mark.asyncio
    async def test_resume_blocked_by_emergency_stop(self, runtime):
        """resume() fails when emergency stop is active."""
        await runtime.start(start_worker=False)
        await runtime.set_emergency_stop(True, "test")
        
        with pytest.raises(RuntimeError, match="emergency stop is active"):
            await runtime.resume()

    @pytest.mark.asyncio
    async def test_invalid_transition_rejected(self, runtime):
        """Invalid state transitions are rejected."""
        # Can't go from STOPPED to RUNNING directly
        result = await runtime._set_lifecycle_state(RuntimeLifecycleState.RUNNING)
        assert result is False
        assert runtime._lifecycle_state == RuntimeLifecycleState.STOPPED


@pytest.mark.asyncio
@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimePersistence:
    """Test runtime state persistence to database."""

    @pytest.mark.asyncio
    async def test_lifecycle_state_persisted(self, runtime, state):
        """Lifecycle state changes are persisted to runtime_state table."""
        await runtime.start(start_worker=False)
        
        # Query database directly
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT lifecycle_state FROM runtime_state WHERE environment = ?",
                (runtime.worker_environment,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["lifecycle_state"] == RuntimeLifecycleState.RUNNING.value

    @pytest.mark.asyncio
    async def test_emergency_stop_persisted(self, runtime, state):
        """Emergency stop state is persisted and survives restart."""
        await runtime.start(start_worker=False)
        await runtime.set_emergency_stop(True, "test reason", "test_actor")
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT emergency_stop, emergency_stop_reason FROM runtime_state WHERE environment = ?",
                (runtime.worker_environment,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["emergency_stop"] == 1
                assert row["emergency_stop_reason"] == "test reason"

    @pytest.mark.asyncio
    async def test_emergency_stop_loaded_on_startup(self, state, config):
        """Emergency stop state is loaded from database on startup."""
        await state.init_db()
        # First runtime sets emergency stop
        rt1 = create_default_runtime(state, config)
        rt1._init_db()
        await rt1.start(start_worker=False)
        await rt1.set_emergency_stop(True, "persisted reason", "actor1")
        await rt1.stop()
        
        # New runtime should load emergency stop
        rt2 = create_default_runtime(state, config)
        rt2._init_db()
        
        # Emergency stop should be loaded during _load_emergency_stop
        await rt2._load_emergency_stop()
        
        assert rt2._emergency_stop is True
        assert rt2._lifecycle_state == RuntimeLifecycleState.FAILED


@pytest.mark.asyncio
@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimeStats:
    """Test runtime statistics collection."""

    @pytest.mark.asyncio
    async def test_get_stats_includes_environment_breakdown(self, runtime):
        """get_stats() returns stats with environment breakdown."""
        # Enqueue jobs in different environments
        await runtime.enqueue_job("discovery", {"limit": 5}, environment="production")
        await runtime.enqueue_job("discovery", {"limit": 3}, environment="demo")
        await runtime.enqueue_job("discovery", {"limit": 2}, environment="test")
        
        stats = runtime.get_stats()
        
        assert "by_environment" in stats
        assert stats["by_environment"]["production"] == 1
        assert stats["by_environment"]["demo"] == 1
        assert stats["by_environment"]["test"] == 1
        assert stats["worker_id"] == runtime.worker_id
        assert stats["worker_environment"] == runtime.worker_environment


@pytest.mark.asyncio
@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimeEnvironmentValidation:
    """Test environment validation."""

    @pytest.mark.asyncio
    async def test_valid_environments_accepted(self, runtime):
        """Valid environments are accepted."""
        for env in ("production", "demo", "test"):
            job_id = await runtime.enqueue_job("discovery", {}, environment=env)
            assert job_id is not None

    @pytest.mark.asyncio
    async def test_invalid_environment_rejected(self, runtime):
        """Invalid environments are rejected."""
        with pytest.raises(ValueError, match="Invalid environment"):
            await runtime.enqueue_job("discovery", {}, environment="invalid")


@pytest.mark.asyncio
@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimeMockMode:
    """Test mock mode behavior."""

    @pytest.mark.asyncio
    async def test_mock_mode_default_true(self, runtime):
        """Mock mode defaults to True for safety."""
        assert runtime.mock_mode is True

    @pytest.mark.asyncio
    async def test_mock_mode_can_be_disabled(self, config):
        """Mock mode can be explicitly disabled."""
        from rflow.autonomous_runtime import AutonomousRuntime
        from rflow.state import StateManager
        import tempfile
        
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            db_path = f.name
        try:
            state = StateManager(db_path=db_path)
            await state.init_db()
            runtime = AutonomousRuntime(state, config, mock_mode=False)
            assert runtime.mock_mode is False
        finally:
            import os
            os.unlink(db_path)


@pytest.mark.asyncio
@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimeWorkerRegistration:
    """Test worker registration and deregistration."""

    @pytest.mark.asyncio
    async def test_worker_registered_with_correct_fields(self, runtime, state):
        """Worker registration includes all required fields."""
        await runtime.start(start_worker=False)
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                assert row["id"] == runtime.worker_id
                assert row["environment"] == runtime.worker_environment
                assert row["process_id"] == os.getpid()
                assert row["status"] == WorkerStatus.STARTING.value
                assert row["current_job_id"] == ""
                assert row["last_heartbeat"] is not None
                assert row["started_at"] is not None
                assert row["last_success_at"] is None
                assert row["last_error_at"] is None
                assert row["last_error"] is None
                assert "runtime_version" in row["metadata_json"]

    @pytest.mark.asyncio
    async def test_worker_id_is_unique(self, state, config):
        """Each runtime instance gets a unique worker ID."""
        rt1 = create_default_runtime(state, config)
        rt2 = create_default_runtime(state, config)
        
        assert rt1.worker_id != rt2.worker_id
        assert rt1.worker_id.startswith("worker-")
        assert rt2.worker_id.startswith("worker-")

    @pytest.mark.asyncio
    async def test_worker_re_registration_updates_existing(self, runtime, state):
        """Re-registering same worker ID updates the record (status, heartbeat, not started_at)."""
        await runtime.start(start_worker=False)
        original_started = None
        original_heartbeat = None
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT started_at, last_heartbeat FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                original_started = row["started_at"]
                original_heartbeat = row["last_heartbeat"]
        
        # Small delay to ensure different timestamp
        import asyncio
        await asyncio.sleep(0.01)
        
        # Re-register (simulate restart)
        await runtime._register_worker()
        
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT started_at, last_heartbeat, status FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                # started_at should NOT be updated (preserves original worker start time)
                assert row["started_at"] == original_started
                # last_heartbeat should be updated
                assert row["last_heartbeat"] != original_heartbeat
                # status should be STARTING (since we're not running heartbeat loop)
                assert row["status"] == WorkerStatus.STARTING.value


if __name__ == "__main__":
    pytest.main([__file__, "-v"])