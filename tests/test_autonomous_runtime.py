"""Tests for autonomous runtime foundation."""

import pytest
import pytest_asyncio
import asyncio
import tempfile
import os
from types import SimpleNamespace

from rflow.state import StateManager
from rflow.autonomous_runtime import (
    AutonomousRuntime,
    Job,
    JobStatus,
    JobLeaseLost,
    CircuitBreakerManager,
    CircuitBreakerState,
    JobPriority,
    JobHandler,
    ExecutionGuardError,
    RuntimeContext,
    create_default_runtime,
    MockDiscoveryHandler,
    MockProfilingHandler,
    MockEmailVerificationHandler,
    MockDraftGenerationHandler,
    MockInboxPollingHandler,
    MockReplyClassificationHandler,
    MockFollowupHandler,
)


def test_postgres_runtime_is_mock_only_and_never_opens_sqlite(monkeypatch):
    def unexpected_sqlite(*args, **kwargs):
        pytest.fail("PostgreSQL locators must never open SQLite")

    monkeypatch.setattr("sqlite3.connect", unexpected_sqlite)
    state = SimpleNamespace(db_path="pg:postgresql://localhost/example")
    runtime = AutonomousRuntime(state, SimpleNamespace(), mock_mode=True)
    runtime.register_handler(MockDiscoveryHandler())
    class CustomHandler(MockDiscoveryHandler):
        pass
    with pytest.raises(RuntimeError, match="only permits built-in mock handlers"):
        runtime.register_handler(CustomHandler())
    with pytest.raises(RuntimeError, match="requires mock mode"):
        runtime.mock_mode = False
    with pytest.raises(RuntimeError, match="requires mock mode"):
        AutonomousRuntime(state, SimpleNamespace(), mock_mode=False)


@pytest.mark.asyncio
async def test_postgres_runtime_rechecks_mock_mode_at_execution_boundary():
    state = SimpleNamespace(db_path="pg:postgresql://localhost/example")
    runtime = AutonomousRuntime(state, SimpleNamespace(), mock_mode=True)
    runtime._mock_mode = False
    job = Job(id="fixture", type="discovery", payload={})
    with pytest.raises(ExecutionGuardError) as error:
        await runtime._validate_execution_boundary(job)
    assert error.value.reason == "postgres_non_mock"


@pytest.mark.asyncio
@pytest.mark.parametrize("job_type", [
    "discovery", "profiling", "email_verification", "draft_generation",
    "inbox_polling", "reply_classification", "followup_scheduling",
])
async def test_real_mode_quarantines_builtin_mock_jobs(runtime, job_type):
    rt, state = runtime
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    rt.mock_mode = False
    job_id = await rt.enqueue_job(job_type, {})
    job = await rt._fetch_next_job()
    await rt._execute_job(job)
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT status, last_error, result_json FROM autonomous_jobs WHERE id=?", (job_id,),
        )).fetchone()
    assert row[0] == "quarantined"
    assert "mock_handler_in_real_mode" in row[1]
    assert row[2] == "{}"


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["before", "during"])
async def test_switching_to_real_mode_cannot_complete_a_mock_job(runtime, monkeypatch, switch):
    rt, state = runtime
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    original_audit = rt.log_audit
    executed = False

    async def unexpected_execution(*args):
        nonlocal executed
        executed = True
        if switch == "during":
            rt.mock_mode = False
        return {"mock": True}

    monkeypatch.setattr(rt._handlers["discovery"], "execute", unexpected_execution)

    async def switch_after_start(worker_id, job_id, action, *args, **kwargs):
        await original_audit(worker_id, job_id, action, *args, **kwargs)
        if action == "job_started" and switch == "before":
            rt.mock_mode = False

    monkeypatch.setattr(rt, "log_audit", switch_after_start)
    job_id = await rt.enqueue_job("discovery", {})
    job = await rt._fetch_next_job()
    await rt._execute_job(job)
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT status, last_error, result_json FROM autonomous_jobs WHERE id=?", (job_id,),
        )).fetchone()
    assert row[0] == "quarantined"
    assert "Mock mode changed" in row[1]
    assert row[2] == "{}"
    assert executed == (switch == "during")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_state", ["active", "missing"])
