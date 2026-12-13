"""
Phase 4.3 — Runtime & Homeostasis: Observability Tests

Tests for dashboard health endpoint integration and runtime observability.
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
    RuntimeLifecycleState,
    WorkerStatus,
    CircuitBreakerState,
    create_default_runtime,
)
from rflow.state import StateManager


@pytest.mark.asyncio
async def test_runtime_dashboard_queries_use_shared_storage(runtime, monkeypatch):
    from rflow import dashboard

    monkeypatch.setattr(dashboard, "_get_runtime_instance", AsyncMock(return_value=runtime))
    async with runtime.state._connect() as db:
        await db.execute(
            """INSERT INTO homeostasis_events(id,timestamp,environment,event_type)
               VALUES ('dashboard-fixture','2026-01-01',?,'synthetic')""",
            (runtime.worker_environment,),
        )
        await db.commit()
    breakers = await dashboard.get_runtime_circuit_breakers()
    events = await dashboard.get_runtime_homeostasis_events()
    assert isinstance(breakers["circuit_breakers"], list)
    assert any(event["id"] == "dashboard-fixture" for event in events["events"])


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


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestGetRuntimeHealth:
    """Test get_runtime_health method."""

    @pytest.mark.asyncio
    async def test_get_runtime_health_returns_structure(self, runtime):
        """get_runtime_health returns expected structure."""
        health = await runtime.get_runtime_health()
        
        assert "health" in health
        assert "lifecycle_state" in health
        assert "environment" in health
        assert "worker_id" in health
        assert "uptime_seconds" in health
        assert "queue" in health
        assert "workers" in health
        assert "circuit_breakers" in health
        assert "budget" in health
        assert "safety" in health
        assert "recent_events" in health

    @pytest.mark.asyncio
    async def test_health_healthy_when_running_normal(self, runtime):
        """Health is 'healthy' when running normally."""
        health = await runtime.get_runtime_health()
        
        assert health["health"] == "healthy"
        assert health["lifecycle_state"] == RuntimeLifecycleState.RUNNING.value

    @pytest.mark.asyncio
    async def test_health_paused_when_pause_all(self, runtime):
        """Health is 'paused' when pause_all active."""
        runtime._pause_all = True
        
        health = await runtime.get_runtime_health()
        
        assert health["health"] == "paused"

    @pytest.mark.asyncio
    async def test_health_failed_when_emergency_stop(self, runtime):
        """Health is 'failed' when emergency stop active."""
        runtime._emergency_stop = True
        
        health = await runtime.get_runtime_health()
        
        assert health["health"] == "failed"

    @pytest.mark.asyncio
    async def test_health_degraded_when_many_failed_jobs(self, runtime, state):
        """Health is 'degraded' when many failed jobs."""
        import aiosqlite
        for i in range(15):
            job_id = f"failed_job_{i}"
            async with aiosqlite.connect(state.db_path) as db:
                await db.execute(
                    """INSERT INTO autonomous_jobs
                       (id, type, payload_json, status, priority, created_at, updated_at, environment)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        job_id, "discovery", '{}', "failed", 50,
                        datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat(), "production"
                    )
                )
                await db.commit()
        
        health = await runtime.get_runtime_health()
        
        assert health["health"] == "degraded"

    @pytest.mark.asyncio
    async def test_health_degraded_when_circuit_breaker_open(self, runtime, state):
        """Health is 'degraded' when circuit breaker open."""
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "open_breaker", runtime.worker_environment,
                    CircuitBreakerState.OPEN.value, 5, 0,
                    '{"failure_threshold": 5}'
                )
            )
            await db.commit()
        
        health = await runtime.get_runtime_health()
        
        assert health["health"] == "degraded"

    @pytest.mark.asyncio
    async def test_safety_section_includes_all_flags(self, runtime):
        """Safety section includes all safety flags."""
        health = await runtime.get_runtime_health()
        
        safety = health["safety"]
        assert "pause_all" in safety
        assert "emergency_stop" in safety
        assert "mock_mode" in safety
        assert safety["pause_all"] == runtime._pause_all
        assert safety["emergency_stop"] == runtime._emergency_stop
        assert safety["mock_mode"] == runtime.mock_mode


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimeWorkersInHealth:
    """Test worker information in health endpoint."""

    @pytest.mark.asyncio
    async def test_workers_includes_heartbeat_age(self, runtime, state):
        """Worker info includes heartbeat age and stale status."""
        health = await runtime.get_runtime_health()
        
        workers = health["workers"]
        assert len(workers) >= 1
        
        worker = workers[0]
        assert "heartbeat_age_seconds" in worker
        assert "is_stale" in worker
        assert worker["is_stale"] is False  # Just started, should be fresh

    @pytest.mark.asyncio
    async def test_stale_worker_detected_in_health(self, runtime, state):
        """Stale worker is detected in health check."""
        # Set heartbeat to 121 seconds ago (using a fixed old time)
        old_time = (datetime.now(UTC) - timedelta(seconds=200)).isoformat()
        
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                "UPDATE worker_registry SET last_heartbeat = ? WHERE id = ?",
                (old_time, runtime.worker_id)
            )
            await db.commit()
        
        health = await runtime.get_runtime_health()
        
        worker = health["workers"][0]
        assert worker["heartbeat_age_seconds"] >= 120
        assert worker["is_stale"] is True


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestCircuitBreakersInHealth:
    """Test circuit breakers in health endpoint."""

    @pytest.mark.asyncio
    async def test_circuit_breakers_included(self, runtime, state):
        """Circuit breakers are included in health."""
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "test_breaker", runtime.worker_environment,
                    CircuitBreakerState.CLOSED.value, 0, 0,
                    '{"failure_threshold": 5}'
                )
            )
            await db.commit()
        
        health = await runtime.get_runtime_health()
        
        breakers = health["circuit_breakers"]
        assert len(breakers) >= 1
        assert any(b["id"] == "test_breaker" for b in breakers)

    @pytest.mark.asyncio
    async def test_open_breaker_reflected_in_health(self, runtime, state):
        """Open breaker state reflected in health."""
        import aiosqlite
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count, config_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "open_breaker_2", runtime.worker_environment,
                    CircuitBreakerState.OPEN.value, 5, 0,
                    '{"failure_threshold": 5}'
                )
            )
            await db.commit()
        
        health = await runtime.get_runtime_health()
        
        breaker = next(b for b in health["circuit_breakers"] if b["id"] == "open_breaker_2")
        assert breaker["state"] == CircuitBreakerState.OPEN.value


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestBudgetInHealth:
    """Test budget information in health endpoint."""

    @pytest.mark.asyncio
    async def test_budget_status_included(self, runtime):
        """Budget status is included in health."""
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_instance = AsyncMock()
            mock_cm.return_value = mock_instance
            
            mock_activation = MagicMock()
            mock_activation.state = "active"
            mock_activation.active = True
            mock_instance.get_activation_state.return_value = mock_activation
            mock_instance.get_remaining.return_value = {
                "daily_remaining_usd": 50.0,
                "monthly_remaining_usd": 500.0,
                "hard_stopped": False
            }
            
            health = await runtime.get_runtime_health()
            
            budget = health["budget"]
            assert budget["activation_state"] == "active"
            assert budget["active"] is True
            assert budget["remaining"]["daily_remaining_usd"] == 50.0

    @pytest.mark.asyncio
    async def test_budget_unavailable_when_not_configured(self, runtime):
        """Budget shows unavailable when not configured."""
        with patch('rflow.ai_cost_control.CostControlManager') as mock_cm:
            mock_cm.side_effect = ImportError("Not available")
            
            health = await runtime.get_runtime_health()
            
            budget = health["budget"]
            assert budget["activation_state"] == "unknown"
            assert budget["active"] is False


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestHomeostasisEventsInHealth:
    """Test homeostasis events in health endpoint."""

    @pytest.mark.asyncio
    async def test_recent_events_included(self, runtime, state):
        """Recent homeostasis events are included."""
        import aiosqlite
        import json
        async with aiosqlite.connect(state.db_path) as db:
            await db.execute(
                """INSERT INTO homeostasis_events
                   (id, timestamp, environment, event_type, severity, details_json, resolved, resolved_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "hevent_test", datetime.now(UTC).isoformat(),
                    runtime.worker_environment, "test_event", "WARNING",
                    json.dumps({"test": "data"}), 0, ""
                )
            )
            await db.commit()
        
        health = await runtime.get_runtime_health()
        
        events = health["recent_events"]
        assert len(events) >= 1
        assert any(e["event_type"] == "test_event" for e in events)

    @pytest.mark.asyncio
    async def test_events_limited_to_20(self, runtime, state):
        """Events limited to 20 most recent."""
        import aiosqlite
        import json
        for i in range(25):
            async with aiosqlite.connect(state.db_path) as db:
                await db.execute(
                    """INSERT INTO homeostasis_events
                       (id, timestamp, environment, event_type, severity, details_json, resolved, resolved_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"hevent_{i}", datetime.now(UTC).isoformat(),
                        runtime.worker_environment, f"event_{i}", "INFO",
                        json.dumps({}), 0, ""
                    )
                )
                await db.commit()
        
        health = await runtime.get_runtime_health()
        
        assert len(health["recent_events"]) <= 20


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestDashboardRuntimeEndpoints:
    """Test dashboard runtime API endpoints."""

    @pytest.mark.asyncio
    async def test_dashboard_health_endpoint_structure(self, runtime):
        """Dashboard health endpoint returns correct structure."""
        # This tests the API endpoint logic by calling the internal method
        health = await runtime.get_runtime_health()
        
        # Verify all fields needed by dashboard
        assert "health" in health  # Overall status: healthy/paused/degraded/failed
        assert "lifecycle_state" in health
        assert "queue" in health  # Job queue stats
        assert "workers" in health  # Worker registry
        assert "circuit_breakers" in health
        assert "budget" in health
        assert "safety" in health
        assert "recent_events" in health

    @pytest.mark.asyncio
    async def test_dashboard_can_determine_overall_status(self, runtime):
        """Dashboard can determine overall runtime status from health."""
        health = await runtime.get_runtime_health()
        
        # Dashboard should be able to show:
        # - Green: health == "healthy"
        # - Yellow: health == "paused" or "degraded"  
        # - Red: health == "failed"
        assert health["health"] in ("healthy", "paused", "degraded", "failed")

    @pytest.mark.asyncio
    async def test_dashboard_queue_breakdown(self, runtime):
        """Dashboard can show queue breakdown by status."""
        health = await runtime.get_runtime_health()
        
        queue = health["queue"]
        # Should have counts by status
        assert "pending" in queue or "scheduled" in queue or "running" in queue
        # May also have completed, failed, dead_letter, quarantined

    @pytest.mark.asyncio
    async def test_dashboard_worker_details(self, runtime):
        """Dashboard can show worker details."""
        health = await runtime.get_runtime_health()
        
        workers = health["workers"]
        for worker in workers:
            assert "id" in worker
            assert "status" in worker
            assert "last_heartbeat" in worker
            assert "heartbeat_age_seconds" in worker
            assert "is_stale" in worker

    @pytest.mark.asyncio
    async def test_dashboard_circuit_breaker_status(self, runtime):
        """Dashboard can show circuit breaker status."""
        health = await runtime.get_runtime_health()
        
        breakers = health["circuit_breakers"]
        for breaker in breakers:
            assert "id" in breaker
            assert "state" in breaker  # closed/open/half_open
            assert "failure_count" in breaker
            assert "next_probe_at" in breaker


@pytest.mark.asyncio

@pytest.mark.asyncio
class TestRuntimeControlEndpoint:
    """Test runtime control endpoint."""

    @pytest.mark.asyncio
    async def test_runtime_start_stop_state_transitions(self, runtime):
        """Runtime control triggers correct state transitions."""
        # Stop
        await runtime.stop()
        assert runtime._lifecycle_state == RuntimeLifecycleState.STOPPED
        assert runtime._running is False
        
        # Start
        await runtime.start(start_worker=False)
        assert runtime._lifecycle_state == RuntimeLifecycleState.RUNNING
        assert runtime._running is True

    @pytest.mark.asyncio
    async def test_runtime_pause_resume(self, runtime):
        """Runtime pause/resume works correctly."""
        await runtime.pause()
        assert runtime._lifecycle_state == RuntimeLifecycleState.PAUSED
        assert runtime._pause_all is True
        
        await runtime.resume()
        assert runtime._lifecycle_state == RuntimeLifecycleState.RUNNING
        assert runtime._pause_all is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])