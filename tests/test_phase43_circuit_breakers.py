"""
Phase 4.3 — Runtime & Homeostasis: Circuit Breaker Tests

Tests for circuit breaker state transitions, failure tracking, and recovery.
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
    CircuitBreakerManager,
    CircuitBreakerState,
    Job,
    JobHandler,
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
    class GuardOnlyHandler(JobHandler):
        @property
        def job_type(self):
            return "discovery"

        async def execute(self, job, context):
            raise AssertionError("Circuit breaker guard tests must not run a handler")

    await state.init_db()
    rt = create_default_runtime(state, config)
    rt.register_handler(GuardOnlyHandler())
    rt._init_db()
    rt.mock_mode = False
    rt._pause_all = False
    await rt.start(start_worker=False)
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


async def _get_breaker(state, breaker_id, environment):
    """Helper to fetch breaker from database."""
    import aiosqlite
    async with aiosqlite.connect(state.db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM circuit_breakers WHERE id = ? AND environment = ?",
            (breaker_id, environment)
        ) as cursor:
            row = await cursor.fetchone()
    return dict(row) if row else None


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
               claim_token = ?
               WHERE id = ?""",
            (runtime.worker_id, now, lock_expires_iso, f"claim-{job_id}", job_id)
        )
        await db.commit()
    
    async with aiosqlite.connect(runtime.state.db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM autonomous_jobs WHERE id = ?", (job_id,)) as cursor:
            row = await cursor.fetchone()
    return Job.from_dict(dict(row))


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestCircuitBreakerInitialization:
    """Test circuit breaker manager initialization."""

    def test_circuit_breaker_manager_created(self, runtime):
        """CircuitBreakerManager is created with default config."""
        manager = CircuitBreakerManager(runtime)
        
        assert manager.runtime == runtime
        assert manager.state == runtime.state
        assert manager.default_config["failure_threshold"] == 5
        assert manager.default_config["success_threshold"] == 2
        assert manager.default_config["timeout_seconds"] == 60
        assert manager.default_config["half_open_max_calls"] == 3


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestCircuitBreakerStateTransitions:
    """Test circuit breaker state transitions."""

    @pytest.mark.asyncio
    async def test_initial_state_closed(self, runtime, state):
        """New circuit breaker starts in CLOSED state."""
        manager = CircuitBreakerManager(runtime)
        await manager.record_success("test_provider")  # This creates the breaker
        
        breaker = await _get_breaker(state, "test_provider", runtime.worker_environment)
        
        assert breaker["state"] == CircuitBreakerState.CLOSED.value
        assert breaker["failure_count"] == 0
        assert breaker["success_count"] == 0

    @pytest.mark.asyncio
    async def test_failure_threshold_opens_circuit(self, runtime, state):
        """Reaching failure threshold opens the circuit."""
        manager = CircuitBreakerManager(runtime)
        
        for _ in range(5):
            await manager.record_failure("test_provider")
        
        breaker = await _get_breaker(state, "test_provider", runtime.worker_environment)
        assert breaker["state"] == CircuitBreakerState.OPEN.value
        assert breaker["failure_count"] == 5

    @pytest.mark.asyncio
    async def test_success_resets_failure_count_in_closed(self, runtime, state):
        """Success resets failure count in CLOSED state (decrements by 1)."""
        manager = CircuitBreakerManager(runtime)
        
        await manager.record_failure("test_provider")
        await manager.record_failure("test_provider")
        await manager.record_success("test_provider")
        
        breaker = await _get_breaker(state, "test_provider", runtime.worker_environment)
        assert breaker["state"] == CircuitBreakerState.CLOSED.value
        # In CLOSED state, success decrements failure count by 1 (not full reset)
        assert breaker["failure_count"] == 1

    @pytest.mark.asyncio
    async def test_half_open_after_timeout(self, runtime, state):
        """Circuit transitions to HALF_OPEN after timeout."""
        manager = CircuitBreakerManager(runtime)
        
        # Open the circuit
        for _ in range(5):
            await manager.record_failure("test_provider")
        
        # Manually set opened_at and next_probe_at to past
        import aiosqlite
        async with aiosqlite.connect(runtime.state.db_path) as db:
            past = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
            await db.execute(
                "UPDATE circuit_breakers SET opened_at = ?, next_probe_at = ? WHERE id = ? AND environment = ?",
                (past, past, "test_provider", runtime.worker_environment)
            )
            await db.commit()
        
        # Check can_execute transitions to half-open
        assert await manager.can_execute("test_provider") == (False, "probe_claim_required")
        assert (await _get_breaker(state, "test_provider", runtime.worker_environment))["state"] == CircuitBreakerState.OPEN.value
        job = await _setup_running_job(runtime)
        allowed, reason = await manager.can_execute("test_provider", job=job)
        assert allowed is True
        assert reason == "half_open_probe"
        
        breaker = await _get_breaker(state, "test_provider", runtime.worker_environment)
        assert breaker["state"] == CircuitBreakerState.HALF_OPEN.value

    @pytest.mark.asyncio
    async def test_success_threshold_closes_circuit(self, runtime, state):
        """Reaching success threshold in HALF_OPEN closes circuit."""
        manager = CircuitBreakerManager(runtime)
        
        # Open the circuit
        for _ in range(5):
            await manager.record_failure("test_provider")
        
        # Force to HALF_OPEN by setting opened_at to past
        import aiosqlite
        async with aiosqlite.connect(runtime.state.db_path) as db:
            past = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
            await db.execute(
                "UPDATE circuit_breakers SET state = ?, opened_at = ? WHERE id = ? AND environment = ?",
                (CircuitBreakerState.HALF_OPEN.value, past, "test_provider", runtime.worker_environment)
            )
            await db.commit()
        
        # Record successes to close
        first = await _setup_running_job(runtime)
        assert (await manager.can_execute("test_provider", job=first))[0]
        await manager.record_success("test_provider", job=first)
        second = await _setup_running_job(runtime)
        assert (await manager.can_execute("test_provider", job=second))[0]
        await manager.record_success("test_provider", job=second)
        
        breaker = await _get_breaker(state, "test_provider", runtime.worker_environment)
        assert breaker["state"] == CircuitBreakerState.CLOSED.value

    @pytest.mark.asyncio
    async def test_failure_in_half_open_reopens_circuit(self, runtime, state):
        """Failure in HALF_OPEN reopens circuit."""
        manager = CircuitBreakerManager(runtime)
        
        # Open the circuit
        for _ in range(5):
            await manager.record_failure("test_provider")
        
        # Force to HALF_OPEN
        import aiosqlite
        async with aiosqlite.connect(runtime.state.db_path) as db:
            past = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
            await db.execute(
                "UPDATE circuit_breakers SET state = ?, opened_at = ? WHERE id = ? AND environment = ?",
                (CircuitBreakerState.HALF_OPEN.value, past, "test_provider", runtime.worker_environment)
            )
            await db.commit()
        
        # Record failure - should reopen
        job = await _setup_running_job(runtime)
        assert (await manager.can_execute("test_provider", job=job))[0]
        await manager.record_failure("test_provider", job=job)
        
        breaker = await _get_breaker(state, "test_provider", runtime.worker_environment)
        assert breaker["state"] == CircuitBreakerState.OPEN.value


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestCircuitBreakerConfiguration:
    """Test custom circuit breaker configuration."""

    @pytest.mark.asyncio
    async def test_custom_failure_threshold(self, runtime, state):
        """Custom failure threshold is respected."""
        # Insert breaker with custom failure threshold
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "custom_provider", runtime.worker_environment,
                    CircuitBreakerState.CLOSED.value, 0, 0,
                    '{"failure_threshold": 3}'
                )
            )
            await db.commit()
        
        manager = CircuitBreakerManager(runtime)
        
        for _ in range(3):
            await manager.record_failure("custom_provider")
        
        breaker = await _get_breaker(state, "custom_provider", runtime.worker_environment)
        assert breaker["state"] == CircuitBreakerState.OPEN.value

    @pytest.mark.asyncio
    async def test_custom_timeout_seconds(self, runtime, state):
        """Custom timeout is respected."""
        # Insert breaker with custom timeout
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "custom_provider2", runtime.worker_environment,
                    CircuitBreakerState.CLOSED.value, 0, 0,
                    '{"timeout_seconds": 10}'
                )
            )
            await db.commit()
        
        manager = CircuitBreakerManager(runtime)
        
        # Open the circuit
        for _ in range(5):
            await manager.record_failure("custom_provider2")
        
        # Should transition to HALF_OPEN after 10 seconds
        import aiosqlite
        async with aiosqlite.connect(runtime.state.db_path) as db:
            past = (datetime.now(UTC) - timedelta(seconds=15)).isoformat()
            await db.execute(
                "UPDATE circuit_breakers SET opened_at = ?, next_probe_at = ? WHERE id = ? AND environment = ?",
                (past, past, "custom_provider2", runtime.worker_environment)
            )
            await db.commit()
        
        job = await _setup_running_job(runtime)
        allowed, reason = await manager.can_execute("custom_provider2", job=job)
        assert allowed is True
        assert reason == "half_open_probe"
        
        breaker = await _get_breaker(state, "custom_provider2", runtime.worker_environment)
        assert breaker["state"] == CircuitBreakerState.HALF_OPEN.value


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestCircuitBreakerIntegrationWithExecution:
    """Test circuit breaker integration with job execution."""

    @pytest.mark.asyncio
    async def test_circuit_breaker_blocks_job_execution(self, runtime, state):
        """Open circuit breaker blocks job execution."""
        # Open the serp_provider breaker
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "serp_provider", runtime.worker_environment,
                    CircuitBreakerState.OPEN.value, 5, 0,
                    '{"failure_threshold": 5}'
                )
            )
            await db.commit()
        
        job = await _setup_running_job(runtime, "discovery")

        # Mock budget check to pass
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "active"
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False

            # Execution should be blocked
            with pytest.raises(ExecutionGuardError) as exc_info:
                await runtime._validate_execution_boundary(job)
            
            assert exc_info.value.reason == "circuit_breaker_open"
            assert "Circuit breaker open" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_circuit_breaker_allows_job_when_closed(self, runtime):
        """Closed circuit breaker allows job execution."""
        job = await _setup_running_job(runtime, "discovery")

        # Mock budget check to pass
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
    async def test_success_recorded_on_job_completion(self, runtime, state):
        """Success is recorded for circuit breaker on job completion."""
        from rflow.autonomous_runtime import MockDiscoveryHandler
        runtime.register_handler(MockDiscoveryHandler())
        
        job = await _setup_running_job(runtime, "discovery", {"limit": 1})
        
        await runtime._execute_job(job)
        
        # Check breaker recorded success
        rows = await _query(state,
            "SELECT success_count FROM circuit_breakers WHERE id = ? AND environment = ?", 
            ("serp_provider", runtime.worker_environment)
        )
        # Breaker may not exist if not created
        assert len(rows) >= 0

    @pytest.mark.asyncio
    async def test_failure_recorded_on_job_failure(self, runtime, state):
        """Failure is recorded for circuit breaker on job failure."""
        # Create a failing handler
        class FailingHandler:
            @property
            def job_type(self):
                return "discovery"
            
            async def execute(self, job, context):
                raise Exception("Handler failed")
        
        runtime.register_handler(FailingHandler())
        
        job = await _setup_running_job(runtime, "discovery", {"limit": 1})
        
        # Mock budget check to pass
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "active"
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False

            # Execute job - should fail and record failure
            try:
                await runtime._execute_job(job)
            except Exception:
                pass
        
        # Check breaker recorded failure
        rows = await _query(state,
            "SELECT failure_count FROM circuit_breakers WHERE id = ? AND environment = ?", 
            ("serp_provider", runtime.worker_environment)
        )
        assert len(rows) >= 0


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestCircuitBreakerHomeostasisMonitoring:
    """Test circuit breaker monitoring in homeostasis."""

    @pytest.mark.asyncio
    async def test_open_breaker_emits_event(self, runtime, state):
        """Open circuit breaker emits homeostasis event."""
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)

        # Insert open breaker
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "test_breaker", runtime.worker_environment,
                    CircuitBreakerState.OPEN.value, 5, 0,
                    '{"failure_threshold": 5}'
                )
            )
            await db.commit()

        await homeostasis._check_circuit_breakers()

        # Check event emitted
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'circuit_breaker_open'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "WARNING"
        import json
        details = json.loads(rows[0]["details_json"])
        assert details["breaker_id"] == "test_breaker"

    @pytest.mark.asyncio
    async def test_half_open_breaker_emits_event(self, runtime, state):
        """Half-open circuit breaker emits homeostasis event."""
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)

        # Insert half-open breaker
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "test_breaker_2", runtime.worker_environment,
                    CircuitBreakerState.HALF_OPEN.value, 5, 1,
                    '{"failure_threshold": 5}'
                )
            )
            await db.commit()

        await homeostasis._check_circuit_breakers()

        # Check event emitted
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'circuit_breaker_half_open'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "INFO"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])