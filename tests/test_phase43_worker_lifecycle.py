"""
Phase 4.3 — Runtime & Homeostasis: Worker Lifecycle Tests

Tests for worker registration, heartbeats, stale detection, and recovery.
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
    WorkerStatus,
    WorkerInfo,
    create_default_runtime,
    Job,
    JobStatus,
    JobPriority,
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
class TestWorkerRegistration:
    """Test worker registration in registry."""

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
        """Re-registering same worker ID updates the record."""
        await runtime.start(start_worker=False)
        original_started = None
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT started_at FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                original_started = row["started_at"]
        
        # Re-register (simulate restart)
        await runtime._register_worker()
        
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT started_at FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                # started_at should NOT be updated (preserves original worker start time)
                assert row["started_at"] == original_started


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestWorkerHeartbeats:
    """Test worker heartbeat mechanism."""

    @pytest.mark.asyncio
    async def test_heartbeat_updates_timestamp(self, runtime, state):
        """Heartbeat updates last_heartbeat timestamp."""
        await runtime.start(start_worker=False)
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT last_heartbeat FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                first_heartbeat = row["last_heartbeat"]
        
        # Wait a bit and send heartbeat
        await asyncio.sleep(0.1)
        await runtime._heartbeat()
        
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT last_heartbeat FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                second_heartbeat = row["last_heartbeat"]
        
        assert second_heartbeat != first_heartbeat

    @pytest.mark.asyncio
    async def test_heartbeat_status_reflects_pause_state(self, runtime, state):
        """Heartbeat status shows DEGRADED when paused, HEALTHY when running."""
        await runtime.start(start_worker=False)
        
        # Initially healthy
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT status FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["status"] == WorkerStatus.STARTING.value
        
        # Pause runtime
        runtime._pause_all = True
        await runtime._heartbeat()
        
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT status FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["status"] == WorkerStatus.DEGRADED.value

    @pytest.mark.asyncio
    async def test_heartbeat_loop_runs_periodically(self, runtime):
        """Heartbeat loop runs every 10 seconds."""
        await runtime.start(start_worker=True)
        
        # Let heartbeat loop run once
        await asyncio.sleep(0.2)
        
        # Heartbeat task should be running
        assert runtime._heartbeat_task is not None
        assert not runtime._heartbeat_task.done()

    @pytest.mark.asyncio
    async def test_heartbeat_stops_on_runtime_stop(self, runtime):
        """Heartbeat loop stops when runtime stops."""
        await runtime.start(start_worker=True)
        heartbeat_task = runtime._heartbeat_task
        
        await runtime.stop()
        
        assert heartbeat_task.done()


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestStaleWorkerDetection:
    """Test stale worker detection and handling."""

    @pytest.mark.asyncio
    async def test_stale_worker_detected_after_threshold(self, runtime, state):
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
        
        # Run homeostasis check
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)
        await homeostasis._check_worker_health()
        
        # Worker should be marked STALE
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT status FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["status"] == WorkerStatus.STALE.value

    @pytest.mark.asyncio
    async def test_stale_worker_emits_homeostasis_event(self, runtime, state):
        """Stale worker detection emits homeostasis event."""
        await runtime.start(start_worker=False)
        
        old_time = (datetime.now(UTC) - timedelta(seconds=121)).isoformat()
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE worker_registry SET last_heartbeat = ? WHERE id = ?",
                (old_time, runtime.worker_id)
            )
            await db.commit()
        
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)
        await homeostasis._check_worker_health()
        
        # Check event was emitted
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM homeostasis_events WHERE event_type = 'worker_stale'",
            ) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                import json
                details = json.loads(row["details_json"])
                assert details["worker_id"] == runtime.worker_id
                assert details["stale_seconds"] >= 120

    @pytest.mark.asyncio
    async def test_healthy_worker_not_marked_stale(self, runtime, state):
        """Worker with recent heartbeat not marked stale."""
        await runtime.start(start_worker=False)
        
        # Heartbeat is recent (set by start)
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)
        await homeostasis._check_worker_health()
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT status FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["status"] != WorkerStatus.STALE.value

    @pytest.mark.asyncio
    async def test_stale_threshold_configurable(self, runtime):
        """Stale threshold can be configured."""
        from rflow.autonomous_runtime import HomeostasisEngine
        homeostasis = HomeostasisEngine(runtime)
        
        # Default threshold
        assert homeostasis.worker_stale_threshold == 120
        
        # Can be changed
        homeostasis.worker_stale_threshold = 60
        assert homeostasis.worker_stale_threshold == 60


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestWorkerCurrentJobTracking:
    """Test worker current job tracking."""

    @pytest.mark.asyncio
    async def test_current_job_updated_during_execution(self, runtime, state):
        """Worker's current_job_id is updated during job execution."""
        await runtime.start(start_worker=False)
        
        job = Job(
            id="test_job_123",
            type="discovery",
            payload={},
            status=JobStatus.RUNNING,
            worker_id=runtime.worker_id,
        )
        
        await runtime._update_worker_current_job(job.id)
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT current_job_id FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["current_job_id"] == "test_job_123"

    @pytest.mark.asyncio
    async def test_current_job_cleared_on_completion(self, runtime, state):
        """Worker's current_job_id is cleared when job completes."""
        await runtime.start(start_worker=False)
        
        await runtime._update_worker_current_job("test_job_123")
        await runtime._update_worker_current_job("")
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT current_job_id FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row["current_job_id"] == ""


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestWorkerMetadata:
    """Test worker metadata storage."""

    @pytest.mark.asyncio
    async def test_metadata_includes_runtime_version(self, runtime, state):
        """Worker metadata includes runtime version."""
        await runtime.start(start_worker=False)
        
        import aiosqlite
        import json
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT metadata_json FROM worker_registry WHERE id = ?",
                (runtime.worker_id,)
            ) as cursor:
                row = await cursor.fetchone()
                metadata = json.loads(row["metadata_json"])
                assert "runtime_version" in metadata
                assert metadata["runtime_version"] == "4.3"


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestMultiEnvironmentWorkers:
    """Test workers in different environments."""

    @pytest.mark.asyncio
    async def test_workers_isolated_by_environment(self, state, config):
        """Workers in different environments don't interfere."""
        from rflow.autonomous_runtime import AutonomousRuntime
        await state.init_db()
        
        rt1 = AutonomousRuntime(state, config, mock_mode=True, worker_id="worker-env1")
        rt1.worker_environment = "production"
        
        rt2 = AutonomousRuntime(state, config, mock_mode=True, worker_id="worker-env2")
        rt2.worker_environment = "demo"
        
        rt1._init_db()
        rt2._init_db()
        
        await rt1._register_worker()
        await rt2._register_worker()
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            db.row_factory = aiosqlite.Row
            
            # Check production worker
            async with db.execute(
                "SELECT * FROM worker_registry WHERE environment = 'production'"
            ) as cursor:
                rows = await cursor.fetchall()
                assert len(rows) == 1
                assert rows[0]["id"] == "worker-env1"
            
            # Check demo worker
            async with db.execute(
                "SELECT * FROM worker_registry WHERE environment = 'demo'"
            ) as cursor:
                rows = await cursor.fetchall()
                assert len(rows) == 1
                assert rows[0]["id"] == "worker-env2"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])