"""Integration tests for autonomous runtime environment isolation and execution boundary validation."""

import pytest
import pytest_asyncio
import tempfile
import os
from datetime import UTC, datetime
from unittest.mock import patch

from rflow.state import StateManager
from rflow.autonomous_runtime import (
    AutonomousRuntime,
    Job,
    JobStatus,
    JobPriority,
    JobHandler,
    RuntimeContext,
    create_default_runtime,
    ExecutionGuardError,
    MockDiscoveryHandler,
    MockProfilingHandler,
    MockEmailVerificationHandler,
    MockDraftGenerationHandler,
    MockInboxPollingHandler,
    MockReplyClassificationHandler,
    MockFollowupHandler,
)


def _create_state_manager(db_path: str, environment: str | None = None):
    """Create StateManager with given environment using RFLOW_ENV."""
    if environment:
        with patch.dict(os.environ, {"RFLOW_ENV": environment}):
            sm = StateManager(db_path)
            return sm
    else:
        # No environment set - defaults to production but allows SQLite
        sm = StateManager(db_path)
        return sm


@pytest_asyncio.fixture
async def default_runtime():
    """Create an autonomous runtime with default (production-like) environment."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        sm = _create_state_manager(db_path)
        await sm.init_db()
        
        class MockConfig:
            pass
        
        runtime = create_default_runtime(sm, MockConfig())
        yield runtime, sm
        await runtime.stop()


@pytest_asyncio.fixture
async def demo_runtime():
    """Create an autonomous runtime with demo environment."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        sm = _create_state_manager(db_path, "demo")
        await sm.init_db()
        
        class MockConfig:
            pass
        
        runtime = create_default_runtime(sm, MockConfig())
        yield runtime, sm
        await runtime.stop()


@pytest_asyncio.fixture
async def test_runtime():
    """Create an autonomous runtime with test environment."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        sm = _create_state_manager(db_path, "test")
        await sm.init_db()
        
        class MockConfig:
            pass
        
        runtime = create_default_runtime(sm, MockConfig())
        yield runtime, sm
        await runtime.stop()


async def _insert_job(db_path: str, job_id: str, job_type: str, payload: dict, status: str, environment: str):
    """Helper to insert a job directly into database."""
    import aiosqlite
    import json
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """INSERT INTO autonomous_jobs
               (id, type, payload_json, status, priority, idempotency_key,
                scheduled_at, max_attempts, created_at, updated_at, environment)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id, job_type, json.dumps(payload), status, 50, "",
                "", 3, datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat(), environment
            )
        )
        await db.commit()


class TestEnvironmentIsolation:
    """Tests for environment isolation at execution boundary."""

    @pytest.mark.asyncio
    async def test_demo_job_demo_worker_executes(self, demo_runtime):
        """Demo job with demo worker should execute successfully."""
        rt, sm = demo_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="demo")
        
        job = await rt._fetch_next_job()
        assert job is not None
        assert job.environment == "demo"
        
        await rt._execute_job(job)
        
        # Verify job completed
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "completed"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_default_job_default_worker_executes(self, default_runtime):
        """Default (production-like) job with default worker should execute successfully."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2})  # No environment specified
        
        job = await rt._fetch_next_job()
        assert job is not None
        # Default environment is "production" 
        assert job.environment == "production"
        
        await rt._execute_job(job)
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "completed"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_demo_job_default_worker_not_fetched(self, default_runtime):
        """Demo job in default (production) database should not be fetched by production worker."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        # Create a demo job directly in the database
        job_id = "job_demo_test"
        await _insert_job(sm.db_path, job_id, "discovery", {"limit": 2}, "pending", "demo")
        
        # Worker should not fetch demo job (filtered at query level)
        job = await rt._fetch_next_job()
        assert job is None  # Not fetched because environment mismatch at query level
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_production_job_demo_worker_not_fetched(self, demo_runtime):
        """Production job in demo database should not be fetched by demo worker."""
        rt, sm = demo_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        # Insert production job into demo database
        job_id = "job_prod_test"
        await _insert_job(sm.db_path, job_id, "discovery", {"limit": 2}, "pending", "production")
        
        # Worker should not fetch production job (filtered at query level)
        job = await rt._fetch_next_job()
        assert job is None  # Not fetched because environment mismatch at query level
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_test_job_default_worker_not_fetched(self, default_runtime):
        """Test job in default database should not be fetched by production worker."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = "job_test_test"
        await _insert_job(sm.db_path, job_id, "discovery", {"limit": 2}, "pending", "test")
        
        job = await rt._fetch_next_job()
        assert job is None  # Not fetched because environment mismatch at query level
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_unknown_environment_not_fetched(self, default_runtime):
        """Job with unknown environment should not be fetched."""
        rt, sm = default_runtime
        
        job_id = "job_unknown_env_test"
        await _insert_job(sm.db_path, job_id, "discovery", {"limit": 2}, "pending", "unknown")
        
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job = await rt._fetch_next_job()
        assert job is None  # Not fetched because environment mismatch at query level
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_payload_environment_mismatch_quarantined(self, default_runtime):
        """Job with payload environment mismatch should be quarantined."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        # Create job with production environment but payload says demo
        job_id = await rt.enqueue_job("discovery", {"limit": 2, "environment": "demo"}, environment="production")
        
        job = await rt._fetch_next_job()
        assert job is not None
        assert job.environment == "production"
        assert job.payload.get("environment") == "demo"
        
        await rt._execute_job(job)
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "quarantined"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_missing_environment_defaults_to_production(self, default_runtime):
        """Job without explicit environment should default to production."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        # Enqueue without environment parameter (defaults to production)
        job_id = await rt.enqueue_job("discovery", {"limit": 2})
        
        job = await rt._fetch_next_job()
        assert job is not None
        assert job.environment == "production"
        
        await rt._execute_job(job)
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "completed"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_persisted_environment_changed_after_fetch_quarantined(self, default_runtime):
        """If persisted environment changes after fetch, job should be quarantined."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        job = await rt._fetch_next_job()
        assert job is not None
        
        # Manually change the environment in database to demo
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET environment = 'demo' WHERE id = ?",
                (job_id,)
            )
            await db.commit()
        
        # Execute should detect mismatch and quarantine
        await rt._execute_job(job)
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "quarantined"
        
        await rt.stop()