async def test_worker_checks_shared_emergency_stop(runtime, stop_state):
    worker, state = runtime
    controller = AutonomousRuntime(state, SimpleNamespace(), worker_id="controller")
    worker.set_pause_all(False)
    if stop_state == "active":
        await controller.set_emergency_stop(True, "Fixture", "operator")
    else:
        async with state._connect() as db:
            await db.execute("DELETE FROM runtime_state WHERE environment=?", (state.environment,))
            await db.commit()
    await worker.enqueue_job("discovery", {})
    job = await worker._fetch_next_job()
    with pytest.raises(ExecutionGuardError) as error:
        await worker._validate_execution_boundary(job)
    assert error.value.reason == (
        "emergency_stop" if stop_state == "active" else "emergency_stop_unavailable"
    )
    await worker._execute_job(job)
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT status,worker_id FROM autonomous_jobs WHERE id=?", (job.id,),
        )).fetchone()
    assert tuple(row) == ("pending", "")
    if stop_state == "active":
        await controller.set_emergency_stop(False, "", "operator")
        retried = await worker._fetch_next_job()
        assert retried.id == job.id
        await worker._execute_job(retried)
        async with state._connect() as db:
            row = await (await db.execute(
                "SELECT status FROM autonomous_jobs WHERE id=?", (job.id,),
            )).fetchone()
        assert row[0] == "completed"


@pytest.mark.asyncio
async def test_worker_does_not_claim_jobs_during_shared_stop(runtime):
    worker, state = runtime
    controller = AutonomousRuntime(state, SimpleNamespace(), worker_id="controller")
    await controller.set_emergency_stop(True, "Fixture", "operator")
    job_id = await worker.enqueue_job("discovery", {})
    worker.set_pause_all(False)
    worker.poll_interval = 0.01
    worker._running = True
    task = asyncio.create_task(worker._worker_loop())
    try:
        await asyncio.sleep(0.1)
    finally:
        worker._running = False
        await task
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT status,worker_id FROM autonomous_jobs WHERE id=?", (job_id,),
        )).fetchone()
    assert tuple(row) == ("pending", "")


@pytest.mark.asyncio
async def test_half_open_probe_is_fenced_and_recovered_after_lease_expiry(runtime):
    first_worker, state = runtime
    second_worker = AutonomousRuntime(
        state, SimpleNamespace(), mock_mode=True, worker_id="second-fixture",
    )
    first_breaker = CircuitBreakerManager(first_worker)
    second_breaker = CircuitBreakerManager(second_worker)
    for _ in range(5):
        await first_breaker.record_failure("fixture-breaker")
    async with state._connect() as db:
        await db.execute(
            "UPDATE circuit_breakers SET next_probe_at=? WHERE id=? AND environment=?",
            ("2000-01-01T00:00:00+00:00", "fixture-breaker", state.environment),
        )
        await db.commit()
    await first_worker.enqueue_job("discovery", {})
    await first_worker.enqueue_job("discovery", {})
    first = await first_worker._fetch_next_job()
    second = await second_worker._fetch_next_job()
    decisions = await asyncio.gather(
        first_breaker.can_execute("fixture-breaker", job=first),
        second_breaker.can_execute("fixture-breaker", job=second),
    )
    assert sum(allowed for allowed, _ in decisions) == 1
    owner, other = (first, second) if decisions[0][0] else (second, first)
    owner_breaker, other_breaker = (
        (first_breaker, second_breaker) if decisions[0][0]
        else (second_breaker, first_breaker)
    )
    await other_breaker.record_success("fixture-breaker", job=other)
    assert (await first_breaker.get_breaker_state("fixture-breaker"))["success_count"] == 0
    async with state._connect() as db:
        await db.execute(
            "UPDATE autonomous_jobs SET lock_expires_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", owner.id),
        )
        await db.commit()
    await owner_breaker.record_success("fixture-breaker", job=owner)
    assert (await first_breaker.get_breaker_state("fixture-breaker"))["success_count"] == 0
    assert (await other_breaker.can_execute("fixture-breaker", job=other))[0]
    await owner_breaker.record_failure("fixture-breaker", job=owner)
    assert (await first_breaker.get_breaker_state("fixture-breaker"))["state"] == CircuitBreakerState.HALF_OPEN.value
    await other_breaker.record_success("fixture-breaker", job=other)
    breaker = await first_breaker.get_breaker_state("fixture-breaker")
    assert breaker["state"] == CircuitBreakerState.HALF_OPEN.value and breaker["success_count"] == 1
    async with state._connect() as db:
        await db.execute("UPDATE autonomous_jobs SET status='completed' WHERE id=?", (other.id,))
        await db.commit()
    await first_worker.enqueue_job("discovery", {})
    third = await first_worker._fetch_next_job()
    assert (await first_breaker.can_execute("fixture-breaker", job=third))[0]
    await first_breaker.record_success("fixture-breaker", job=third)
    assert (await first_breaker.get_breaker_state("fixture-breaker"))["state"] == CircuitBreakerState.CLOSED.value


