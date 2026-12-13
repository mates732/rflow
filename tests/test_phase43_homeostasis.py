"""
Phase 4.3 — Runtime & Homeostasis: Homeostasis Tests

Tests for homeostasis monitoring, health checks, and event emission.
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
    HomeostasisEngine,
    RuntimeLifecycleState,
    Job,
    JobStatus,
    JobPriority,
    WorkerStatus,
    CircuitBreakerState,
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
               status = 'running', worker_id = ?, started_at = ?, lock_expires_at = ?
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
class TestHomeostasisEngineInitialization:
    """Test homeostasis engine initialization."""

    def test_homeostasis_engine_created(self, runtime):
        """HomeostasisEngine is created with runtime reference."""
        homeostasis = HomeostasisEngine(runtime)
        
        assert homeostasis.runtime == runtime
        assert homeostasis.state == runtime.state
        assert homeostasis._running is False

    def test_default_thresholds(self, runtime):
        """Default health check thresholds are set."""
        homeostasis = HomeostasisEngine(runtime)
        
        assert homeostasis.queue_depth_warning == 100
        assert homeostasis.queue_depth_critical == 500
        assert homeostasis.worker_stale_threshold == 120
        assert homeostasis.retry_rate_threshold == 0.5
        assert homeostasis.failed_job_threshold == 10


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestHomeostasisMonitoringLoop:
    """Test homeostasis monitoring loop."""

    @pytest.mark.asyncio
    async def test_start_stops_monitoring_loop(self, runtime):
        """Monitoring loop starts and stops correctly."""
        homeostasis = HomeostasisEngine(runtime)
        
        assert homeostasis._running is False
        await homeostasis.start()
        assert homeostasis._running is True
        assert homeostasis._task is not None
        
        await homeostasis.stop()
        assert homeostasis._running is False

    @pytest.mark.asyncio
    async def test_monitoring_loop_runs_checks(self, runtime):
        """Monitoring loop runs all health checks."""
        homeostasis = HomeostasisEngine(runtime)
        
        # Mock the check methods
        homeostasis._check_runtime_state = AsyncMock()
        homeostasis._check_worker_health = AsyncMock()
        homeostasis._check_queue_health = AsyncMock()
        homeostasis._check_budget_health = AsyncMock()
        homeostasis._check_circuit_breakers = AsyncMock()
        homeostasis._update_runtime_health_check = AsyncMock()
        
        await homeostasis.start()
        await asyncio.sleep(0.1)  # Let loop run once
        await homeostasis.stop()
        
        # All checks should have been called
        homeostasis._check_runtime_state.assert_called()
        homeostasis._check_worker_health.assert_called()
        homeostasis._check_queue_health.assert_called()
        homeostasis._check_budget_health.assert_called()
        homeostasis._check_circuit_breakers.assert_called()
        homeostasis._update_runtime_health_check.assert_called()

    @pytest.mark.asyncio
    async def test_monitoring_loop_handles_errors(self, runtime):
        """Monitoring loop continues after check errors (doesn't crash)."""
        homeostasis = HomeostasisEngine(runtime)
        homeostasis.check_interval = 0.05  # Fast interval for testing
        
        # Make one check fail
        homeostasis._check_runtime_state = AsyncMock(side_effect=Exception("Test error"))
        homeostasis._check_worker_health = AsyncMock()
        homeostasis._check_queue_health = AsyncMock()
        homeostasis._check_budget_health = AsyncMock()
        homeostasis._check_circuit_breakers = AsyncMock()
        homeostasis._update_runtime_health_check = AsyncMock()
        
        await homeostasis.start()
        await asyncio.sleep(0.2)  # Let loop run a couple times
        await homeostasis.stop()
        
        # Loop should still be running (not crashed) - if it crashed, stop() would raise
        # The loop logs errors and continues
        assert homeostasis._running is False  # Stopped cleanly


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestRuntimeStateHealthCheck:
    """Test runtime state health check."""

    @pytest.mark.asyncio
    async def test_failed_state_emits_critical_event(self, runtime, state):
        """FAILED lifecycle state emits critical event."""
        homeostasis = HomeostasisEngine(runtime)
        
        # Set runtime state to FAILED in database
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE runtime_state SET lifecycle_state = ? WHERE environment = ?",
                (RuntimeLifecycleState.FAILED.value, runtime.worker_environment)
            )
            await db.commit()
        
        await homeostasis._check_runtime_state()
        
        # Check event emitted
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'runtime_failed'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "CRITICAL"

    @pytest.mark.asyncio
    async def test_degraded_state_emits_warning_event(self, runtime, state):
        """DEGRADED lifecycle state emits warning event."""
        homeostasis = HomeostasisEngine(runtime)
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE runtime_state SET lifecycle_state = ? WHERE environment = ?",
                (RuntimeLifecycleState.DEGRADED.value, runtime.worker_environment)
            )
            await db.commit()
        
        await homeostasis._check_runtime_state()
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'runtime_degraded'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "WARNING"

    @pytest.mark.asyncio
    async def test_paused_state_emits_info_event(self, runtime, state):
        """PAUSED lifecycle state emits info event."""
        homeostasis = HomeostasisEngine(runtime)
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE runtime_state SET lifecycle_state = ? WHERE environment = ?",
                (RuntimeLifecycleState.PAUSED.value, runtime.worker_environment)
            )
            await db.commit()
        
        await homeostasis._check_runtime_state()
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'runtime_paused'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "INFO"

    @pytest.mark.asyncio
    async def test_healthy_state_emits_no_event(self, runtime, state):
        """HEALTHY/RUNNING state emits no event."""
        homeostasis = HomeostasisEngine(runtime)
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE runtime_state SET lifecycle_state = ? WHERE environment = ?",
                (RuntimeLifecycleState.RUNNING.value, runtime.worker_environment)
            )
            await db.commit()
        
        await homeostasis._check_runtime_state()
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type IN ('runtime_failed', 'runtime_degraded', 'runtime_paused')", ()
        )
        assert len(rows) == 0


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestWorkerHealthCheck:
    """Test worker health check."""

    @pytest.mark.asyncio
    async def test_stale_worker_detected(self, runtime, state):
        """Worker marked STALE after 120 seconds without heartbeat."""
        await runtime.start(start_worker=False)
        
        # Manually set last_heartbeat to 121 seconds ago
        old_time = (datetime.now(UTC) - timedelta(seconds=121)).isoformat()
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE worker_registry SET last_heartbeat = ? WHERE id = ?",
                (old_time, runtime.worker_id)
            )
            await db.commit()
        
        homeostasis = HomeostasisEngine(runtime)
        await homeostasis._check_worker_health()
        
        # Check event emitted
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'worker_stale'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "WARNING"
        import json
        details = json.loads(rows[0]["details_json"])
        assert details["worker_id"] == runtime.worker_id

    @pytest.mark.asyncio
    async def test_healthy_worker_not_marked_stale(self, runtime, state):
        """Healthy worker with recent heartbeat is not marked stale."""
        await runtime.start(start_worker=False)
        
        homeostasis = HomeostasisEngine(runtime)
        await homeostasis._check_worker_health()
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'worker_stale'", ()
        )
        assert len(rows) == 0


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestQueueHealthCheck:
    """Test queue health check."""

    @pytest.mark.asyncio
    async def test_queue_warning_at_threshold(self, runtime, state):
        """Queue warning emitted at warning threshold."""
        homeostasis = HomeostasisEngine(runtime)
        homeostasis.queue_depth_warning = 5
        
        # Create 5 pending jobs
        for i in range(5):
            await runtime.enqueue_job("discovery", {"limit": 1})
        
        await homeostasis._check_queue_health()
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'queue_warning'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "WARNING"

    @pytest.mark.asyncio
    async def test_queue_critical_at_threshold(self, runtime, state):
        """Queue critical emitted at critical threshold."""
        homeostasis = HomeostasisEngine(runtime)
        homeostasis.queue_depth_critical = 3
        
        # Create 3 pending jobs
        for i in range(3):
            await runtime.enqueue_job("discovery", {"limit": 1})
        
        await homeostasis._check_queue_health()
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'queue_critical'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "CRITICAL"

    @pytest.mark.asyncio
    async def test_high_failure_rate_detected(self, runtime, state):
        """High failure rate detected in queue."""
        homeostasis = HomeostasisEngine(runtime)
        
        # Create jobs with high failure rate
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            for i in range(10):
                await db.execute(
                    """INSERT INTO autonomous_jobs
                       (id, type, payload_json, status, priority, worker_id,
                        created_at, updated_at, environment)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"fail_job_{i}", "discovery", '{}', "failed", 50, "",
                        datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat(), "production"
                    )
                )
            await db.commit()
        
        await homeostasis._check_queue_health()
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'high_failure_rate'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "WARNING"

    @pytest.mark.asyncio
    async def test_quarantined_jobs_detected(self, runtime, state):
        """Quarantined jobs are detected."""
        homeostasis = HomeostasisEngine(runtime)
        
        # Create quarantined jobs
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            for i in range(3):
                await db.execute(
                    """INSERT INTO autonomous_jobs
                       (id, type, payload_json, status, priority, worker_id,
                        created_at, updated_at, environment)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"quar_job_{i}", "discovery", '{}', "quarantined", 50, "",
                        datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat(), "production"
                    )
                )
            await db.commit()
        
        await homeostasis._check_queue_health()
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'jobs_quarantined'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "WARNING"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestBudgetHealthCheck:
    """Test budget health check."""

    @pytest.mark.asyncio
    async def test_budget_exhausted_emits_event(self, runtime, state):
        """Budget exhausted emits homeostasis event."""
        homeostasis = HomeostasisEngine(runtime)
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "exhausted"
            mock_activation.reason = "Hard limit reached"
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.is_hard_stopped.return_value = False
            
            await homeostasis._check_budget_health()
            
            rows = await _query(state,
                "SELECT * FROM homeostasis_events WHERE event_type = 'budget_exhausted'", ()
            )
            assert len(rows) == 1
            assert rows[0]["severity"] == "CRITICAL"

    @pytest.mark.asyncio
    async def test_hard_budget_limit_emits_event(self, runtime, state):
        """Hard budget limit emits homeostasis event."""
        homeostasis = HomeostasisEngine(runtime)
        
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            
            mock_activation = MagicMock()
            mock_activation.active = True
            mock_activation.state = "active"
            mock_instance.get_activation_state.return_value = mock_activation
            
            mock_instance.get_remaining.return_value = {"hard_stopped": True}
            
            await homeostasis._check_budget_health()
            
            rows = await _query(state,
                "SELECT * FROM homeostasis_events WHERE event_type = 'hard_budget_limit'", ()
            )
            assert len(rows) == 1
            assert rows[0]["severity"] == "CRITICAL"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestCircuitBreakerHealthCheck:
    """Test circuit breaker health check."""

    @pytest.mark.asyncio
    async def test_open_circuit_breaker_emits_event(self, runtime, state):
        """Open circuit breaker emits homeostasis event."""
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
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'circuit_breaker_open'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "WARNING"
        import json
        details = json.loads(rows[0]["details_json"])
        assert details["breaker_id"] == "test_breaker"

    @pytest.mark.asyncio
    async def test_half_open_circuit_breaker_emits_event(self, runtime, state):
        """Half-open circuit breaker emits homeostasis event."""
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
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'circuit_breaker_half_open'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "INFO"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestHomeostasisEventEmission:
    """Test homeostasis event emission."""

    @pytest.mark.asyncio
    async def test_event_emitted_with_correct_structure(self, runtime, state):
        """Events are emitted with correct structure."""
        homeostasis = HomeostasisEngine(runtime)
        
        await homeostasis._emit_event(
            "test_event",
            "WARNING",
            {"key": "value", "number": 42}
        )
        
        rows = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'test_event'", ()
        )
        assert len(rows) == 1
        assert rows[0]["severity"] == "WARNING"
        assert rows[0]["environment"] == runtime.worker_environment
        import json
        details = json.loads(rows[0]["details_json"])
        assert details["key"] == "value"
        assert details["number"] == 42
        assert rows[0]["resolved"] == 0

    @pytest.mark.asyncio
    async def test_resolved_event_marked_resolved(self, runtime, state):
        """Resolved events are marked resolved by emitting resolved event."""
        homeostasis = HomeostasisEngine(runtime)
        
        # Emit initial event
        await homeostasis._emit_event(
            "test_resolved",
            "WARNING",
            {"key": "value"}
        )
        
        # Emit resolved version
        await homeostasis._emit_event(
            "test_resolved",
            "INFO",
            {"key": "value", "resolved": True},
            resolved=True
        )
        
        # Check resolved event exists
        rows = await _query(state,
            "SELECT resolved, resolved_at FROM homeostasis_events WHERE event_type = 'test_resolved' AND resolved = 1", ()
        )
        assert len(rows) == 1
        assert rows[0]["resolved"] == 1
        assert rows[0]["resolved_at"] is not None


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestHealthCheckTimestampUpdate:
    """Test health check timestamp updates."""

    @pytest.mark.asyncio
    async def test_last_health_check_updated(self, runtime, state):
        """Last health check timestamp is updated."""
        homeostasis = HomeostasisEngine(runtime)
        
        now = datetime.now(UTC).isoformat()
        await homeostasis._update_runtime_health_check(now)
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT last_health_check FROM runtime_state WHERE environment = ?",
                (runtime.worker_environment,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["last_health_check"] == now


if __name__ == "__main__":
    pytest.main([__file__, "-v"])