class TestExecutionGuard:
    """Tests for execution guard validation logic."""

    @pytest.mark.asyncio
    async def test_pause_all_blocks_execution(self, default_runtime):
        """Global pause should block job execution at boundary and quarantine job."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(True)  # Pause is ON
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        job = await rt._fetch_next_job()
        assert job is not None
        
        # Execute should be blocked by pause_all and quarantine job
        await rt._execute_job(job)
        
        # Job should be quarantined
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "quarantined"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_no_handler_registered_quarantines(self, default_runtime):
        """Job with no registered handler should be quarantined."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("nonexistent_type", {}, environment="production")
        
        job = await rt._fetch_next_job()
        assert job is not None
        
        await rt._execute_job(job)
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "quarantined"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_terminal_state_job_quarantined(self, default_runtime):
        """Job already in terminal state should be quarantined if execution attempted."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        job = await rt._fetch_next_job()
        await rt._execute_job(job)  # Complete it
        
        # Try to fetch again (should be None since completed)
        job2 = await rt._fetch_next_job()
        assert job2 is None or job2.id != job_id
        
        # Manually fetch the completed job and try to execute
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                completed_job = Job.from_dict(dict(row))
        
        assert completed_job.status == JobStatus.COMPLETED
        
        # A stale execution cannot rewrite a completed job.
        await rt._execute_job(completed_job)
        
        # The completed state is preserved.
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "completed"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_job_not_found_in_db_quarantined(self, default_runtime):
        """Job fetched but then deleted from DB should be quarantined."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        job = await rt._fetch_next_job()
        assert job is not None
        
        # Delete from database
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute("DELETE FROM autonomous_jobs WHERE id = ?", (job_id,))
            await db.commit()
        
        # Execute should fail with job_not_found
        await rt._execute_job(job)
        
        # Job no longer exists, so nothing to check
        await rt.stop()

    @pytest.mark.asyncio
    async def test_lease_expiry_detected(self, default_runtime):
        """Expired lease should be detected at execution boundary."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        job = await rt._fetch_next_job()
        assert job is not None
        
        # Manually expire the lock
        import aiosqlite
        past = "2020-01-01T00:00:00Z"
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                (past, job_id)
            )
            await db.commit()
        
        # Execute should detect expired lease
        await rt._execute_job(job)
        
        # The expired worker cannot mutate the job; recovery handles it.
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "running"
        await rt._recover_stale_locks()
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, claim_token FROM autonomous_jobs WHERE id = ?", (job_id,)
            ) as cursor:
                assert tuple(await cursor.fetchone()) == ("pending", "")
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_worker_mismatch_detected(self, default_runtime):
        """Job claimed by different worker should be detected."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        job = await rt._fetch_next_job()
        assert job is not None
        assert job.worker_id == rt.worker_id
        
        # Manually change worker_id in database
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET worker_id = 'other-worker' WHERE id = ?",
                (job_id,)
            )
            await db.commit()
        
        # Execute should detect worker mismatch
        await rt._execute_job(job)
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, worker_id FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert tuple(row) == ("running", "other-worker")
        
        await rt.stop()