@pytest_asyncio.fixture
async def runtime():
    """Create an autonomous runtime with temp database."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        sm = StateManager(db_path)
        await sm.init_db()
        
        # Create a mock config
        class MockConfig:
            pass
        
        runtime = create_default_runtime(sm, MockConfig())
        yield runtime, sm
        await runtime.stop()


@pytest.mark.asyncio
async def test_runtime_start_stop(runtime):
    """Test runtime start and stop."""
    rt, sm = runtime
    
    assert not rt._running
    await rt.start(start_worker=False)
    rt.set_pause_all(False)  # Unpause for testing
    assert rt._running
    await rt.stop()
    assert not rt._running


@pytest.mark.asyncio
async def test_enqueue_and_fetch_job(runtime):
    """Test enqueueing and fetching a job."""
    rt, sm = runtime
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    job_id = await rt.enqueue_job("test_type", {"key": "value"})
    assert job_id.startswith("job_")
    
    # Fetch the job
    job = await rt._fetch_next_job()
    assert job is not None
    assert job.id == job_id
    assert job.type == "test_type"
    assert job.payload == {"key": "value"}
    assert job.status == JobStatus.RUNNING
    assert job.worker_id == rt.worker_id
    
    await rt.stop()


@pytest.mark.asyncio
async def test_reclaimed_job_rejects_stale_worker_with_same_worker_id(runtime):
    rt, sm = runtime
    job_id = await rt.enqueue_job("test_type", {})
    old = await rt._fetch_next_job()
    async with sm._connect() as db:
        await db.execute(
            "UPDATE autonomous_jobs SET lock_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (job_id,),
        )
        await db.commit()
    await rt._recover_stale_locks()
    current = await rt._fetch_next_job()
    assert current.id == old.id
    assert current.claim_token != old.claim_token
    old.status = JobStatus.COMPLETED
    with pytest.raises(JobLeaseLost):
        await rt._update_job(old)
    async with sm._connect() as db:
        row = await (await db.execute(
            "SELECT status, worker_id, claim_token FROM autonomous_jobs WHERE id=?", (job_id,),
        )).fetchone()
    assert tuple(row) == ("running", rt.worker_id, current.claim_token)


@pytest.mark.asyncio
async def test_worker_and_circuit_ids_are_isolated_by_environment(runtime):
    production, state = runtime
    demo_state = StateManager(state.db_path, environment="demo")
    demo = AutonomousRuntime(demo_state, SimpleNamespace(), worker_id=production.worker_id)
    await production._register_worker()
    await demo._register_worker()
    await production._update_worker_current_job("production-job")
    await demo._update_worker_current_job("demo-job")
    async with state._connect() as db:
        rows = await (await db.execute(
            "SELECT environment,current_job_id FROM worker_registry WHERE id=? ORDER BY environment",
            (production.worker_id,),
        )).fetchall()
    assert [tuple(row) for row in rows] == [
        ("demo", "demo-job"), ("production", "production-job"),
    ]

    prod_breaker = CircuitBreakerManager(production)
    demo_breaker = CircuitBreakerManager(demo)
    await asyncio.gather(*(prod_breaker.record_failure("fixture") for _ in range(6)))
    await demo_breaker.record_failure("fixture")
    assert (await prod_breaker.get_breaker_state("fixture"))["failure_count"] == 6
    assert (await demo_breaker.get_breaker_state("fixture"))["failure_count"] == 1


@pytest.mark.asyncio
async def test_long_running_job_renews_its_claim(runtime):
    rt, state = runtime
    rt.lock_ttl = 0.9
    rt.set_pause_all(False)
    started, release = asyncio.Event(), asyncio.Event()

    class SlowHandler(JobHandler):
        @property
        def job_type(self):
            return "slow-fixture"

        async def execute(self, job, context):
            started.set()
            await release.wait()
            return {}

    rt.register_handler(SlowHandler())
    job_id = await rt.enqueue_job("slow-fixture", {})
    job = await rt._fetch_next_job()
    running = asyncio.create_task(rt._execute_job(job))
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.sleep(1.3)
    other = AutonomousRuntime(state, SimpleNamespace(), worker_id="other")
    await other._recover_stale_locks()
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT status,claim_token FROM autonomous_jobs WHERE id=?", (job_id,),
        )).fetchone()
    assert tuple(row) == ("running", job.claim_token)
    release.set()
    await asyncio.wait_for(running, 5)
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT status FROM autonomous_jobs WHERE id=?", (job_id,),
        )).fetchone()
    assert row[0] == "completed"


@pytest.mark.asyncio
async def test_lost_claim_cancels_running_handler(runtime):
    rt, state = runtime
    rt.lock_ttl = 0.6
    rt.set_pause_all(False)
    started, cancelled = asyncio.Event(), asyncio.Event()

    class WaitingHandler(JobHandler):
        @property
        def job_type(self):
            return "waiting-fixture"

        async def execute(self, job, context):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    rt.register_handler(WaitingHandler())
    job_id = await rt.enqueue_job("waiting-fixture", {})
    job = await rt._fetch_next_job()
    running = asyncio.create_task(rt._execute_job(job))
    await asyncio.wait_for(started.wait(), 5)
    async with state._connect() as db:
        await db.execute(
            "UPDATE autonomous_jobs SET claim_token='new-owner' WHERE id=?", (job_id,),
        )
        await db.commit()
    await asyncio.wait_for(running, 5)
    assert cancelled.is_set()
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT status,claim_token FROM autonomous_jobs WHERE id=?", (job_id,),
        )).fetchone()
    assert tuple(row) == ("running", "new-owner")


@pytest.mark.asyncio
async def test_job_execution_success(runtime):
    """Test successful job execution."""
    rt, sm = runtime
    
    class SuccessHandler(JobHandler):
        @property
        def job_type(self) -> str:
            return "success_test"
        
        async def execute(self, job: Job, context: RuntimeContext) -> dict:
            return {"result": "success"}
    
    rt.register_handler(SuccessHandler())
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    job_id = await rt.enqueue_job("success_test", {"input": "data"})
    
    # Process the job
    job = await rt._fetch_next_job()
    assert job is not None
    await rt._execute_job(job)
    
    # Verify job completed
    import aiosqlite
    async with aiosqlite.connect(sm.db_path) as db:
        async with db.execute(
            "SELECT status, result_json FROM autonomous_jobs WHERE id = ?",
            (job_id,)
        ) as cursor:
            row = await cursor.fetchone()
            assert row[0] == "completed"
            import json
            result = json.loads(row[1])
            assert result["result"] == "success"
    
    await rt.stop()


@pytest.mark.asyncio
async def test_job_retry_and_failure(runtime):
    """Test job retry logic and eventual failure."""
    rt, sm = runtime
    
    attempt_count = 0
    
    class FailingHandler(JobHandler):
        @property
        def job_type(self) -> str:
            return "failing_test"
        
        async def execute(self, job: Job, context: RuntimeContext) -> dict:
            nonlocal attempt_count
            attempt_count += 1
            raise RuntimeError(f"Attempt {attempt_count} failed")
    
    rt.register_handler(FailingHandler())
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    job_id = await rt.enqueue_job("failing_test", {}, max_attempts=3)
    
    # Process the job multiple times (will retry up to max_attempts)
    # Need to manually reset scheduled_at after each execute since retry adds backoff delay
    for i in range(4):
        job = await rt._fetch_next_job()
        if job:
            await rt._execute_job(job)
            # Reset scheduled_at in DB to allow immediate re-fetch for testing
            # (after _execute_job sets it to future time on failure)
            import aiosqlite
            async with aiosqlite.connect(sm.db_path) as db:
                await db.execute(
                    "UPDATE autonomous_jobs SET scheduled_at = '' WHERE id = ?",
                    (job.id,)
                )
                await db.commit()
    
    # Verify job ended in dead_letter after max_attempts
    import aiosqlite
    async with aiosqlite.connect(sm.db_path) as db:
        async with db.execute(
            "SELECT status, attempts, last_error FROM autonomous_jobs WHERE id = ?",
            (job_id,)
        ) as cursor:
            row = await cursor.fetchone()
            assert row[0] == "dead_letter"
            assert row[1] == 3
            assert "Attempt 3 failed" in row[2]
    
    await rt.stop()


@pytest.mark.asyncio
async def test_idempotency_key(runtime):
    """Test idempotency key prevents duplicate jobs."""
    rt, sm = runtime
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    job_id1 = await rt.enqueue_job("test_type", {"data": "test"}, idempotency_key="unique-key")
    job_id2 = await rt.enqueue_job("test_type", {"data": "test"}, idempotency_key="unique-key")
    
    assert job_id1 == job_id2
    
    import aiosqlite
    async with aiosqlite.connect(sm.db_path) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM autonomous_jobs WHERE idempotency_key = ?",
            ("unique-key",)
        ) as cursor:
            row = await cursor.fetchone()
            assert row[0] == 1
    
    await rt.stop()


@pytest.mark.asyncio
async def test_priority_ordering(runtime):
    """Test jobs are fetched by priority."""
    rt, sm = runtime
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    # Enqueue low priority first
    low_id = await rt.enqueue_job("test", {"p": "low"}, priority=JobPriority.LOW)
    # Enqueue high priority second
    high_id = await rt.enqueue_job("test", {"p": "high"}, priority=JobPriority.HIGH)
    
    # Fetch should return high priority first
    job1 = await rt._fetch_next_job()
    assert job1.id == high_id
    
    job2 = await rt._fetch_next_job()
    assert job2.id == low_id
    
    await rt.stop()


@pytest.mark.asyncio
async def test_global_pause_enforcement(runtime):
    """Test global pause blocks job execution."""
    rt, sm = runtime
    await rt.start(start_worker=False)
    
    # Enable pause (should be default)
    rt.set_pause_all(True)
    assert rt.is_paused()
    
    job_id = await rt.enqueue_job("test_type", {})
    
    # Worker loop should not fetch jobs when paused
    # (we test the pause check directly)
    context = RuntimeContext(rt)
    assert context.is_paused()
    
    # Disable pause
    rt.set_pause_all(False)
    assert not rt.is_paused()
    
    job = await rt._fetch_next_job()
    assert job is not None
    assert job.id == job_id
    
    await rt.stop()


@pytest.mark.asyncio
async def test_audit_logging(runtime):
    """Test audit logging."""
    rt, sm = runtime
    await rt.start(start_worker=False)
    
    await rt.log_audit("worker1", "job1", "test_action", {"detail": "value"}, True, "")
    
    import aiosqlite
    async with aiosqlite.connect(sm.db_path) as db:
        async with db.execute(
            "SELECT worker_id, job_id, action, details_json, success FROM autonomous_audit WHERE job_id = ?",
            ("job1",)
        ) as cursor:
            row = await cursor.fetchone()
            assert row[0] == "worker1"
            assert row[1] == "job1"
            assert row[2] == "test_action"
            import json
            details = json.loads(row[3])
            assert details["detail"] == "value"
            assert row[4] == 1
    
    await rt.stop()


@pytest.mark.asyncio
async def test_stale_lock_recovery(runtime):
    """Test recovery of stale locks."""
    rt, sm = runtime
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    job_id = await rt.enqueue_job("test_type", {})
    job = await rt._fetch_next_job()
    assert job is not None
    assert job.worker_id == rt.worker_id
    
    # Manually expire the lock
    import aiosqlite
    past = "2020-01-01T00:00:00Z"
    async with aiosqlite.connect(sm.db_path) as db:
        await db.execute(
            "UPDATE autonomous_jobs SET lock_expires_at = ? WHERE id = ?",
            (past, job_id)
        )
        await db.commit()
    
    # Recover stale locks
    await rt._recover_stale_locks()
    
    # Job should be pending again
    async with aiosqlite.connect(sm.db_path) as db:
        async with db.execute(
            "SELECT status, worker_id FROM autonomous_jobs WHERE id = ?",
            (job_id,)
        ) as cursor:
            row = await cursor.fetchone()
            assert row[0] == "pending"
            assert row[1] == ""
    
    await rt.stop()


@pytest.mark.asyncio
async def test_scheduled_job(runtime):
    """Test scheduled job execution."""
    rt, sm = runtime
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    # Add a schedule
    import aiosqlite
    now = datetime.now(UTC).isoformat()
    async with aiosqlite.connect(sm.db_path) as db:
        await db.execute(
            """INSERT INTO autonomous_schedule
               (id, name, job_type, payload_json, cron_expression, enabled, next_run_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("sched1", "test_schedule", "scheduled_test", '{"data": "test"}', "0 * * * *", 1, now)
        )
        await db.commit()
    
    class ScheduledHandler(JobHandler):
        @property
        def job_type(self) -> str:
            return "scheduled_test"
        
        async def execute(self, job: Job, context: RuntimeContext) -> dict:
            return {"scheduled": True}
    
    rt.register_handler(ScheduledHandler())
    
    # Process scheduled jobs
    await rt._process_scheduled_jobs()
    
    # Verify job was enqueued
    async with aiosqlite.connect(sm.db_path) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM autonomous_jobs WHERE type = ?",
            ("scheduled_test",)
        ) as cursor:
            row = await cursor.fetchone()
            assert row[0] == 1
    
    await rt.stop()


