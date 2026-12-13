"""
Phase 4.3 — Runtime & Homeostasis: Job Recovery Tests

Tests for stale lock recovery, job state recovery on restart, and crash recovery.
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
    RuntimeLifecycleState,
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
class TestStaleLockRecovery:
    """Test recovery of stale job locks."""

    async def _query(self, state, sql, params):
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                return await cursor.fetchall()

    @pytest.mark.asyncio
    async def test_recover_stale_locks_releases_expired_locks(self, runtime, state):
        """Stale locks (expired lock_expires_at) are released."""
        # Create a job with expired lock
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
                    "job_stale_1", "discovery", '{}', "running", 50,
                    "dead_worker", now, past, now, now, "production"
                )
            )
            await db.commit()

        # Run recovery
        await runtime._recover_stale_locks()

        # Job should be back to pending
        rows = await self._query(state,
            "SELECT status, worker_id, lock_expires_at FROM autonomous_jobs WHERE id = ?",
            ("job_stale_1",)
        )
        assert rows[0]["status"] == "pending"
        assert rows[0]["worker_id"] == ""
        assert rows[0]["lock_expires_at"] == ""

    @pytest.mark.asyncio
    async def test_recover_stale_locks_only_current_environment(self, runtime, state):
        """Lock recovery only affects current worker's environment."""
        now = datetime.now(UTC).isoformat()
        past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            # Job in production (current env)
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
            # Job in demo (different env)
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

        # Run recovery
        await runtime._recover_stale_locks()

        # Production job should be recovered
        prod_rows = await self._query(state,
            "SELECT status FROM autonomous_jobs WHERE id = ?", ("job_prod",)
        )
        assert prod_rows[0]["status"] == "pending"

        # Demo job should NOT be recovered
        demo_rows = await self._query(state,
            "SELECT status FROM autonomous_jobs WHERE id = ?", ("job_demo",)
        )
        assert demo_rows[0]["status"] == "running"

    @pytest.mark.asyncio
    async def test_recover_stale_locks_emits_audit_events(self, runtime, state):
        """Lock recovery emits audit events for each recovered job."""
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
                    "job_audit_1", "discovery", '{}', "running", 50,
                    "dead_worker", now, past, now, now, "production"
                )
            )
            await db.commit()

        await runtime._recover_stale_locks()

        # Check audit event
        audit_rows = await self._query(state,
            "SELECT * FROM autonomous_audit WHERE job_id = ? AND action = 'lock_recovered'",
            ("job_audit_1",)
        )
        assert len(audit_rows) == 1
        assert audit_rows[0]["success"] == 1
        import json
        details = json.loads(audit_rows[0]["details_json"])
        assert details["reason"] == "stale_lock_expired"

    @pytest.mark.asyncio
    async def test_recover_stale_locks_ignores_valid_locks(self, runtime, state):
        """Valid (non-expired) locks are not released."""
        now = datetime.now(UTC).isoformat()
        future = (datetime.now(UTC) + timedelta(seconds=300)).isoformat()

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, lock_expires_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_valid_lock", "discovery", '{}', "running", 50,
                    "active_worker", now, future, now, now, "production"
                )
            )
            await db.commit()

        await runtime._recover_stale_locks()

        # Job should still be running with same worker
        rows = await self._query(state,
            "SELECT status, worker_id FROM autonomous_jobs WHERE id = ?",
            ("job_valid_lock",)
        )
        assert rows[0]["status"] == "running"
        assert rows[0]["worker_id"] == "active_worker"

    @pytest.mark.asyncio
    async def test_recover_stale_locks_ignores_non_running_jobs(self, runtime, state):
        """Non-running jobs are not affected by lock recovery."""
        now = datetime.now(UTC).isoformat()
        past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            # Pending job with expired lock (should not be affected)
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, lock_expires_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_pending", "discovery", '{}', "pending", 50,
                    "", now, past, now, now, "production"
                )
            )
            # Completed job with expired lock (should not be affected)
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, lock_expires_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_completed", "discovery", '{}', "completed", 50,
                    "some_worker", now, past, now, now, "production"
                )
            )
            await db.commit()

        await runtime._recover_stale_locks()

        # Both should remain unchanged
        rows = await self._query(state,
            "SELECT id, status FROM autonomous_jobs WHERE id IN (?, ?)",
            ("job_pending", "job_completed")
        )
        statuses = {r["id"]: r["status"] for r in rows}
        assert statuses["job_pending"] == "pending"
        assert statuses["job_completed"] == "completed"


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestJobStateRecoveryOnRestart:
    """Test job state recovery when runtime restarts."""

    async def _query(self, state, sql, params):
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                return await cursor.fetchall()

    @pytest.mark.asyncio
    async def test_running_jobs_reset_to_pending_on_restart(self, runtime, state):
        """Jobs in 'running' state are reset to 'pending' on recovery."""
        now = datetime.now(UTC).isoformat()

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, lock_expires_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_running_1", "discovery", '{}', "running", 50,
                    "old_worker", now, now, now, now, "production"
                )
            )
            await db.commit()

        # Run recovery
        await runtime._recover_stale_locks()

        # Job should be reset to pending
        rows = await self._query(state,
            "SELECT status, worker_id FROM autonomous_jobs WHERE id = ?",
            ("job_running_1",)
        )
        assert rows[0]["status"] == "pending"
        assert rows[0]["worker_id"] == ""

    @pytest.mark.asyncio
    async def test_scheduled_jobs_preserved_on_restart(self, runtime, state):
        """Scheduled jobs remain scheduled after recovery."""
        now = datetime.now(UTC).isoformat()
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    scheduled_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_scheduled_1", "discovery", '{"limit": 5}', "scheduled", 50,
                    "", future, now, now, "production"
                )
            )
            await db.commit()

        # Run recovery
        await runtime._recover_stale_locks()

        # Scheduled job should remain scheduled
        rows = await self._query(state,
            "SELECT status, scheduled_at FROM autonomous_jobs WHERE id = ?",
            ("job_scheduled_1",)
        )
        assert rows[0]["status"] == "scheduled"
        assert rows[0]["scheduled_at"] == future


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestWorkerCrashRecovery:
    """Test recovery when worker crashes."""

    async def _query(self, state, sql, params):
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                return await cursor.fetchall()

    @pytest.mark.asyncio
    async def test_worker_deregistered_on_clean_stop(self, runtime, state):
        """Worker is deregistered (status STOPPING) on clean stop."""
        await runtime.start(start_worker=False)
        worker_id = runtime.worker_id

        await runtime.stop()

        # Worker status should be STOPPING
        rows = await self._query(state,
            "SELECT status FROM worker_registry WHERE id = ?",
            (worker_id,)
        )
        assert rows[0]["status"] == WorkerStatus.STOPPING.value

    @pytest.mark.asyncio
    async def test_jobs_released_on_worker_stop(self, runtime, state):
        """Jobs held by worker are released when worker stops."""
        await runtime.start(start_worker=False)

        now = datetime.now(UTC).isoformat()
        future = (datetime.now(UTC) + timedelta(seconds=300)).isoformat()

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, lock_expires_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_worker_1", "discovery", '{}', "running", 50,
                    runtime.worker_id, now, future, now, now, "production"
                )
            )
            await db.commit()

        await runtime.stop()

        # Job should be released (worker_id cleared)
        rows = await self._query(state,
            "SELECT worker_id FROM autonomous_jobs WHERE id = ?",
            ("job_worker_1",)
        )
        assert rows[0]["worker_id"] == ""


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestIdempotencyKeyRecovery:
    """Test idempotency key behavior on recovery."""

    async def _query(self, state, sql, params):
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                return await cursor.fetchall()

    @pytest.mark.asyncio
    async def test_idempotency_key_prevents_duplicate_enqueue(self, runtime, state):
        """Same idempotency key prevents duplicate job creation."""
        job_id_1 = await runtime.enqueue_job("discovery", {"limit": 5}, idempotency_key="same_key")
        job_id_2 = await runtime.enqueue_job("discovery", {"limit": 5}, idempotency_key="same_key")

        assert job_id_1 == job_id_2

        # Only one job should exist
        rows = await self._query(state,
            "SELECT id FROM autonomous_jobs WHERE idempotency_key = ?",
            ("same_key",)
        )
        assert len(rows) == 1

    @pytest.mark.asyncio
    async def test_idempotency_key_scoped_by_environment(self, runtime, state):
        """Idempotency keys are scoped by environment."""
        # Use different environment for second job
        job_id_1 = await runtime.enqueue_job("discovery", {"limit": 5}, idempotency_key="env_key", environment="production")
        
        # Create second runtime with different environment
        rt2 = AutonomousRuntime(state, MagicMock(), mock_mode=True, worker_id="worker-env2")
        rt2.worker_environment = "demo"
        rt2._init_db()
        
        job_id_2 = await rt2.enqueue_job("discovery", {"limit": 5}, idempotency_key="env_key", environment="demo")

        # Should be different jobs (different environments)
        assert job_id_1 != job_id_2

        # Both should exist
        rows = await self._query(state,
            "SELECT id, environment FROM autonomous_jobs WHERE idempotency_key = ?",
            ("env_key",)
        )
        assert len(rows) == 2
        envs = {r["environment"] for r in rows}
        assert envs == {"production", "demo"}


