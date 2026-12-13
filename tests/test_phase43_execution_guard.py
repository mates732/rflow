"""
Phase 4.3 — Runtime & Homeostasis: Execution Guard Tests

Tests for centralized execution boundary validation.
"""

import asyncio
import pytest
import pytest_asyncio
import tempfile
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from rflow.autonomous_runtime import (
    AutonomousRuntime,
    Job,
    JobHandler,
    JobStatus,
    JobPriority,
    WorkerStatus,
    RuntimeLifecycleState,
    create_default_runtime,
    ExecutionGuardError,
    CircuitBreakerState,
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
    class GuardOnlyHandler(JobHandler):
        @property
        def job_type(self):
            return "discovery"

        async def execute(self, job, context):
            raise AssertionError("Execution guard tests must not run a handler")

    await state.init_db()
    rt = create_default_runtime(state, config)
    rt.register_handler(GuardOnlyHandler())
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
@pytest.mark.asyncio
class TestExecutionGuardJobValidation:
    """Test job validation in execution guard."""

    @pytest.mark.asyncio
    async def test_job_not_found_raises_error(self, runtime):
        """Job not found in database raises error."""
        job = Job(
            id="nonexistent_job",
            type="discovery",
            payload={},
            status=JobStatus.RUNNING,
            worker_id=runtime.worker_id,
            environment="production",
        )
        
        with pytest.raises(ExecutionGuardError) as exc_info:
            await runtime._validate_execution_boundary(job)
        
        assert exc_info.value.reason == "job_not_found"

    @pytest.mark.asyncio
    async def test_terminal_state_job_rejected(self, runtime, state):
        """Job in terminal state (completed/failed) is rejected."""
        job_id = await runtime.enqueue_job("discovery", {"limit": 1})
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET status = 'completed' WHERE id = ?",
                (job_id,)
            )
            await db.commit()
        
        job = await _setup_running_job(runtime)
        job.id = job_id
        # Update job status in memory to match
        job.status = JobStatus.COMPLETED
        
        with pytest.raises(ExecutionGuardError) as exc_info:
            await runtime._validate_execution_boundary(job)
        
        assert exc_info.value.reason == "terminal_state"

    @pytest.mark.asyncio
    async def test_running_job_accepted(self, runtime):
        """Job in RUNNING state with valid lease is accepted."""
        job = await _setup_running_job(runtime)
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "active"
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            # Should not raise
            await runtime._validate_execution_boundary(job)


@pytest.mark.asyncio
async def test_budget_guard_holds_when_control_is_unavailable(runtime):
    job = await _setup_running_job(runtime)
    with patch("rflow.ai_cost_control.CostControlManager") as manager:
        manager.return_value.get_activation_state = AsyncMock(
            side_effect=RuntimeError("fixture unavailable")
        )
        with pytest.raises(ExecutionGuardError) as error:
            await runtime._check_budget_guard(job)
    assert error.value.reason == "budget_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expiry", "reason"),
    [
        ("pending", "", "unclaimed_job"),
        ("scheduled", "", "unclaimed_job"),
        ("running", "", "lease_expired"),
        ("running", "not-a-date", "lease_expired"),
        ("running", "2030-01-01T00:00:00", "lease_expired"),
    ],
)
async def test_unclaimed_or_invalid_lease_never_executes(runtime, status, expiry, reason):
    job = await _setup_running_job(runtime)
    async with runtime.state._connect() as db:
        await db.execute(
            "UPDATE autonomous_jobs SET status=?, lock_expires_at=? WHERE id=?",
            (status, expiry, job.id),
        )
        await db.commit()
    with pytest.raises(ExecutionGuardError) as error:
        await runtime._validate_execution_boundary(job)
    assert error.value.reason == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["type", "payload", "environment"])
