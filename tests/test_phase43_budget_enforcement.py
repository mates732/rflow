"""
Phase 4.3 — Runtime & Homeostasis: Budget Enforcement Tests

Tests for budget guard integration in execution boundary validation.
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
    Job,
    JobHandler,
    JobStatus,
    JobPriority,
    ExecutionGuardError,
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
    class GuardOnlyHandler(JobHandler):
        @property
        def job_type(self):
            return "discovery"

        async def execute(self, job, context):
            raise AssertionError("Budget guard tests must not run a handler")

    await state.init_db()
    rt = create_default_runtime(state, config)
    rt.register_handler(GuardOnlyHandler())
    rt._init_db()
    # Disable mock mode for budget enforcement tests
    rt.mock_mode = False
    # Disable pause_all for budget enforcement tests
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


async def _setup_running_job(runtime, job_type="discovery", payload=None, job_id=None):
    """Helper to create a persisted RUNNING job with valid lease."""
    if payload is None:
        payload = {"limit": 5}
    
    if job_id is None:
        job_id = await runtime.enqueue_job(job_type, payload)
    
    import aiosqlite
    async with aiosqlite.connect(runtime.state.db_path) as db:
        now = datetime.now(UTC).isoformat()
        # Set lock_expires_at to future to avoid lease expiry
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
    
    # Fetch the job from database
    async with aiosqlite.connect(runtime.state.db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM autonomous_jobs WHERE id = ?", (job_id,)) as cursor:
            row = await cursor.fetchone()
    return Job.from_dict(dict(row))


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestBudgetGuardIntegration:
    """Test budget guard in execution boundary validation."""

    @pytest.mark.asyncio
    async def test_budget_inactive_blocks_execution(self, runtime):
        """Inactive budget blocks job execution."""
        job = await _setup_running_job(runtime)
        
        # Mock CostControlManager to return inactive budget
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance

            mock_activation = MagicMock()
            mock_activation.active = False
            mock_activation.state = "disabled"
            mock_activation.reason = "Budget not configured"
            mock_instance.get_activation_state.return_value = mock_activation

            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)

            assert exc_info.value.reason == "budget_inactive"
            assert "Budget not active" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_budget_exhausted_blocks_execution(self, runtime):
        """Exhausted budget blocks job execution."""
        job = await _setup_running_job(runtime)

        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance

            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = True

            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)

            assert exc_info.value.reason == "budget_exhausted"
            assert "Hard budget limit reached" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_budget_active_allows_execution(self, runtime):
        """Active budget allows job execution."""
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
    async def test_budget_check_blocks_when_not_configured(self, runtime):
        """Unavailable budget control must not permit real execution."""
        job = await _setup_running_job(runtime)

        # CostControlManager raises exception (not configured)
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_cm.side_effect = ImportError("Not available")

            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            assert exc_info.value.reason == "budget_unavailable"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestBudgetEnforcementInJobExecution:
    """Test budget enforcement during actual job execution."""

    @pytest.mark.asyncio
    async def test_job_quarantined_when_budget_inactive(self, runtime, state):
        """Job is quarantined when budget inactive during execution."""
        await runtime.start(start_worker=False)

        job_id = await runtime.enqueue_job("discovery", {"limit": 5})

        # Set job to RUNNING
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            now = datetime.now(UTC).isoformat()
            future = (datetime.now(UTC).timestamp() + 3600)
            lock_expires_iso = datetime.fromtimestamp(future, UTC).isoformat()
            await db.execute(
                """UPDATE autonomous_jobs SET
                   status = 'running', worker_id = ?, started_at = ?, lock_expires_at = ?
                   WHERE id = ?""",
                (runtime.worker_id, now, lock_expires_iso, job_id)
            )
            await db.commit()

        # Mock budget as inactive
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance

            mock_activation = MagicMock()
            mock_activation.active = False
            mock_activation.state = "disabled"
            mock_activation.reason = "Not configured"
            mock_instance.get_activation_state.return_value = mock_activation

            # Execute job - should be quarantined
            job = await _setup_running_job(runtime, job_id=job_id)

            await runtime._execute_job(job)

        # Job should be quarantined
        rows = await _query(state,
            "SELECT status, last_error FROM autonomous_jobs WHERE id = ?", (job_id,)
        )
        assert rows[0]["status"] == "quarantined"
        assert "budget_inactive" in rows[0]["last_error"]

    @pytest.mark.asyncio
    async def test_job_quarantined_when_budget_exhausted(self, runtime, state):
        """Job is quarantined when budget exhausted during execution."""
        await runtime.start(start_worker=False)

        job_id = await runtime.enqueue_job("discovery", {"limit": 5})

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            now = datetime.now(UTC).isoformat()
            future = (datetime.now(UTC).timestamp() + 3600)
            lock_expires_iso = datetime.fromtimestamp(future, UTC).isoformat()
            await db.execute(
                """UPDATE autonomous_jobs SET
                   status = 'running', worker_id = ?, started_at = ?, lock_expires_at = ?
                   WHERE id = ?""",
                (runtime.worker_id, now, lock_expires_iso, job_id)
            )
            await db.commit()

        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance

            mock_activation = MagicMock()
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = True

            job = await _setup_running_job(runtime, job_id=job_id)

            await runtime._execute_job(job)

        rows = await _query(state,
            "SELECT status, last_error FROM autonomous_jobs WHERE id = ?", (job_id,)
        )
        assert rows[0]["status"] == "quarantined"
        assert "budget_exhausted" in rows[0]["last_error"]


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestBudgetReservationIntegration:
    """Test budget reservation integration (if implemented)."""

    @pytest.mark.asyncio
    async def test_budget_reservation_created_for_job(self, runtime):
        """Budget reservation is created for job execution (if implemented)."""
        # This test documents expected behavior when budget reservations are implemented
        # Currently the autonomous runtime doesn't create reservations directly
        # but relies on CostControlManager's internal reservation system
        pass


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestBudgetHealthInHomeostasis:
    """Test budget health monitoring in homeostasis."""

    @pytest.mark.asyncio
    async def test_budget_exhausted_detected_by_homeostasis(self, runtime, state):
        """Homeostasis detects exhausted budget."""
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)

        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance

            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "exhausted"
            mock_activation.reason = "Hard limit reached"
            mock_instance.get_activation_state.return_value = mock_activation
            
            # Mock get_remaining to return hard_stopped
            mock_instance.get_remaining.return_value = {"hard_stopped": True}

            await homeostasis._check_budget_health()

            # Check event emitted
            rows = await _query(state,
                "SELECT * FROM homeostasis_events WHERE event_type = 'budget_exhausted'", ()
            )
            assert len(rows) == 1
            assert rows[0]["severity"] == "CRITICAL"
            import json
            details = json.loads(rows[0]["details_json"])
            assert details["reason"] == "Hard limit reached"

    @pytest.mark.asyncio
    async def test_hard_budget_limit_detected_by_homeostasis(self, runtime, state):
        """Homeostasis detects hard budget limit."""
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)

        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance

            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "active"
            mock_instance.get_activation_state.return_value = mock_activation
            
            # Mock get_remaining to return hard_stopped
            mock_instance.get_remaining.return_value = {"hard_stopped": True}

            await homeostasis._check_budget_health()

            rows = await _query(state,
                "SELECT * FROM homeostasis_events WHERE event_type = 'hard_budget_limit'", ()
            )
            assert len(rows) == 1
            assert rows[0]["severity"] == "CRITICAL"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])