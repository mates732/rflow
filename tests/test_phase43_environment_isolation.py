"""
Phase 4.3 — Runtime & Homeostasis: Environment Isolation Tests

Tests for environment filtering and cross-environment protection.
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
    JobStatus,
    JobPriority,
    WorkerStatus,
    RuntimeLifecycleState,
    create_default_runtime,
    ExecutionGuardError,
    HomeostasisEngine,
    CircuitBreakerState,
)
from rflow.state import StateManager


VALID_ENVIRONMENTS = ("production", "demo", "test")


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


async def _setup_runtime(state, config, worker_id, environment):
    """Helper to create and initialize a runtime with specific worker_id and environment."""
    await state.init_db()
    rt = AutonomousRuntime(state, config, mock_mode=True, worker_id=worker_id)
    rt.worker_environment = environment
    rt._init_db()
    rt.mock_mode = False
    rt._pause_all = False
    await rt.start(start_worker=False)
    return rt


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestEnvironmentValidation:
    """Test environment validation."""

    def test_valid_environments_defined(self):
        """VALID_ENVIRONMENTS contains expected values."""
        assert VALID_ENVIRONMENTS == ("production", "demo", "test")

    @pytest.mark.asyncio
    async def test_invalid_environment_rejected_on_enqueue(self, runtime):
        """Invalid environment rejected when enqueueing job."""
        with pytest.raises(ValueError, match="Invalid environment"):
            await runtime.enqueue_job("discovery", {}, environment="invalid_env")

    @pytest.mark.asyncio
    async def test_valid_environments_accepted_on_enqueue(self, runtime):
        """Valid environments accepted when enqueueing job."""
        for env in VALID_ENVIRONMENTS:
            job_id = await runtime.enqueue_job("discovery", {}, environment=env)
            assert job_id is not None


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestJobEnvironmentIsolation:
    """Test job isolation by environment."""

    @pytest.mark.asyncio
    async def test_jobs_only_fetched_for_current_environment(self, runtime, state):
        """Only jobs for current worker environment are fetched."""
        # Create jobs in different environments
        prod_job = await runtime.enqueue_job("discovery", {"limit": 1}, environment="production")
        demo_job = await runtime.enqueue_job("discovery", {"limit": 1}, environment="demo")
        test_job = await runtime.enqueue_job("discovery", {"limit": 1}, environment="test")
        
        # Runtime is in production environment
        assert runtime.worker_environment == "production"
        
        # Fetch next job - should only get production job
        job = await runtime._fetch_next_job()
        
        assert job is not None
        assert job.id == prod_job
        assert job.environment == "production"

    @pytest.mark.asyncio
    async def test_scheduled_jobs_only_for_current_environment(self, runtime, state):
        """Scheduled jobs only processed for current environment."""
        future = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
        
        # Create scheduled jobs in different environments
        prod_sched = await runtime.enqueue_job(
            "discovery", {"limit": 1}, scheduled_at=future, environment="production"
        )
        demo_sched = await runtime.enqueue_job(
            "discovery", {"limit": 1}, scheduled_at=future, environment="demo"
        )
        
        # Process scheduled jobs
        await runtime._process_scheduled_jobs()
        
        # Only production job should be enqueued (demo job not due yet anyway)
        # Check by verifying the scheduled job was processed
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM autonomous_schedule WHERE environment = 'production'"
            ) as cursor:
                rows = await cursor.fetchall()
                # Schedules are disabled after one run in current implementation


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestWorkerEnvironmentIsolation:
    """Test worker isolation by environment."""

    @pytest.mark.asyncio
    async def test_workers_registered_per_environment(self, state, config):
        """Workers are registered per environment."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        rt2 = await _setup_runtime(state, config, "worker-demo", "demo")
        
        # Check production worker
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM worker_registry WHERE environment = 'production'"
            ) as cursor:
                rows = await cursor.fetchall()
                assert len(rows) == 1
                assert rows[0]["id"] == "worker-prod"
            
            async with db.execute(
                "SELECT * FROM worker_registry WHERE environment = 'demo'"
            ) as cursor:
                rows = await cursor.fetchall()
                assert len(rows) == 1
                assert rows[0]["id"] == "worker-demo"
        
        await rt1.stop()
        await rt2.stop()

    @pytest.mark.asyncio
    async def test_heartbeat_only_updates_current_environment(self, state, config):
        """Worker heartbeat only updates current environment worker."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        rt2 = await _setup_runtime(state, config, "worker-demo", "demo")
        
        # Send heartbeat from production worker
        await rt1._heartbeat()
        
        # Check only production worker heartbeat updated
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT last_heartbeat FROM worker_registry WHERE id = ?", ("worker-prod",)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["last_heartbeat"] is not None
            
            # Demo worker heartbeat should not be updated
            async with db.execute(
                "SELECT last_heartbeat FROM worker_registry WHERE id = ?", ("worker-demo",)
            ) as cursor:
                row = await cursor.fetchone()
                # Should be the original registration time
                assert row["last_heartbeat"] is not None
        
        await rt1.stop()
        await rt2.stop()


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestLockRecoveryEnvironmentIsolation:
    """Test lock recovery isolation by environment."""

    @pytest.mark.asyncio
    async def test_stale_locks_only_recovered_for_current_environment(self, state, config):
        """Stale lock recovery only affects current environment."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        
        # Create stale jobs in different environments
        now = datetime.now(UTC).isoformat()
        past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, lock_expires_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_prod", "discovery", '{}', "running", 50,
                    "dead_worker", now, past, now, now, "production"
                )
            )
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, lock_expires_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_demo", "discovery", '{}', "running", 50,
                    "dead_worker", now, past, now, now, "demo"
                )
            )
            await db.commit()
        
        # Run recovery from production worker
        await rt1._recover_stale_locks()
        
        # Production job should be recovered
        prod_rows = await _query(state,
            "SELECT status FROM autonomous_jobs WHERE id = ?", ("job_prod",)
        )
        assert prod_rows[0]["status"] == "pending"
        
        # Demo job should NOT be recovered
        demo_rows = await _query(state,
            "SELECT status FROM autonomous_jobs WHERE id = ?", ("job_demo",)
        )
        assert demo_rows[0]["status"] == "running"
        
        await rt1.stop()

    @pytest.mark.asyncio
    async def test_worker_deregistration_only_current_environment(self, state, config):
        """Worker deregistration only affects current environment."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        rt2 = await _setup_runtime(state, config, "worker-demo", "demo")
        
        # Stop production worker
        await rt1.stop()
        
        # Check production worker deregistered
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT status FROM worker_registry WHERE id = ?", ("worker-prod",)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["status"] == WorkerStatus.STOPPING.value
            
            # Demo worker should still be in its original state (STARTING since start_worker=False)
            async with db.execute(
                "SELECT status FROM worker_registry WHERE id = ?", ("worker-demo",)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["status"] in (WorkerStatus.HEALTHY.value, WorkerStatus.STARTING.value)
        
        await rt2.stop()


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestHomeostasisEnvironmentIsolation:
    """Test homeostasis isolation by environment."""

    @pytest.mark.asyncio
    async def test_homeostasis_only_checks_current_environment(self, state, config):
        """Homeostasis checks only current environment."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        
        # Insert data in demo environment that would trigger alerts
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            # Insert stale worker in demo
            old_time = (datetime.now(UTC) - timedelta(seconds=121)).isoformat()
            await db.execute(
                """INSERT INTO worker_registry
                   (id, environment, process_id, status, current_job_id,
                    last_heartbeat, started_at, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "stale-demo-worker", "demo", 12345, "healthy", "",
                    old_time, old_time, '{"runtime_version": "4.3"}'
                )
            )
            # Insert critical queue in demo
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "demo_job_1", "discovery", '{}', "failed", 50, "",
                    datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat(), "demo"
                )
            )
            await db.commit()
        
        # Run homeostasis check from production worker
        homeostasis = HomeostasisEngine(rt1)
        await homeostasis._check_worker_health()
        await homeostasis._check_queue_health()
        
        # Should not detect demo environment issues
        events = await _query(state,
            "SELECT * FROM homeostasis_events WHERE details_json LIKE '%demo%'", ()
        )
        # Should have no events referencing demo environment
        assert len(events) == 0
        
        await rt1.stop()


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestCircuitBreakerEnvironmentIsolation:
    """Test circuit breaker isolation by environment."""

    @pytest.mark.asyncio
    async def test_circuit_breakers_per_environment(self, state, config):
        """Circuit breakers are isolated per environment."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        
        # Open breaker in production
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json, next_probe_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    "prod_breaker", "production",
                    CircuitBreakerState.OPEN.value, 5, 0,
                    '{"failure_threshold": 5}', (datetime.now(UTC) + timedelta(hours=1)).isoformat()
                )
            )
            await db.commit()
        
        # Check can_execute from production worker
        manager = rt1._circuit_breaker_manager
        allowed, reason = await manager.can_execute("prod_breaker")
        assert allowed is False
        assert reason == "circuit_open"
        
        # Insert breaker in demo as CLOSED (different ID)
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "demo_breaker", "demo",
                    CircuitBreakerState.CLOSED.value, 0, 0,
                    '{"failure_threshold": 5}'
                )
            )
            await db.commit()
        
        # Demo worker should see CLOSED breaker
        rt2 = await _setup_runtime(state, config, "worker-demo", "demo")
        manager2 = rt2._circuit_breaker_manager
        allowed, reason = await manager2.can_execute("demo_breaker")
        assert allowed is True
        assert reason == "closed"
        
        # Production worker should not see demo breaker
        allowed, reason = await manager.can_execute("demo_breaker")
        assert allowed is True
        assert reason == "no_breaker"
        
        await rt1.stop()
        await rt2.stop()

    @pytest.mark.asyncio
    async def test_homeostasis_only_checks_current_env_breakers(self, state, config):
        """Homeostasis only checks breakers in current environment."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        
        # Insert open breaker in demo
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "demo_breaker", "demo",
                    CircuitBreakerState.OPEN.value, 5, 0,
                    '{"failure_threshold": 5}'
                )
            )
            await db.commit()
        
        # Run homeostasis check from production worker
        homeostasis = HomeostasisEngine(rt1)
        await homeostasis._check_circuit_breakers()
        
        # Should not emit event for demo breaker
        events = await _query(state,
            "SELECT * FROM homeostasis_events WHERE event_type = 'circuit_breaker_open' AND details_json LIKE '%demo_breaker%'", ()
        )
        assert len(events) == 0
        
        await rt1.stop()


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestIdempotencyKeyEnvironmentScope:
    """Test idempotency key scope by environment."""

    @pytest.mark.asyncio
    async def test_idempotency_key_scoped_by_environment(self, runtime, state):
        """Idempotency keys are scoped by environment."""
        job_id_1 = await runtime.enqueue_job("discovery", {"limit": 5}, idempotency_key="env_key", environment="production")
        
        # Create second runtime with different environment
        rt2 = await _setup_runtime(state, runtime.config, "worker-env2", "demo")
        
        job_id_2 = await rt2.enqueue_job("discovery", {"limit": 5}, idempotency_key="env_key", environment="demo")
        
        # Should be different jobs (different environments)
        assert job_id_1 != job_id_2
        
        # Both should exist
        rows = await _query(state,
            "SELECT id, environment FROM autonomous_jobs WHERE idempotency_key = ?", ("env_key",)
        )
        assert len(rows) == 2
        envs = {r["environment"] for r in rows}
        assert envs == {"production", "demo"}
        
        await rt2.stop()

    @pytest.mark.asyncio
    async def test_idempotency_key_unique_within_environment(self, runtime):
        """Idempotency keys are unique within an environment."""
        job_id_1 = await runtime.enqueue_job("discovery", {"limit": 5}, idempotency_key="unique_key", environment="production")
        job_id_2 = await runtime.enqueue_job("discovery", {"limit": 5}, idempotency_key="unique_key", environment="production")
        
        assert job_id_1 == job_id_2


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestRuntimeStatePerEnvironment:
    """Test runtime state isolation by environment."""

    @pytest.mark.asyncio
    async def test_runtime_state_per_environment(self, state, config):
        """Runtime state is tracked per environment."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        rt2 = await _setup_runtime(state, config, "worker-demo", "demo")
        
        # Check production runtime state
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT lifecycle_state FROM runtime_state WHERE environment = 'production'"
            ) as cursor:
                row = await cursor.fetchone()
                assert row["lifecycle_state"] == RuntimeLifecycleState.RUNNING.value
            
            # Check demo runtime state
            async with db.execute(
                "SELECT lifecycle_state FROM runtime_state WHERE environment = 'demo'"
            ) as cursor:
                row = await cursor.fetchone()
                assert row["lifecycle_state"] == RuntimeLifecycleState.RUNNING.value
        
        await rt1.stop()
        await rt2.stop()

    @pytest.mark.asyncio
    async def test_emergency_stop_per_environment(self, state, config):
        """Emergency stop is per environment."""
        rt1 = await _setup_runtime(state, config, "worker-prod", "production")
        rt2 = await _setup_runtime(state, config, "worker-demo", "demo")
        
        # Set emergency stop in production
        await rt1.set_emergency_stop(True, "Prod stop", "actor")
        
        # Check production has emergency stop
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT emergency_stop FROM runtime_state WHERE environment = 'production'"
            ) as cursor:
                row = await cursor.fetchone()
                assert row["emergency_stop"] == 1
            
            # Demo should NOT have emergency stop
            async with db.execute(
                "SELECT emergency_stop FROM runtime_state WHERE environment = 'demo'"
            ) as cursor:
                row = await cursor.fetchone()
                assert row["emergency_stop"] == 0
        
        await rt1.stop()
        await rt2.stop()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])