async def test_job_claim_cannot_execute_changed_in_memory_data(runtime, changed):
    job = await _setup_running_job(runtime)
    if changed == "type":
        job.type = "profiling"
    elif changed == "payload":
        job.payload = {"limit": 999}
    else:
        job.environment = "demo"
    with pytest.raises(ExecutionGuardError) as error:
        await runtime._validate_execution_boundary(job)
    assert error.value.reason == "job_changed"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestExecutionGuardEnvironmentValidation:
    """Test environment validation in execution guard."""

    @pytest.mark.asyncio
    async def test_job_environment_mismatch_quarantines(self, runtime, state):
        """Job with different environment is quarantined."""
        job_id = await runtime.enqueue_job("discovery", {}, environment="demo")
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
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
        
        job = await _setup_running_job(runtime)
        job.id = job_id
        job.environment = "demo"
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "environment_mismatch"

    @pytest.mark.asyncio
    async def test_payload_environment_mismatch_quarantines(self, runtime, state):
        """Job with payload environment mismatch is quarantined."""
        job_id = await runtime.enqueue_job("discovery", {"environment": "demo"})
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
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
        
        job = await _setup_running_job(runtime)
        job.id = job_id
        job.payload = {"environment": "demo"}
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "payload_environment_mismatch"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestExecutionGuardWorkerOwnership:
    """Test worker ownership validation in execution guard."""

    @pytest.mark.asyncio
    async def test_job_owned_by_different_worker_rejected(self, runtime, state):
        """Job claimed by different worker is rejected."""
        job_id = await runtime.enqueue_job("discovery", {"limit": 1})
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            now = datetime.now(UTC).isoformat()
            future = (datetime.now(UTC).timestamp() + 3600)
            lock_expires_iso = datetime.fromtimestamp(future, UTC).isoformat()
            await db.execute(
                """UPDATE autonomous_jobs SET
                   status = 'running', worker_id = 'other_worker', started_at = ?, lock_expires_at = ?
                   WHERE id = ?""",
                (now, lock_expires_iso, job_id)
            )
            await db.commit()
        
        job = await _setup_running_job(runtime)
        job.id = job_id
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "worker_mismatch"

    @pytest.mark.asyncio
    async def test_lease_expired_rejected(self, runtime, state):
        """Job with expired lease is rejected."""
        job_id = await runtime.enqueue_job("discovery", {"limit": 1})
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
            now = datetime.now(UTC).isoformat()
            await db.execute(
                """UPDATE autonomous_jobs SET
                   status = 'running', worker_id = ?, started_at = ?, lock_expires_at = ?,
                   claim_token = 'fixture-token'
                   WHERE id = ?""",
                (runtime.worker_id, now, past, job_id)
            )
            await db.commit()
        
        job = await _setup_running_job(runtime)
        job.id = job_id
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "lease_expired"

    @pytest.mark.asyncio
    async def test_lease_valid_accepted(self, runtime):
        """Job with valid lease is accepted."""
        job = await _setup_running_job(runtime)
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "active"
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            # Should not raise
            await runtime._validate_execution_boundary(job)


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestExecutionGuardSafetyControls:
    """Test safety controls in execution guard."""

    @pytest.mark.asyncio
    async def test_pause_all_blocks_execution(self, runtime):
        """Global pause_all blocks execution."""
        runtime._pause_all = True
        job = await _setup_running_job(runtime)
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "pause_all"

    @pytest.mark.asyncio
    async def test_emergency_stop_blocks_execution(self, runtime):
        """Emergency stop blocks execution."""
        await runtime.set_emergency_stop(True, "Test stop", "actor")
        job = await _setup_running_job(runtime)
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "emergency_stop"

    @pytest.mark.asyncio
    async def test_shadow_mode_warning_logged(self, runtime, caplog):
        """SHADOW mode warning is logged when not in mock mode."""
        runtime.mock_mode = False
        job = await _setup_running_job(runtime)
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "active"
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            await runtime._validate_execution_boundary(job)
            
            # Check warning logged
            assert any("SHADOW mode should be ON" in record.message for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestExecutionGuardHandlerValidation:
    """Test handler validation in execution guard."""

    @pytest.mark.asyncio
    async def test_no_handler_registered_rejected(self, runtime):
        """Job with no registered handler is rejected."""
        job = await _setup_running_job(runtime, "nonexistent_type")
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "no_handler"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestExecutionGuardRateLimits:
    """Test rate limiting in execution guard."""

    @pytest.mark.asyncio
    async def test_rate_limit_exceeded_blocks_execution(self, runtime, state):
        """Rate limit exceeded blocks execution."""
        # Create many completed jobs in the last minute
        import aiosqlite
        now = datetime.now(UTC).isoformat()
        recent = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
        
        async with aiosqlite.connect(state.db_path) as db:
            for i in range(100):
                await db.execute(
                    """INSERT INTO autonomous_jobs
                       (id, type, payload_json, status, priority, worker_id,
                        completed_at, created_at, updated_at, environment)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"recent_job_{i}", "discovery", '{}', "completed", 50,
                        runtime.worker_id, now, recent, recent, "production"
                    )
                )
            await db.commit()
        
        job = await _setup_running_job(runtime)
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "rate_limit_exceeded"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestExecutionGuardQuarantine:
    """Test quarantine behavior in execution guard."""

    @pytest.mark.asyncio
    async def test_guard_failure_quarantines_job(self, runtime, state):
        """Execution guard failure quarantines the job."""
        job = await _setup_running_job(runtime)
        
        # Cause environment mismatch by updating in database
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET environment = 'demo' WHERE id = ?",
                (job.id,)
            )
            await db.commit()
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            await runtime._execute_job(job)
        
        # Job should be quarantined
        rows = await _query(state,
            "SELECT status, last_error FROM autonomous_jobs WHERE id = ?", (job.id,)
        )
        assert rows[0]["status"] == "quarantined"
        assert "environment_mismatch" in rows[0]["last_error"]

    @pytest.mark.asyncio
    async def test_quarantine_logs_audit(self, runtime, state):
        """Quarantine logs audit entry."""
        job = await _setup_running_job(runtime)
        
        # Cause environment mismatch by updating in database
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET environment = 'demo' WHERE id = ?",
                (job.id,)
            )
            await db.commit()
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            await runtime._execute_job(job)
        
        # Check audit log
        rows = await _query(state,
            "SELECT * FROM autonomous_audit WHERE job_id = ? AND action = 'job_quarantined'", (job.id,)
        )
        assert len(rows) >= 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])