@pytest.mark.asyncio
@pytest.mark.asyncio
class TestJobCompletionRecovery:
    """Test that completed/failed jobs are not affected by recovery."""

    async def _query(self, state, sql, params):
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                return await cursor.fetchall()

    @pytest.mark.asyncio
    async def test_completed_jobs_not_affected_by_recovery(self, runtime, state):
        """Completed jobs remain completed after recovery."""
        now = datetime.now(UTC).isoformat()

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, completed_at, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_completed_1", "discovery", '{}', "completed", 50,
                    "worker_1", now, now, now, now, "production"
                )
            )
            await db.commit()

        await runtime._recover_stale_locks()

        rows = await self._query(state,
            "SELECT status FROM autonomous_jobs WHERE id = ?",
            ("job_completed_1",)
        )
        assert rows[0]["status"] == "completed"

    @pytest.mark.asyncio
    async def test_dead_letter_jobs_not_affected_by_recovery(self, runtime, state):
        """Dead letter jobs remain in dead_letter after recovery."""
        now = datetime.now(UTC).isoformat()

        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_jobs
                   (id, type, payload_json, status, priority, worker_id,
                    started_at, last_error, attempts, max_attempts,
                    created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "job_dlq_1", "discovery", '{}', "dead_letter", 50,
                    "worker_1", now, "Max retries exceeded", 3, 3,
                    now, now, "production"
                )
            )
            await db.commit()

        await runtime._recover_stale_locks()

        rows = await self._query(state,
            "SELECT status FROM autonomous_jobs WHERE id = ?",
            ("job_dlq_1",)
        )
        assert rows[0]["status"] == "dead_letter"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])