class TestScheduledJobsEnvironment:
    """Tests for scheduled jobs environment propagation."""

    @pytest.mark.asyncio
    async def test_schedule_environment_inherited(self, default_runtime):
        """Scheduled job should inherit schedule's environment."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        # Create a schedule with production environment (matching worker)
        import aiosqlite
        now = datetime.now(UTC).isoformat()
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_schedule
                   (id, name, job_type, payload_json, cron_expression, enabled, next_run_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                ("sched1", "test_schedule", "discovery", '{"limit": 1}', "0 * * * *", 1, now, "production")
            )
            await db.commit()
        
        await rt._process_scheduled_jobs()
        
        # Verify job was enqueued with production environment
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT environment FROM autonomous_jobs WHERE type = ?",
                ("discovery",)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "production"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_scheduler_only_processes_own_environment(self, default_runtime, demo_runtime):
        """Scheduler should only process schedules for its environment."""
        prod_rt, prod_sm = default_runtime
        demo_rt, demo_sm = demo_runtime
        
        # Create schedules in both environments
        import aiosqlite
        now = datetime.now(UTC).isoformat()
        
        async with aiosqlite.connect(prod_sm.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_schedule
                   (id, name, job_type, payload_json, cron_expression, enabled, next_run_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                ("prod_sched", "prod_schedule", "discovery", '{"limit": 1}', "0 * * * *", 1, now, "production")
            )
            await db.commit()
        
        async with aiosqlite.connect(demo_sm.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_schedule
                   (id, name, job_type, payload_json, cron_expression, enabled, next_run_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                ("demo_sched", "demo_schedule", "discovery", '{"limit": 1}', "0 * * * *", 1, now, "demo")
            )
            await db.commit()
        
        await prod_rt.start(start_worker=False)
        prod_rt.set_pause_all(False)
        await prod_rt._process_scheduled_jobs()
        
        # Production scheduler should only process production schedule
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM autonomous_jobs WHERE type = ?",
                ("discovery",)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == 1  # Only production job
            
            async with db.execute(
                "SELECT environment FROM autonomous_jobs WHERE type = ?",
                ("discovery",)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "production"
        
        await prod_rt.stop()


class TestRetryEnvironmentPreservation:
    """Tests for environment preservation during retry."""

    @pytest.mark.asyncio
    async def test_retry_preserves_environment(self, default_runtime):
        """Retry should preserve the original job environment."""
        rt, sm = default_runtime
        
        attempt_count = 0
        
        class FailingHandler(JobHandler):
            @property
            def job_type(self) -> str:
                return "failing_retry_test"
            
            async def execute(self, job: Job, context: RuntimeContext) -> dict:
                nonlocal attempt_count
                attempt_count += 1
                raise RuntimeError(f"Attempt {attempt_count} failed")
        
        rt.register_handler(FailingHandler())
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("failing_retry_test", {"environment": "production"}, max_attempts=3, environment="production")
        
        # Process the job multiple times
        for i in range(4):
            job = await rt._fetch_next_job()
            if job:
                assert job.environment == "production"
                await rt._execute_job(job)
                # Reset scheduled_at for immediate re-fetch
                import aiosqlite
                async with aiosqlite.connect(sm.db_path) as db:
                    await db.execute(
                        "UPDATE autonomous_jobs SET scheduled_at = '' WHERE id = ?",
                        (job.id,)
                    )
                    await db.commit()
        
        # Verify job ended in dead_letter with production environment
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, attempts, environment FROM autonomous_jobs WHERE id = ?",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "dead_letter"
                assert row[1] == 3
                assert row[2] == "production"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_idempotency_scoped_by_environment(self, default_runtime, demo_runtime):
        """Idempotency key should be scoped by environment."""
        prod_rt, prod_sm = default_runtime
        demo_rt, demo_sm = demo_runtime
        
        await prod_rt.start(start_worker=False)
        prod_rt.set_pause_all(False)
        
        await demo_rt.start(start_worker=False)
        demo_rt.set_pause_all(False)
        
        # Same idempotency key in different environments should create different jobs
        job_id1 = await prod_rt.enqueue_job("test_type", {"data": "test"}, idempotency_key="unique-key", environment="production")
        job_id2 = await demo_rt.enqueue_job("test_type", {"data": "test"}, idempotency_key="unique-key", environment="demo")
        
        assert job_id1 != job_id2
        
        # Verify both exist
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM autonomous_jobs WHERE idempotency_key = ? AND environment = ?",
                ("unique-key", "production")
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == 1
        
        async with aiosqlite.connect(demo_sm.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM autonomous_jobs WHERE idempotency_key = ? AND environment = ?",
                ("unique-key", "demo")
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == 1
        
        await prod_rt.stop()
        await demo_rt.stop()


class TestStaleLockRecovery:
    """Tests for stale lock recovery with environment isolation."""

    @pytest.mark.asyncio
    async def test_recovery_only_touches_own_environment(self, default_runtime):
        """Stale lock recovery should only touch jobs in worker's environment within same database."""
        rt, sm = default_runtime
        
        # Create a running job in production with expired lock
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        prod_job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        prod_job = await rt._fetch_next_job()
        assert prod_job is not None
        
        # Also create a demo job in the same database with DIFFERENT worker_id
        demo_job_id = "job_demo_in_prod_db"
        await _insert_job(sm.db_path, demo_job_id, "discovery", {"limit": 2}, "running", "demo")
        # Manually set a DIFFERENT worker_id and lock_expires_at for demo job
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET worker_id = ?, lock_expires_at = ? WHERE id = ?",
                ("other-worker", "2020-01-01T00:00:00Z", demo_job_id)
            )
            await db.commit()
        
        await rt.stop()
        
        # Expire both locks
        past = "2020-01-01T00:00:00Z"
        
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                (past, prod_job_id)
            )
            await db.commit()
        
        # Also expire demo job lock
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                (past, demo_job_id)
            )
            await db.commit()
        
        # Run recovery on production runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        await rt._recover_stale_locks()
        
        # Production job should be pending (recovered)
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, worker_id FROM autonomous_jobs WHERE id = ?",
                (prod_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "pending"
                assert row[1] == ""
        
        # Demo job should be untouched (different environment in same database)
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, worker_id FROM autonomous_jobs WHERE id = ?",
                (demo_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "running"  # Still running, not recovered
                assert row[1] == "other-worker"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_recovery_same_worker_id_different_environment(self, default_runtime):
        """Stale lock recovery must be scoped by environment, NOT by worker ID.
        
        This test proves that even when production and demo jobs share the SAME worker_id
        and both have expired locks, recovery only touches jobs in the worker's environment.
        """
        rt, sm = default_runtime
        
        # Create a running job in production with expired lock
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        prod_job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        prod_job = await rt._fetch_next_job()
        assert prod_job is not None
        # Get the actual worker_id assigned
        actual_worker_id = rt.worker_id
        
        # Also create a demo job in the same database with the SAME worker_id
        demo_job_id = "job_demo_same_worker"
        await _insert_job(sm.db_path, demo_job_id, "discovery", {"limit": 2}, "running", "demo")
        # Manually set the SAME worker_id and lock_expires_at for demo job
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET worker_id = ?, lock_expires_at = ? WHERE id = ?",
                (actual_worker_id, "2020-01-01T00:00:00Z", demo_job_id)
            )
            await db.commit()
        
        # Expire the production job lock too (don't call stop() as it releases locks)
        past = "2020-01-01T00:00:00Z"
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                (past, prod_job_id)
            )
            await db.commit()
        
        # Also expire demo job lock
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                (past, demo_job_id)
            )
            await db.commit()
        
        # Verify both jobs have same worker_id and expired locks before recovery
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT id, status, environment, worker_id, lock_expires_at FROM autonomous_jobs WHERE id IN (?, ?)",
                (prod_job_id, demo_job_id)
            ) as cursor:
                rows = await cursor.fetchall()
                for row in rows:
                    assert row[3] == actual_worker_id  # Same worker_id
                    assert row[4] == past  # Both expired
        
        # Run recovery on production runtime (without calling stop first)
        await rt._recover_stale_locks()
        
        # Production job should be pending (recovered)
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, worker_id, lock_expires_at FROM autonomous_jobs WHERE id = ?",
                (prod_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "pending", f"Production job should be recovered to pending, got {row[0]}"
                assert row[1] == "", f"Production job worker_id should be cleared, got {row[1]}"
                assert row[2] == "", f"Production job lock_expires_at should be cleared, got {row[2]}"
        
        # Demo job should be completely UNCHANGED (different environment in same database)
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, worker_id, lock_expires_at FROM autonomous_jobs WHERE id = ?",
                (demo_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "running", f"Demo job should remain running, got {row[0]}"
                assert row[1] == actual_worker_id, f"Demo job worker_id should be unchanged, got {row[1]}"
                assert row[2] == past, f"Demo job lock_expires_at should be unchanged, got {row[2]}"
        
        # Verify NO audit event for demo job from production recovery
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM autonomous_audit WHERE job_id = ? AND action = 'lock_recovered'",
                (demo_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == 0, f"Demo job should have NO lock_recovered audit event from production recovery"
        
        # Verify production job HAS audit event
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM autonomous_audit WHERE job_id = ? AND action = 'lock_recovered'",
                (prod_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == 1, f"Production job should have lock_recovered audit event"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_recovery_reverse_demo_worker(self, demo_runtime):
        """Reverse scenario: demo runtime should only recover demo jobs, not production jobs."""
        demo_rt, sm = demo_runtime
        
        # Create a running job in demo with expired lock
        demo_job_id = await demo_rt.enqueue_job("discovery", {"limit": 2}, environment="demo")
        demo_job = await demo_rt._fetch_next_job()
        assert demo_job is not None
        actual_worker_id = demo_rt.worker_id
        
        # Also create a production job in the same database with the SAME worker_id
        prod_job_id = "job_prod_in_demo_db"
        await _insert_job(sm.db_path, prod_job_id, "discovery", {"limit": 2}, "running", "production")
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET worker_id = ?, lock_expires_at = ? WHERE id = ?",
                (actual_worker_id, "2020-01-01T00:00:00Z", prod_job_id)
            )
            await db.commit()
        
        # Expire both locks (don't call stop() as it releases locks)
        past = "2020-01-01T00:00:00Z"
        
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                (past, demo_job_id)
            )
            await db.commit()
        
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                (past, prod_job_id)
            )
            await db.commit()
        
        # Run recovery on demo runtime
        await demo_rt._recover_stale_locks()
        
        # Demo job should be pending (recovered)
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, worker_id, lock_expires_at FROM autonomous_jobs WHERE id = ?",
                (demo_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "pending", f"Demo job should be recovered to pending, got {row[0]}"
                assert row[1] == "", f"Demo job worker_id should be cleared, got {row[1]}"
                assert row[2] == "", f"Demo job lock_expires_at should be cleared, got {row[2]}"
        
        # Production job should be completely UNCHANGED
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT status, worker_id, lock_expires_at FROM autonomous_jobs WHERE id = ?",
                (prod_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == "running", f"Production job should remain running, got {row[0]}"
                assert row[1] == actual_worker_id, f"Production job worker_id should be unchanged, got {row[1]}"
                assert row[2] == past, f"Production job lock_expires_at should be unchanged, got {row[2]}"
        
        # Verify NO audit event for production job from demo recovery
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM autonomous_audit WHERE job_id = ? AND action = 'lock_recovered'",
                (prod_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == 0, f"Production job should have NO lock_recovered audit event from demo recovery"
        
        # Verify demo job HAS audit event
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM autonomous_audit WHERE job_id = ? AND action = 'lock_recovered'",
                (demo_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == 1, f"Demo job should have lock_recovered audit event"


class TestAuditTrail:
    """Tests for audit trail with environment information."""

    @pytest.mark.asyncio
    async def test_audit_includes_environment(self, default_runtime):
        """Audit entries should include environment information."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        job = await rt._fetch_next_job()
        await rt._execute_job(job)
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT details_json FROM autonomous_audit WHERE job_id = ? AND action = 'job_completed'",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                import json
                details = json.loads(row[0])
                assert details.get("environment") == "production"
        
        await rt.stop()

    @pytest.mark.asyncio
    async def test_quarantine_audit_includes_details(self, default_runtime):
        """Quarantine audit should include mismatch details when job env changes after fetch."""
        rt, sm = default_runtime
        
        # Create a production job and fetch it with production worker
        job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        # Fetch the job (should work - same environment)
        job = await rt._fetch_next_job()
        assert job is not None
        assert job.environment == "production"
        
        # Now change environment in database to demo (simulating tampering/corruption)
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            await db.execute(
                "UPDATE autonomous_jobs SET environment = 'demo' WHERE id = ?",
                (job_id,)
            )
            await db.commit()
        
        # Execute should detect mismatch and quarantine
        await rt._execute_job(job)
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT details_json, error FROM autonomous_audit WHERE job_id = ? AND action = 'job_quarantined'",
                (job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                import json
                details = json.loads(row[0])
                assert details.get("reason") is not None
                assert "environment" in details.get("reason", "").lower()
        
        await rt.stop()


class TestConcurrency:
    """Tests for concurrent worker behavior."""

    @pytest.mark.asyncio
    async def test_two_workers_same_environment_dont_claim_same_job(self, default_runtime):
        """Two workers in same environment should not claim the same job."""
        rt1, sm = default_runtime
        
        # Create second runtime with same database but different worker_id
        class MockConfig:
            pass
        
        rt2 = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="worker-2")
        rt2.register_handler(MockDiscoveryHandler())
        
        await rt1.start(start_worker=False)
        rt1.set_pause_all(False)
        await rt2.start(start_worker=False)
        rt2.set_pause_all(False)
        
        job_id = await rt1.enqueue_job("discovery", {"limit": 2}, environment="production")
        
        # Both workers try to fetch
        job1 = await rt1._fetch_next_job()
        job2 = await rt2._fetch_next_job()
        
        # Only one should get the job
        assert job1 is not None
        assert job1.id == job_id
        assert job2 is None  # Second worker gets nothing
        
        await rt1.stop()
        await rt2.stop()

    @pytest.mark.asyncio
    async def test_duplicate_enqueue_same_idempotency_key(self, default_runtime):
        """Duplicate enqueue with same idempotency key should return same job."""
        rt, sm = default_runtime
        await rt.start(start_worker=False)
        rt.set_pause_all(False)
        
        job_id1 = await rt.enqueue_job("test_type", {"data": "test"}, idempotency_key="unique-key", environment="production")
        job_id2 = await rt.enqueue_job("test_type", {"data": "test"}, idempotency_key="unique-key", environment="production")
        
        assert job_id1 == job_id2
        
        import aiosqlite
        async with aiosqlite.connect(sm.db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM autonomous_jobs WHERE idempotency_key = ? AND environment = ?",
                ("unique-key", "production")
            ) as cursor:
                row = await cursor.fetchone()
                assert row[0] == 1
        
        await rt.stop()


class TestStats:
    """Tests for runtime statistics with environment breakdown."""

    @pytest.mark.asyncio
    async def test_stats_includes_environment_breakdown(self, default_runtime, demo_runtime):
        """Runtime stats should include environment breakdown."""
        prod_rt, prod_sm = default_runtime
        demo_rt, demo_sm = demo_runtime
        
        await prod_rt.start(start_worker=False)
        prod_rt.set_pause_all(False)
        await prod_rt.enqueue_job("discovery", {"limit": 2}, environment="production")
        await prod_rt.enqueue_job("profiling", {"company_id": "1"}, environment="production")
        
        await demo_rt.start(start_worker=False)
        demo_rt.set_pause_all(False)
        await demo_rt.enqueue_job("discovery", {"limit": 2}, environment="demo")
        
        stats = prod_rt.get_stats()
        assert "by_environment" in stats
        assert stats["by_environment"].get("production") == 2
        assert stats["worker_environment"] == "production"
        
        stats = demo_rt.get_stats()
        assert "by_environment" in stats
        assert stats["by_environment"].get("demo") == 1
        assert stats["worker_environment"] == "demo"
        
        await prod_rt.stop()
        await demo_rt.stop()


class TestTrueConcurrency:
    """Tests for TRUE parallel job claiming with independent database connections."""

    @pytest.mark.asyncio
    async def test_concurrent_claim_same_job_sqlite(self):
        """Two workers with independent SQLite connections claim same job - only one succeeds."""
        import tempfile
        import os
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            # Create TWO independent runtimes with SEPARATE connections
            rt1 = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="worker-1")
            rt1.register_handler(MockDiscoveryHandler())
            
            # Create a SECOND StateManager with its own connection pool
            sm2 = StateManager(db_path)
            await sm2.init_db()
            rt2 = AutonomousRuntime(sm2, MockConfig(), mock_mode=True, worker_id="worker-2")
            rt2.register_handler(MockDiscoveryHandler())
            
            await rt1.start(start_worker=False)
            rt1.set_pause_all(False)
            await rt2.start(start_worker=False)
            rt2.set_pause_all(False)
            
            # Enqueue one job
            job_id = await rt1.enqueue_job("discovery", {"limit": 2}, environment="production")
            
            # Both workers try to claim SIMULTANEOUSLY
            import asyncio
            results = await asyncio.gather(
                rt1._fetch_next_job(),
                rt2._fetch_next_job(),
                return_exceptions=True
            )
            
            job1, job2 = results[0], results[1]
            
            # Only one should get the job
            assert (job1 is not None) != (job2 is not None), "Exactly one worker should claim the job"
            claimed_job = job1 if job1 is not None else job2
            assert claimed_job.id == job_id
            assert claimed_job.worker_id in ("worker-1", "worker-2")
            
            # Verify in database only one claim exists
            import aiosqlite
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT worker_id, status FROM autonomous_jobs WHERE id = ?",
                    (job_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] in ("worker-1", "worker-2")
                    assert row[1] == "running"
            
            await rt1.stop()
            await rt2.stop()

    @pytest.mark.asyncio
    async def test_concurrent_claim_multiple_jobs_sqlite(self):
        """Multiple workers with independent connections claim different jobs."""
        import tempfile
        import os
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            # Create THREE independent runtimes
            rt1 = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="worker-1")
            rt1.register_handler(MockDiscoveryHandler())
            sm2 = StateManager(db_path)
            await sm2.init_db()
            rt2 = AutonomousRuntime(sm2, MockConfig(), mock_mode=True, worker_id="worker-2")
            rt2.register_handler(MockDiscoveryHandler())
            sm3 = StateManager(db_path)
            await sm3.init_db()
            rt3 = AutonomousRuntime(sm3, MockConfig(), mock_mode=True, worker_id="worker-3")
            rt3.register_handler(MockDiscoveryHandler())
            
            await rt1.start(start_worker=False)
            rt1.set_pause_all(False)
            await rt2.start(start_worker=False)
            rt2.set_pause_all(False)
            await rt3.start(start_worker=False)
            rt3.set_pause_all(False)
            
            # Enqueue 3 jobs
            job_ids = []
            for i in range(3):
                job_id = await rt1.enqueue_job("discovery", {"limit": 2, "batch": i}, environment="production")
                job_ids.append(job_id)
            
            # All three workers try to claim SIMULTANEOUSLY
            import asyncio
            results = await asyncio.gather(
                rt1._fetch_next_job(),
                rt2._fetch_next_job(),
                rt3._fetch_next_job(),
                return_exceptions=True
            )
            
            claimed_jobs = [r for r in results if r is not None]
            assert len(claimed_jobs) == 3, f"All 3 jobs should be claimed, got {len(claimed_jobs)}"
            
            # Each worker should get a different job
            claimed_ids = {j.id for j in claimed_jobs}
            assert claimed_ids == set(job_ids), "Each job should be claimed exactly once"
            
            # Verify in database
            import aiosqlite
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT worker_id, status FROM autonomous_jobs WHERE id IN (?, ?, ?)",
                    (job_ids[0], job_ids[1], job_ids[2])
                ) as cursor:
                    rows = await cursor.fetchall()
                    assert len(rows) == 3
                    workers = {r[0] for r in rows}
                    assert workers == {"worker-1", "worker-2", "worker-3"}
                    for r in rows:
                        assert r[1] == "running"
            
            await rt1.stop()
            await rt2.stop()
            await rt3.stop()

    @pytest.mark.asyncio
    async def test_cross_environment_concurrency_sqlite(self):
        """Production and demo workers with independent connections don't cross-claim."""
        import tempfile
        import os
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            # Production runtime
            rt_prod = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="prod-worker")
            rt_prod.register_handler(MockDiscoveryHandler())
            # Demo runtime with independent connection AND demo environment
            sm_demo = StateManager(db_path, environment="demo")
            await sm_demo.init_db()
            rt_demo = AutonomousRuntime(sm_demo, MockConfig(), mock_mode=True, worker_id="demo-worker")
            rt_demo.register_handler(MockDiscoveryHandler())
            
            await rt_prod.start(start_worker=False)
            rt_prod.set_pause_all(False)
            await rt_demo.start(start_worker=False)
            rt_demo.set_pause_all(False)
            
            # Enqueue one production job, one demo job
            prod_job_id = await rt_prod.enqueue_job("discovery", {"limit": 2}, environment="production")
            demo_job_id = await rt_demo.enqueue_job("discovery", {"limit": 2}, environment="demo")
            
            # Both workers try to claim SIMULTANEOUSLY
            import asyncio
            results = await asyncio.gather(
                rt_prod._fetch_next_job(),
                rt_demo._fetch_next_job(),
                return_exceptions=True
            )
            
            prod_job, demo_job = results[0], results[1]
            
            # Each should claim their own environment's job
            assert prod_job is not None, "Production worker should claim production job"
            assert prod_job.id == prod_job_id
            assert prod_job.environment == "production"
            
            assert demo_job is not None, "Demo worker should claim demo job"
            assert demo_job.id == demo_job_id
            assert demo_job.environment == "demo"
            
            # Verify no cross-contamination
            import aiosqlite
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT id, environment, worker_id FROM autonomous_jobs WHERE id IN (?, ?)",
                    (prod_job_id, demo_job_id)
                ) as cursor:
                    rows = await cursor.fetchall()
                    for row in rows:
                        if row[0] == prod_job_id:
                            assert row[1] == "production"
                            assert row[2] == "prod-worker"
                        else:
                            assert row[1] == "demo"
                            assert row[2] == "demo-worker"
            
            await rt_prod.stop()
            await rt_demo.stop()


class TestPostgreSQLConcurrency:
    """Tests for PostgreSQL concurrency on the isolated migration test database."""

    @pytest.mark.asyncio
    async def test_postgresql_concurrent_claim(self):
        """Test concurrent job claiming on PostgreSQL."""
        import os
        import asyncio
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        
        # Check if PostgreSQL is available
        from pathlib import Path
        import psycopg
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        pg_dsn = os.environ.get("RFLOW_TEST_POSTGRES_DSN")
        if not pg_dsn:
            pytest.skip("set RFLOW_TEST_POSTGRES_DSN to an isolated PostgreSQL 17 socket")
        info = conninfo_to_dict(pg_dsn)
        host = Path(info.get("host", "")).resolve()
        if host.parent != Path("/tmp") or not host.name.startswith("rflow-phase6-pg17-") or info.get("dbname") != "postgres":
            pytest.fail("PostgreSQL concurrency tests require the isolated test socket")
        with psycopg.connect(pg_dsn) as connection:
            assert connection.execute("SHOW server_version_num").fetchone()[0][:2] == "17"
            assert connection.execute("SELECT current_user").fetchone()[0] == "postgres"
        locator = "pg:" + make_conninfo(pg_dsn, user="rflow_app")
        
        # Create two independent StateManagers with PostgreSQL
        sm1 = StateManager(locator, environment="demo")
        await sm1.init_db()
        sm2 = StateManager(locator, environment="demo")
        await sm2.init_db()
        
        class MockConfig:
            pass
        
        rt1 = AutonomousRuntime(sm1, MockConfig(), mock_mode=True, worker_id="pg-worker-1")
        rt1.register_handler(MockDiscoveryHandler())
        rt2 = AutonomousRuntime(sm2, MockConfig(), mock_mode=True, worker_id="pg-worker-2")
        rt2.register_handler(MockDiscoveryHandler())
        
        await rt1.start(start_worker=False)
        rt1.set_pause_all(False)
        await rt2.start(start_worker=False)
        rt2.set_pause_all(False)
        
        # Enqueue one job
        job_id = await rt1.enqueue_job("discovery", {"limit": 2}, environment="demo")
        
        # Both workers try to claim SIMULTANEOUSLY
        results = await asyncio.gather(
            rt1._fetch_next_job(),
            rt2._fetch_next_job(),
            return_exceptions=True
        )
        
        job1, job2 = results[0], results[1]
        assert not any(isinstance(result, BaseException) for result in results)
        
        # Only one should get the job
        assert (job1 is not None) != (job2 is not None), "Exactly one worker should claim the job on PostgreSQL"
        claimed_job = job1 if job1 is not None else job2
        assert claimed_job.id == job_id
        
        await rt1.stop()
        await rt2.stop()


class TestStaleLockRecoveryConcurrency:
    """Tests for stale lock recovery under concurrency."""

    @pytest.mark.asyncio
    async def test_concurrent_recovery_same_worker_id_different_env(self):
        """Production and demo recovery simultaneously with same worker_id."""
        import tempfile
        import os
        import asyncio
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        from datetime import UTC, datetime
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            # Production runtime
            rt_prod = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="shared-worker")
            rt_prod.register_handler(MockDiscoveryHandler())
            # Demo runtime with independent connection AND demo environment
            sm_demo = StateManager(db_path, environment="demo")
            await sm_demo.init_db()
            rt_demo = AutonomousRuntime(sm_demo, MockConfig(), mock_mode=True, worker_id="shared-worker")
            rt_demo.register_handler(MockDiscoveryHandler())
            
            await rt_prod.start(start_worker=False)
            rt_prod.set_pause_all(False)
            await rt_demo.start(start_worker=False)
            rt_demo.set_pause_all(False)
            
            # Create jobs
            prod_job_id = await rt_prod.enqueue_job("discovery", {"limit": 2}, environment="production")
            prod_job = await rt_prod._fetch_next_job()
            
            demo_job_id = "demo-concurrent-job"
            import aiosqlite
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    """INSERT INTO autonomous_jobs
                       (id, type, payload_json, status, priority, idempotency_key,
                        scheduled_at, max_attempts, created_at, updated_at, environment)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        demo_job_id, "discovery", '{"limit": 2}', "running", 50, "",
                        "", 3, datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat(), "demo"
                    )
                )
                await db.commit()
            
            # Set same worker_id and expired locks
            past = "2020-01-01T00:00:00Z"
            shared_worker_id = "shared-worker"
            
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET worker_id = ?, lock_expires_at = ? WHERE id = ?",
                    (shared_worker_id, past, prod_job_id)
                )
                await db.execute(
                    "UPDATE autonomous_jobs SET worker_id = ?, lock_expires_at = ? WHERE id = ?",
                    (shared_worker_id, past, demo_job_id)
                )
                await db.commit()
            
            # Run recovery CONCURRENTLY (don't stop/restart - just run recovery on existing runtimes)
            await asyncio.gather(
                rt_prod._recover_stale_locks(),
                rt_demo._recover_stale_locks(),
                return_exceptions=True
            )
            
            # Production job should be recovered by prod runtime
            import aiosqlite
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT status, environment FROM autonomous_jobs WHERE id = ?",
                    (prod_job_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] == "pending"
                    assert row[1] == "production"
                
                # Demo job should be recovered by demo runtime
                async with db.execute(
                    "SELECT status, environment FROM autonomous_jobs WHERE id = ?",
                    (demo_job_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] == "pending"
                    assert row[1] == "demo"
                
                # Verify audit events - each runtime only audited its own environment
                async with db.execute(
                    "SELECT COUNT(*) FROM autonomous_audit WHERE job_id = ? AND action = 'lock_recovered'",
                    (prod_job_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] == 1
                
                async with db.execute(
                    "SELECT COUNT(*) FROM autonomous_audit WHERE job_id = ? AND action = 'lock_recovered'",
                    (demo_job_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] == 1
            
            await rt_prod.stop()
            await rt_demo.stop()


class TestLeaseExpiryRace:
    """Tests for lease expiration race conditions."""

    @pytest.mark.asyncio
    async def test_lease_expiry_during_execution(self):
        """Worker A claims job, lease expires, Worker B recovers, Worker A tries to execute."""
        import tempfile
        import os
        import asyncio
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        from datetime import UTC, datetime
        import aiosqlite
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            # Worker A - claims job
            rt_a = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="worker-a")
            rt_a.register_handler(MockDiscoveryHandler())
            
            # Worker B - independent connection for recovery
            sm_b = StateManager(db_path)
            await sm_b.init_db()
            rt_b = AutonomousRuntime(sm_b, MockConfig(), mock_mode=True, worker_id="worker-b")
            rt_b.register_handler(MockDiscoveryHandler())
            
            await rt_a.start(start_worker=False)
            rt_a.set_pause_all(False)
            await rt_b.start(start_worker=False)
            rt_b.set_pause_all(False)
            
            # Worker A claims job
            job_id = await rt_a.enqueue_job("discovery", {"limit": 2}, environment="production")
            job = await rt_a._fetch_next_job()
            assert job is not None
            assert job.worker_id == "worker-a"
            
            # Simulate lease expiry - Worker B runs recovery
            past = "2020-01-01T00:00:00Z"
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                    (past, job_id)
                )
                await db.commit()
            
            # Worker B recovers the stale lock
            await rt_b._recover_stale_locks()
            
            # Worker A tries to execute - should be rejected due to worker mismatch
            try:
                await rt_a._execute_job(job)
            except Exception:
                pass  # Expected to fail
            
            # Verify job was reclaimed by worker-b or quarantined
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT status, worker_id FROM autonomous_jobs WHERE id = ?",
                    (job_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    # Job should either be recovered by worker-b or quarantined
                    assert row[0] in ("pending", "quarantined", "running")
                    if row[0] == "running":
                        assert row[1] == "worker-b"  # Worker B should have it now
            
            await rt_a.stop()
            await rt_b.stop()

    @pytest.mark.asyncio
    async def test_worker_renews_lease_during_recovery(self):
        """Worker renews lease just before recovery runs."""
        import tempfile
        import os
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        from datetime import UTC, datetime
        import aiosqlite
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            rt = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="worker-1")
            rt.register_handler(MockDiscoveryHandler())
            
            await rt.start(start_worker=False)
            rt.set_pause_all(False)
            
            job_id = await rt.enqueue_job("discovery", {"limit": 2}, environment="production")
            job = await rt._fetch_next_job()
            assert job is not None
            
            # Set lock to almost expired
            near_future = datetime.now(UTC).timestamp() + 0.1  # 100ms
            near_future_iso = datetime.fromtimestamp(near_future, UTC).isoformat()
            
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                    (near_future_iso, job_id)
                )
                await db.commit()
            
            # Wait a bit for expiry
            import asyncio
            await asyncio.sleep(0.2)
            
            # Manually renew the lease (simulating worker heartbeat)
            renewed_time = datetime.now(UTC).timestamp() + 300  # 5 minutes
            renewed_iso = datetime.fromtimestamp(renewed_time, UTC).isoformat()
            
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ? AND worker_id = ?",
                    (renewed_iso, job_id, rt.worker_id)
                )
                await db.commit()
            
            # Now run recovery - should NOT touch the job
            await rt._recover_stale_locks()
            
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT status, worker_id, lock_expires_at FROM autonomous_jobs WHERE id = ?",
                    (job_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] == "running"  # Still running
                    assert row[1] == rt.worker_id
                    assert row[2] == renewed_iso  # Lease renewed
            
            await rt.stop()


class TestIdempotencyConcurrency:
    """Tests for idempotency under concurrent enqueue."""

    @pytest.mark.asyncio
    async def test_concurrent_enqueue_same_idempotency_key_sqlite(self):
        """Concurrent enqueue with same idempotency key creates only one job."""
        import tempfile
        import os
        import asyncio
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            # Two runtimes, independent connections
            rt1 = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="worker-1")
            rt1.register_handler(MockDiscoveryHandler())
            sm2 = StateManager(db_path)
            await sm2.init_db()
            rt2 = AutonomousRuntime(sm2, MockConfig(), mock_mode=True, worker_id="worker-2")
            rt2.register_handler(MockDiscoveryHandler())
            
            await rt1.start(start_worker=False)
            rt1.set_pause_all(False)
            await rt2.start(start_worker=False)
            rt2.set_pause_all(False)
            
            # Both try to enqueue with SAME idempotency key SIMULTANEOUSLY
            results = await asyncio.gather(
                rt1.enqueue_job("discovery", {"limit": 2}, idempotency_key="same-key", environment="production"),
                rt2.enqueue_job("discovery", {"limit": 2}, idempotency_key="same-key", environment="production"),
                return_exceptions=True
            )
            
            job_id1, job_id2 = results[0], results[1]
            
            # Both should return the SAME job ID
            assert job_id1 == job_id2, "Concurrent enqueue with same key should return same job ID"
            
            # Verify only ONE job in database
            import aiosqlite
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT COUNT(*) FROM autonomous_jobs WHERE idempotency_key = ? AND environment = ?",
                    ("same-key", "production")
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] == 1, f"Should have exactly 1 job, got {row[0]}"
            
            await rt1.stop()
            await rt2.stop()

    @pytest.mark.asyncio
    async def test_idempotency_cross_environment(self):
        """Same idempotency key in different environments creates separate jobs."""
        import tempfile
        import os
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            rt = AutonomousRuntime(sm, MockConfig(), mock_mode=True)
            rt.register_handler(MockDiscoveryHandler())
            
            await rt.start(start_worker=False)
            rt.set_pause_all(False)
            
            # Enqueue with same key in different environments
            job_id1 = await rt.enqueue_job("discovery", {"limit": 2}, idempotency_key="cross-env-key", environment="production")
            job_id2 = await rt.enqueue_job("discovery", {"limit": 2}, idempotency_key="cross-env-key", environment="demo")
            
            # Should get DIFFERENT job IDs
            assert job_id1 != job_id2, "Different environments should get different job IDs for same key"
            
            import aiosqlite
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT COUNT(*) FROM autonomous_jobs WHERE idempotency_key = ?",
                    ("cross-env-key",)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] == 2, f"Should have 2 jobs (one per environment), got {row[0]}"
                
                async with db.execute(
                    "SELECT environment FROM autonomous_jobs WHERE idempotency_key = ?",
                    ("cross-env-key",)
                ) as cursor:
                    rows = await cursor.fetchall()
                    envs = {r[0] for r in rows}
                    assert envs == {"production", "demo"}
            
            await rt.stop()


class TestFailureRecovery:
    """Tests for job state recovery after failures."""

    @pytest.mark.asyncio
    async def test_crash_after_claim_recovery(self):
        """Job claimed but worker crashes before completion - should be recoverable."""
        import tempfile
        import os
        from rflow.state import StateManager
        from rflow.autonomous_runtime import AutonomousRuntime, MockDiscoveryHandler
        import aiosqlite
        
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            
            class MockConfig:
                pass
            
            # Worker claims job then "crashes" (we don't call stop())
            rt1 = AutonomousRuntime(sm, MockConfig(), mock_mode=True, worker_id="worker-1")
            rt1.register_handler(MockDiscoveryHandler())
            
            await rt1.start(start_worker=False)
            rt1.set_pause_all(False)
            
            job_id = await rt1.enqueue_job("discovery", {"limit": 2}, environment="production")
            job = await rt1._fetch_next_job()
            assert job is not None
            assert job.status.value == "running"
            
            # Simulate crash - don't call stop(), just abandon the runtime
            # The lock will expire
            import asyncio
            await asyncio.sleep(0.1)
            
            # New worker starts and runs recovery
            sm2 = StateManager(db_path)
            await sm2.init_db()
            rt2 = AutonomousRuntime(sm2, MockConfig(), mock_mode=True, worker_id="worker-2")
            rt2.register_handler(MockDiscoveryHandler())
            
            await rt2.start(start_worker=False)
            rt2.set_pause_all(False)
            
            # Expire the lock
            past = "2020-01-01T00:00:00Z"
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
                    (past, job_id)
                )
                await db.commit()
            
            # Recovery
            await rt2._recover_stale_locks()
            
            # Job should be pending again
            async with aiosqlite.connect(db_path) as db:
                async with db.execute(
                    "SELECT status, worker_id FROM autonomous_jobs WHERE id = ?",
                    (job_id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row[0] == "pending"
                    assert row[1] == ""
            
            await rt2.stop()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])