@pytest.mark.asyncio
async def test_default_mock_handlers(runtime):
    """Test default mock handlers are registered and work."""
    rt, sm = runtime
    
    # Check all default handlers are registered
    assert "discovery" in rt._handlers
    assert "profiling" in rt._handlers
    assert "email_verification" in rt._handlers
    assert "draft_generation" in rt._handlers
    assert "inbox_polling" in rt._handlers
    assert "reply_classification" in rt._handlers
    assert "followup_scheduling" in rt._handlers
    
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    # Test each handler
    job_id = await rt.enqueue_job("discovery", {"limit": 3})
    job = await rt._fetch_next_job()
    await rt._execute_job(job)
    
    import aiosqlite
    async with aiosqlite.connect(sm.db_path) as db:
        async with db.execute(
            "SELECT status, result_json FROM autonomous_jobs WHERE id = ?",
            (job_id,)
        ) as cursor:
            row = await cursor.fetchone()
            assert row[0] == "completed"
            import json
            result = json.loads(row[1])
            assert result["mock"] is True
            assert result["discovered"] == 3
    
    await rt.stop()


@pytest.mark.asyncio
async def test_runtime_stats(runtime):
    """Test runtime statistics."""
    rt, sm = runtime
    await rt.start(start_worker=False)
    rt.set_pause_all(False)
    
    await rt.enqueue_job("test1", {})
    await rt.enqueue_job("test2", {})
    
    stats = rt.get_stats()
    assert stats["worker_id"] == rt.worker_id
    assert stats["running"] is True
    assert stats["mock_mode"] is True
    assert stats["pending"] >= 2
    
    await rt.stop()


# Import datetime for scheduled job test
from datetime import UTC, datetime