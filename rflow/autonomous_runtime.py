"""
Autonomous Runtime Foundation (disabled by default).

Provides the minimal infrastructure for background job processing:
- Persistent job queue with SQLite
- Worker lifecycle management
- Job scheduling with cron-like triggers
- Retry with exponential backoff
- Dead-letter queue
- Idempotency keys
- Restart recovery
- Global pause enforcement
- Audit logging
- Environment isolation with execution boundary validation
- Worker registry with heartbeats
- Runtime lifecycle persistence
- Homeostasis monitoring
- Circuit breakers
- Emergency stop

All integrations are mocked; no real outbound calls are made.
"""

import asyncio
import json
import logging
import math
import os
import sqlite3
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, Callable, Optional

from rflow import storage

logger = logging.getLogger("rflow.autonomous_runtime")


# ── Minimal cron next-run calculator (no external dependency) ──

def _cron_field_values(field: str, min_val: int, max_val: int) -> set[int]:
    """Parse a single cron field into a set of integer values."""
    values: set[int] = set()
    for part in field.split(","):
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if base == "*":
                start, end = min_val, max_val
            elif "-" in base:
                lo, hi = base.split("-", 1)
                start, end = int(lo), int(hi)
            else:
                start = int(base)
                end = max_val
            for v in range(start, end + 1, step):
                values.add(v)
        elif "-" in part:
            lo, hi = part.split("-", 1)
            values.update(range(int(lo), int(hi) + 1))
        elif part == "*":
            values.update(range(min_val, max_val + 1))
        else:
            values.add(int(part))
    return values


def cron_next_run(cron_expression: str, after: datetime) -> datetime:
    """Compute the next cron fire time at or after `after` (UTC).

    Supports standard 5-field cron: minute hour day-of-month month day-of-week.
    Fields may use *, */step, ranges (a-b), and comma lists.
    """
    parts = cron_expression.split()
    if len(parts) != 5:
        raise ValueError(f"invalid cron expression: {cron_expression!r}")

    minutes = _cron_field_values(parts[0], 0, 59)
    hours = _cron_field_values(parts[1], 0, 23)
    doms = _cron_field_values(parts[2], 1, 31)
    months = _cron_field_values(parts[3], 1, 12)
    dows = _cron_field_values(parts[4], 0, 6)  # 0 = Sunday

    # Start searching from the next minute after `after`
    candidate = after.replace(second=0, microsecond=0) + timedelta(minutes=1)

    # Safety cap: search at most 366 days forward
    end = after + timedelta(days=366)
    while candidate <= end:
        # Python weekday: Mon=0..Sun=6 ; Cron dow: Sun=0..Sat=6
        cron_dow = (candidate.weekday() + 1) % 7
        if (
            candidate.minute in minutes
            and candidate.hour in hours
            and candidate.day in doms
            and candidate.month in months
            and cron_dow in dows
        ):
            return candidate
        # Advance to next minute (simple but correct for our cadence)
        candidate += timedelta(minutes=1)

    raise ValueError(f"no next run found for cron: {cron_expression!r}")


class JobStatus(Enum):
    PENDING = "pending"
    SCHEDULED = "scheduled"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"
    CANCELLED = "cancelled"
    QUARANTINED = "quarantined"


class JobPriority(Enum):
    LOW = 0
    NORMAL = 50
    HIGH = 100
    CRITICAL = 200


class RuntimeLifecycleState(Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    DEGRADED = "degraded"
    PAUSING = "pausing"
    PAUSED = "paused"
    STOPPING = "stopping"
    FAILED = "failed"


VALID_LIFECYCLE_TRANSITIONS = {
    RuntimeLifecycleState.STOPPED: {RuntimeLifecycleState.STARTING},
    RuntimeLifecycleState.STARTING: {RuntimeLifecycleState.RUNNING, RuntimeLifecycleState.FAILED},
    RuntimeLifecycleState.RUNNING: {RuntimeLifecycleState.PAUSING, RuntimeLifecycleState.STOPPING, RuntimeLifecycleState.DEGRADED},
    RuntimeLifecycleState.DEGRADED: {RuntimeLifecycleState.RUNNING, RuntimeLifecycleState.PAUSING, RuntimeLifecycleState.STOPPING, RuntimeLifecycleState.FAILED},
    RuntimeLifecycleState.PAUSING: {RuntimeLifecycleState.PAUSED, RuntimeLifecycleState.FAILED},
    RuntimeLifecycleState.PAUSED: {RuntimeLifecycleState.STARTING, RuntimeLifecycleState.STOPPING},
    RuntimeLifecycleState.STOPPING: {RuntimeLifecycleState.STOPPED, RuntimeLifecycleState.FAILED},
    RuntimeLifecycleState.FAILED: {RuntimeLifecycleState.STOPPED},
}


class WorkerStatus(Enum):
    STARTING = "starting"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STALE = "stale"


class CircuitBreakerState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ExecutionGuardError(Exception):
    """Raised when execution guard validation fails."""
    def __init__(self, message: str, job_id: str, reason: str):
        super().__init__(message)
        self.job_id = job_id
        self.reason = reason


class JobLeaseLost(RuntimeError):
    """A worker attempted to change a job it no longer owns."""


@dataclass
class Job:
    """Represents a unit of work in the autonomous runtime."""
    id: str
    type: str
    payload: dict
    status: JobStatus = JobStatus.PENDING
    priority: JobPriority = JobPriority.NORMAL
    idempotency_key: str = ""
    scheduled_at: str = ""
    started_at: str = ""
    completed_at: str = ""
    attempts: int = 0
    max_attempts: int = 3
    last_error: str = ""
    result: dict = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    worker_id: str = ""
    lock_expires_at: str = ""
    claim_token: str = ""
    environment: str = "production"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "payload": self.payload,
            "status": self.status.value,
            "priority": self.priority.value,
            "idempotency_key": self.idempotency_key,
            "scheduled_at": self.scheduled_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "last_error": self.last_error,
            "result": self.result,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "worker_id": self.worker_id,
            "lock_expires_at": self.lock_expires_at,
            "environment": self.environment,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Job":
        return cls(
            id=data["id"],
            type=data["type"],
            payload=json.loads(data.get("payload_json", "{}")),
            status=JobStatus(data["status"]),
            priority=JobPriority(data["priority"]),
            idempotency_key=data.get("idempotency_key", ""),
            scheduled_at=data.get("scheduled_at", ""),
            started_at=data.get("started_at", ""),
            completed_at=data.get("completed_at", ""),
            attempts=data.get("attempts", 0),
            max_attempts=data.get("max_attempts", 3),
            last_error=data.get("last_error", ""),
            result=json.loads(data.get("result_json", "{}")),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
            worker_id=data.get("worker_id", ""),
            lock_expires_at=data.get("lock_expires_at", ""),
            claim_token=data.get("claim_token", ""),
            environment=data.get("environment", "production"),
        )


@dataclass
class AuditEntry:
    """Audit log entry for autonomous runtime actions."""
    id: str
    timestamp: str
    worker_id: str
    job_id: str
    action: str
    details: dict
    success: bool
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "timestamp": self.timestamp,
            "worker_id": self.worker_id,
            "job_id": self.job_id,
            "action": self.action,
            "details": self.details,
            "success": self.success,
            "error": self.error,
        }


@dataclass
class WorkerInfo:
    """Worker registry entry."""
    id: str
    environment: str
    process_id: Optional[int]
    status: WorkerStatus
    current_job_id: str
    last_heartbeat: str
    started_at: str
    last_success_at: Optional[str]
    last_error_at: Optional[str]
    last_error: str
    metadata: dict

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "environment": self.environment,
            "process_id": self.process_id,
            "status": self.status.value,
            "current_job_id": self.current_job_id,
            "last_heartbeat": self.last_heartbeat,
            "started_at": self.started_at,
            "last_success_at": self.last_success_at,
            "last_error_at": self.last_error_at,
            "last_error": self.last_error,
            "metadata": self.metadata,
        }


@dataclass
class CircuitBreaker:
    """Circuit breaker for external dependencies."""
    id: str
    environment: str
    state: CircuitBreakerState
    failure_count: int
    success_count: int
    last_failure_at: Optional[str]
    last_success_at: Optional[str]
    opened_at: Optional[str]
    next_probe_at: Optional[str]
    config: dict

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "environment": self.environment,
            "state": self.state.value,
            "failure_count": self.failure_count,
            "success_count": self.success_count,
            "last_failure_at": self.last_failure_at,
            "last_success_at": self.last_success_at,
            "opened_at": self.opened_at,
            "next_probe_at": self.next_probe_at,
            "config": self.config,
        }


class JobHandler(ABC):
    """Abstract base class for job handlers."""

    @property
    @abstractmethod
    def job_type(self) -> str:
        """The job type this handler processes."""
        pass

    @abstractmethod
    async def execute(self, job: Job, context: "RuntimeContext") -> dict:
        """Execute the job and return result dict."""
        pass

    async def on_retry(self, job: Job, context: "RuntimeContext", attempt: int) -> None:
        """Called before retry attempt."""
        pass

    async def on_failure(self, job: Job, context: "RuntimeContext", error: Exception) -> None:
        """Called when job fails permanently."""
        pass

    async def on_success(self, job: Job, context: "RuntimeContext", result: dict) -> None:
        """Called when job completes successfully."""
        pass


class RuntimeContext:
    """Context provided to job handlers with access to runtime services."""

    def __init__(self, runtime: "AutonomousRuntime"):
        self.runtime = runtime
        self.state = runtime.state
        self.config = runtime.config
        self.mock_mode = runtime.mock_mode

    async def enqueue_job(
        self,
        job_type: str,
        payload: dict,
        *,
        priority: JobPriority = JobPriority.NORMAL,
        idempotency_key: str = "",
        scheduled_at: str = "",
        max_attempts: int = 3,
    ) -> str:
        """Enqueue a new job."""
        return await self.runtime.enqueue_job(
            job_type, payload,
            priority=priority,
            idempotency_key=idempotency_key,
            scheduled_at=scheduled_at,
            max_attempts=max_attempts,
        )

    async def log_audit(
        self,
        job_id: str,
        action: str,
        details: dict,
        success: bool = True,
        error: str = "",
        environment: str = "production",
    ) -> None:
        """Log an audit entry."""
        await self.runtime.log_audit(
            self.runtime.worker_id, job_id, action, details, success, error, environment
        )

    def is_paused(self) -> bool:
        """Check if global pause is active."""
        return self.runtime.is_paused()


class HomeostasisEngine:
    """
    Centralized health monitoring and homeostasis maintenance.

    Monitors runtime health, worker health, resource usage, budgets,
    and circuit breakers. Produces audit events for dashboard visibility.
    """

    def __init__(self, runtime: "AutonomousRuntime"):
        self.runtime = runtime
        self.state = runtime.state
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self.check_interval = 30.0  # seconds

        # Thresholds
        self.worker_stale_threshold = 120  # seconds
        self.queue_depth_warning = 100
        self.queue_depth_critical = 500
        self.failed_job_threshold = 10
        self.retry_rate_threshold = 0.5  # 50% of jobs retrying

    async def start(self) -> None:
        """Start the homeostasis monitoring loop."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._monitoring_loop())
        logger.info("Homeostasis engine started")

    async def stop(self) -> None:
        """Stop the homeostasis monitoring loop."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Homeostasis engine stopped")

    async def _monitoring_loop(self) -> None:
        """Main monitoring loop."""
        while self._running:
            try:
                await self._run_health_checks()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Homeostasis monitoring error: {e}")
            await asyncio.sleep(self.check_interval)

    async def _run_health_checks(self) -> None:
        """Run all health checks and emit events."""
        now = datetime.now(UTC).isoformat()

        # 1. Runtime lifecycle state
        await self._check_runtime_state()

        # 2. Worker health
        await self._check_worker_health()

        # 3. Queue health
        await self._check_queue_health()

        # 4. Budget health (via CostControlManager)
        await self._check_budget_health()

        # 5. Circuit breaker health
        await self._check_circuit_breakers()

        # Update runtime state last_health_check
        await self._update_runtime_health_check(now)

    async def _check_runtime_state(self) -> None:
        """Check runtime lifecycle state."""
        runtime_state = await self._get_runtime_state()
        if not runtime_state:
            return

        # Check if runtime is in a healthy state
        lifecycle = runtime_state.get("lifecycle_state", "UNKNOWN")
        if lifecycle == RuntimeLifecycleState.FAILED.value:
            await self._emit_event(
                "runtime_failed",
                "CRITICAL",
                {"lifecycle_state": lifecycle, "reason": "Runtime entered FAILED state"}
            )
        elif lifecycle == RuntimeLifecycleState.DEGRADED.value:
            await self._emit_event(
                "runtime_degraded",
                "WARNING",
                {"lifecycle_state": lifecycle, "reason": "Runtime degraded"}
            )
        elif lifecycle == RuntimeLifecycleState.PAUSED.value:
            await self._emit_event(
                "runtime_paused",
                "INFO",
                {"lifecycle_state": lifecycle}
            )

    async def _check_worker_health(self) -> None:
        """Check worker heartbeats and detect stale workers."""
        now = datetime.now(UTC)
        workers = await self._get_active_workers()

        for worker in workers:
            last_heartbeat_str = worker.get("last_heartbeat")
            if not last_heartbeat_str:
                continue

            try:
                last_heartbeat = datetime.fromisoformat(last_heartbeat_str.replace('Z', '+00:00'))
                age_seconds = (now - last_heartbeat).total_seconds()

                if age_seconds > self.worker_stale_threshold:
                    # Worker is stale
                    await self._emit_event(
                        "worker_stale",
                        "WARNING",
                        {
                            "worker_id": worker["id"],
                            "environment": worker["environment"],
                            "stale_seconds": int(age_seconds),
                            "current_job_id": worker.get("current_job_id"),
                        }
                    )

                    # Update worker status to STALE
                    await self._update_worker_status(worker["id"], WorkerStatus.STALE)

            except Exception as e:
                logger.error(f"Error checking worker {worker['id']} heartbeat: {e}")

    async def _check_queue_health(self) -> None:
        """Check job queue depth and processing latency."""
        stats = await self._get_queue_stats()

        pending = stats.get("pending", 0) + stats.get("scheduled", 0)
        running = stats.get("running", 0)
        failed = stats.get("failed", 0) + stats.get("dead_letter", 0)
        quarantined = stats.get("quarantined", 0)

        # Queue depth warnings
        if pending >= self.queue_depth_critical:
            await self._emit_event(
                "queue_critical",
                "CRITICAL",
                {"pending_jobs": pending, "threshold": self.queue_depth_critical}
            )
        elif pending >= self.queue_depth_warning:
            await self._emit_event(
                "queue_warning",
                "WARNING",
                {"pending_jobs": pending, "threshold": self.queue_depth_warning}
            )

        # Failed job rate
        total = pending + running + stats.get("completed", 0) + failed
        if total > 0 and failed / total > self.retry_rate_threshold:
            await self._emit_event(
                "high_failure_rate",
                "WARNING",
                {"failed": failed, "total": total, "rate": failed / total}
            )

        # Quarantined jobs
        if quarantined > 0:
            await self._emit_event(
                "jobs_quarantined",
                "WARNING",
                {"quarantined_count": quarantined}
            )

    async def _check_budget_health(self) -> None:
        """Check budget status via CostControlManager."""
        try:
            from rflow.ai_cost_control import CostControlManager
            cost_manager = CostControlManager(self.state)

            activation = await cost_manager.get_activation_state()
            if activation.state == "exhausted":
                await self._emit_event(
                    "budget_exhausted",
                    "CRITICAL",
                    {"reason": activation.reason}
                )
            elif activation.state == "blocked":
                await self._emit_event(
                    "budget_blocked",
                    "WARNING",
                    {"reason": activation.reason}
                )

            # Check remaining budget
            remaining = await cost_manager.get_remaining()
            if remaining.get("hard_stopped"):
                await self._emit_event(
                    "hard_budget_limit",
                    "CRITICAL",
                    {"activation_state": activation.state}
                )

        except Exception as e:
            logger.debug(f"Budget health check failed (may not be configured): {e}")

    async def _check_circuit_breakers(self) -> None:
        """Check circuit breaker states."""
        breakers = await self._get_circuit_breakers()

        for breaker in breakers:
            if breaker["state"] == CircuitBreakerState.OPEN.value:
                await self._emit_event(
                    "circuit_breaker_open",
                    "WARNING",
                    {
                        "breaker_id": breaker["id"],
                        "environment": breaker["environment"],
                        "failure_count": breaker["failure_count"],
                        "opened_at": breaker["opened_at"],
                        "next_probe_at": breaker["next_probe_at"],
                    }
                )
            elif breaker["state"] == CircuitBreakerState.HALF_OPEN.value:
                await self._emit_event(
                    "circuit_breaker_half_open",
                    "INFO",
                    {
                        "breaker_id": breaker["id"],
                        "environment": breaker["environment"],
                        "next_probe_at": breaker["next_probe_at"],
                    }
                )

    async def _emit_event(
        self,
        event_type: str,
        severity: str,
        details: dict,
        resolved: bool = False,
    ) -> None:
        """Emit a homeostasis event to the database."""
        event_id = f"hevent_{uuid.uuid4().hex[:24]}"
        now = datetime.now(UTC).isoformat()
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                """INSERT INTO homeostasis_events
                   (id, timestamp, environment, event_type, severity, details_json, resolved, resolved_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    event_id, now, self.runtime.worker_environment,
                    event_type, severity, json.dumps(details),
                    int(resolved), now if resolved else ""
                )
            )
            await db.commit()

        logger.log(
            logging.WARNING if severity in ("WARNING", "CRITICAL") else logging.INFO,
            f"Homeostasis event: {event_type} [{severity}] - {details}"
        )

    async def _get_runtime_state(self) -> Optional[dict]:
        """Get current runtime state from database."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM runtime_state WHERE environment = ?",
                (self.runtime.worker_environment,)
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def _update_runtime_health_check(self, timestamp: str) -> None:
        """Update runtime state last_health_check timestamp."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                "UPDATE runtime_state SET last_health_check = ? WHERE environment = ?",
                (timestamp, self.runtime.worker_environment)
            )
            await db.commit()

    async def _get_active_workers(self) -> list[dict]:
        """Get all active workers for this environment."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT * FROM worker_registry
                   WHERE environment = ? AND status != ?""",
                (self.runtime.worker_environment, WorkerStatus.STOPPING.value)
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]

    async def _update_worker_status(self, worker_id: str, status: WorkerStatus) -> None:
        """Update worker status in registry."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                "UPDATE worker_registry SET status = ? WHERE id = ? AND environment = ?",
                (status.value, worker_id, self.runtime.worker_environment)
            )
            await db.commit()

    async def _get_queue_stats(self) -> dict:
        """Get job queue statistics."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT status, COUNT(*) as count
                   FROM autonomous_jobs
                   WHERE environment = ?
                   GROUP BY status""",
                (self.runtime.worker_environment,)
            ) as cursor:
                rows = await cursor.fetchall()
                return {row["status"]: row["count"] for row in rows}

    async def _get_circuit_breakers(self) -> list[dict]:
        """Get all circuit breakers for this environment."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM circuit_breakers WHERE environment = ?",
                (self.runtime.worker_environment,)
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]


class CircuitBreakerManager:
    """
    Manages circuit breakers for external dependencies.

    States: CLOSED (normal), OPEN (failing), HALF_OPEN (probing recovery)
    """

    def __init__(self, runtime: "AutonomousRuntime"):
        self.runtime = runtime
        self.state = runtime.state

        # Default configuration
        self.default_config = {
            "failure_threshold": 5,      # failures before opening
            "success_threshold": 2,      # successes in half-open before closing
            "timeout_seconds": 60,       # time before half-open probe
            "half_open_max_calls": 3,    # max concurrent calls in half-open
        }

    async def record_success(self, breaker_id: str, *, job: Job | None = None) -> None:
        """Record a successful call."""
        await self._update_breaker(breaker_id, success=True, job=job)

    async def record_failure(
        self, breaker_id: str, error: str = "", *, job: Job | None = None,
    ) -> None:
        """Record a failed call."""
        await self._update_breaker(breaker_id, success=False, error=error, job=job)

    async def _update_breaker(
        self, breaker_id: str, success: bool, error: str = "", job: Job | None = None,
    ) -> None:
        """Update circuit breaker state based on call result."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            postgres = storage.manages_schema(self.state.db_path)
            if not postgres:
                await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """INSERT INTO circuit_breakers
                   (id, environment, state, failure_count, success_count,
                    last_failure_at, last_success_at, config_json)
                   VALUES (?, ?, ?, 0, 0, NULL, NULL, ?)
                    ON CONFLICT(id, environment) DO NOTHING""",
                (breaker_id, self.runtime.worker_environment,
                 CircuitBreakerState.CLOSED.value, json.dumps(self.default_config)),
            )
            lock_clause = " FOR UPDATE" if postgres else ""
            async with db.execute(
                f"SELECT * FROM circuit_breakers WHERE id = ? AND environment = ?{lock_clause}",
                (breaker_id, self.runtime.worker_environment)
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                raise RuntimeError("Circuit breaker could not be initialized")
            if postgres:
                async with db.execute("SELECT clock_timestamp()") as cursor:
                    clock = (await cursor.fetchone())[0].astimezone(UTC)
            else:
                clock = datetime.now(UTC)
            now = clock.isoformat()
            breaker = dict(row)
            config = json.loads(breaker.get("config_json", "{}"))
            state = CircuitBreakerState(breaker["state"])
            failure_count = breaker["failure_count"]
            success_count = breaker["success_count"]
            probe_job_id = breaker["probe_job_id"]
            probe_claim_token = breaker["probe_claim_token"]
            if state == CircuitBreakerState.HALF_OPEN:
                if (job is None or not job.claim_token or job.id != probe_job_id
                        or job.claim_token != probe_claim_token):
                    logger.warning("Ignoring result from a stale circuit-breaker probe: %s", breaker_id)
                    await db.commit()
                    return
                if not await self._active_probe(
                    db, job.id, job.claim_token, clock, allow_completed=True,
                ):
                    logger.warning("Ignoring expired circuit-breaker probe: %s", breaker_id)
                    await db.commit()
                    return
                probe_job_id = ""
                probe_claim_token = ""
            elif state == CircuitBreakerState.OPEN and success:
                await db.commit()
                return

            if success:
                if state == CircuitBreakerState.HALF_OPEN:
                    success_count += 1
                    if success_count >= config.get("success_threshold", 2):
                        # Close the circuit
                        state = CircuitBreakerState.CLOSED
                        failure_count = 0
                        success_count = 0
                else:
                    # In CLOSED state, reset failure count on success
                    failure_count = max(0, failure_count - 1)

                await db.execute(
                    """UPDATE circuit_breakers SET
                       state = ?, failure_count = ?, success_count = ?,
                       last_success_at = ?, probe_job_id = ?, probe_claim_token = ?
                       WHERE id = ? AND environment = ?""",
                    (state.value, failure_count, success_count, now, probe_job_id, probe_claim_token,
                     breaker_id, self.runtime.worker_environment)
                )
            else:
                failure_count += 1
                success_count = 0

                if state == CircuitBreakerState.CLOSED:
                    if failure_count >= config.get("failure_threshold", 5):
                        state = CircuitBreakerState.OPEN
                        opened_at = now
                        next_probe_at = (
                            clock + timedelta(seconds=config.get("timeout_seconds", 60))
                        ).isoformat()
                    else:
                        opened_at = breaker.get("opened_at")
                        next_probe_at = breaker.get("next_probe_at")
                elif state == CircuitBreakerState.HALF_OPEN:
                    # Any failure in half-open reopens the circuit
                    state = CircuitBreakerState.OPEN
                    opened_at = now
                    next_probe_at = (
                        clock + timedelta(seconds=config.get("timeout_seconds", 60))
                    ).isoformat()
                else:
                    opened_at = breaker.get("opened_at")
                    next_probe_at = breaker.get("next_probe_at")

                await db.execute(
                    """UPDATE circuit_breakers SET
                       state = ?, failure_count = ?, success_count = ?,
                       last_failure_at = ?, opened_at = ?, next_probe_at = ?,
                       probe_job_id = ?, probe_claim_token = ?
                       WHERE id = ? AND environment = ?""",
                    (state.value, failure_count, success_count, now,
                     opened_at, next_probe_at, probe_job_id, probe_claim_token,
                     breaker_id, self.runtime.worker_environment)
                )

            await db.commit()

    async def can_execute(self, breaker_id: str, *, job: Job | None = None) -> tuple[bool, str]:
        """
        Check if execution is allowed for this breaker.

        Returns (allowed, reason).
        """
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            postgres = storage.manages_schema(self.state.db_path)
            if not postgres:
                await db.execute("BEGIN IMMEDIATE")
            lock = " FOR UPDATE" if postgres else ""
            async with db.execute(
                f"SELECT * FROM circuit_breakers WHERE id = ? AND environment = ?{lock}",
                (breaker_id, self.runtime.worker_environment)
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                return True, "no_breaker"
            breaker = dict(row)
            state = CircuitBreakerState(breaker["state"])
            if state == CircuitBreakerState.CLOSED:
                return True, "closed"
            if postgres:
                async with db.execute("SELECT clock_timestamp()") as cursor:
                    now = (await cursor.fetchone())[0].astimezone(UTC)
            else:
                now = datetime.now(UTC)
            if state == CircuitBreakerState.OPEN:
                try:
                    probe_time = datetime.fromisoformat(
                        (breaker.get("next_probe_at") or "").replace("Z", "+00:00")
                    )
                    if probe_time.tzinfo is None:
                        raise ValueError("Probe time has no timezone")
                except (TypeError, ValueError, AttributeError):
                    logger.error("Circuit breaker %s has an invalid probe time", breaker_id)
                    return False, "invalid_probe_time"
                if now < probe_time:
                    return False, "circuit_open"
            elif state != CircuitBreakerState.HALF_OPEN:
                return False, "unknown_state"
            if job is None or not job.claim_token:
                return False, "probe_claim_required"
            if not await self._active_probe(db, job.id, job.claim_token, now):
                return False, "probe_claim_expired"
            existing_id = breaker["probe_job_id"]
            existing_token = breaker["probe_claim_token"]
            if existing_id and existing_token:
                if (existing_id, existing_token) == (job.id, job.claim_token):
                    return True, "half_open_probe"
                if await self._active_probe(
                    db, existing_id, existing_token, now, allow_completed=True,
                ):
                    return False, "probe_in_progress"
            await db.execute(
                """UPDATE circuit_breakers SET
                   state = ?, probe_job_id = ?, probe_claim_token = ?
                   WHERE id = ? AND environment = ?""",
                (CircuitBreakerState.HALF_OPEN.value, job.id, job.claim_token,
                 breaker_id, self.runtime.worker_environment)
            )
            await db.commit()
        if state == CircuitBreakerState.OPEN:
            await self.runtime.log_audit(
                self.runtime.worker_id, breaker_id, "circuit_breaker_half_open",
                {"breaker_id": breaker_id}, True, "", self.runtime.worker_environment
            )
        return True, "half_open_probe"

    async def _active_probe(
        self, db, job_id: str, token: str, now: datetime, *, allow_completed: bool = False,
    ) -> bool:
        statuses = ("running", "completed") if allow_completed else ("running", "running")
        async with db.execute(
            """SELECT lock_expires_at FROM autonomous_jobs
               WHERE id=? AND environment=? AND status IN (?, ?) AND claim_token=?""",
            (job_id, self.runtime.worker_environment, *statuses, token),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return False
        try:
            expires = datetime.fromisoformat((row[0] or "").replace("Z", "+00:00"))
            return expires.tzinfo is not None and expires > now
        except (TypeError, ValueError, AttributeError):
            logger.error("Circuit-breaker probe has an invalid job lease")
            return False

    async def get_breaker_state(self, breaker_id: str) -> Optional[dict]:
        """Get current breaker state."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM circuit_breakers WHERE id = ? AND environment = ?",
                (breaker_id, self.runtime.worker_environment)
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None


class AutonomousRuntime:
    """
    Minimal autonomous runtime foundation.

    Disabled by default - must be explicitly enabled via config.
    All external integrations are mocked.
    """

    VALID_ENVIRONMENTS = ("production", "demo", "test")

    def __init__(
        self,
        state,
        config,
        *,
        mock_mode: bool = True,
        worker_id: str = "",
        poll_interval: float = 5.0,
        lock_ttl: float = 300.0,
    ):
        if not math.isfinite(lock_ttl) or lock_ttl <= 0:
            raise ValueError("lock_ttl must be a positive finite duration")
        self.state = state
        self.config = config
        self.mock_mode = mock_mode
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.poll_interval = poll_interval
        self.lock_ttl = lock_ttl

        # Worker environment is derived from state
        self.worker_environment = getattr(state, "environment", "production")
        if self.worker_environment not in self.VALID_ENVIRONMENTS:
            logger.warning(f"Unknown environment '{self.worker_environment}', defaulting to 'production'")
            self.worker_environment = "production"

        self._handlers: dict[str, JobHandler] = {}
        self._running = False
        self._worker_task: asyncio.Task | None = None
        self._scheduler_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._homeostasis: Optional[HomeostasisEngine] = None
        self._circuit_breaker_manager: Optional[CircuitBreakerManager] = None
        self._pause_all = False  # Default to running for production operation
        self._emergency_stop = False
        self._emergency_stop_lock = asyncio.Lock()
        self._lifecycle_state = RuntimeLifecycleState.STOPPED
        self.worker_stale_threshold = 120  # seconds (used by health checks)

        # Initialize database tables
        self._init_db()

    @property
    def mock_mode(self) -> bool:
        return self._mock_mode

    @mock_mode.setter
    def mock_mode(self, value: bool) -> None:
        if str(self.state.db_path).startswith("pg:") and not value:
            raise RuntimeError("PostgreSQL autonomous runtime requires mock mode")
        self._mock_mode = value

    def _init_db(self) -> None:
        """Initialize job queue and audit tables."""
        if storage.manages_schema(self.state.db_path):
            return
        import sqlite3
        conn = sqlite3.connect(self.state.db_path)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS autonomous_jobs (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                priority INTEGER NOT NULL DEFAULT 50,
                idempotency_key TEXT DEFAULT '',
                scheduled_at TEXT DEFAULT '',
                started_at TEXT DEFAULT '',
                completed_at TEXT DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                last_error TEXT DEFAULT '',
                result_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                worker_id TEXT DEFAULT '',
                lock_expires_at TEXT DEFAULT '',
                claim_token TEXT NOT NULL DEFAULT '',
                environment TEXT NOT NULL DEFAULT 'production'
            );
            CREATE INDEX IF NOT EXISTS idx_autonomous_jobs_status_priority
                ON autonomous_jobs(status, priority DESC, scheduled_at);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_autonomous_jobs_idempotency
                ON autonomous_jobs(idempotency_key, environment) WHERE idempotency_key != '';
            CREATE INDEX IF NOT EXISTS idx_autonomous_jobs_worker
                ON autonomous_jobs(worker_id);
            CREATE INDEX IF NOT EXISTS idx_autonomous_jobs_environment
                ON autonomous_jobs(environment);

            CREATE TABLE IF NOT EXISTS autonomous_audit (
                id TEXT PRIMARY KEY,
                timestamp TEXT NOT NULL,
                worker_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                action TEXT NOT NULL,
                details_json TEXT DEFAULT '{}',
                success INTEGER NOT NULL DEFAULT 1,
                error TEXT DEFAULT '',
                environment TEXT NOT NULL DEFAULT 'production'
            );
            CREATE INDEX IF NOT EXISTS idx_autonomous_audit_job
                ON autonomous_audit(job_id);
            CREATE INDEX IF NOT EXISTS idx_autonomous_audit_worker
                ON autonomous_audit(worker_id);
            CREATE INDEX IF NOT EXISTS idx_autonomous_audit_timestamp
                ON autonomous_audit(timestamp);
            CREATE INDEX IF NOT EXISTS idx_autonomous_audit_environment
                ON autonomous_audit(environment);

            CREATE TABLE IF NOT EXISTS autonomous_schedule (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                job_type TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                cron_expression TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                next_run_at TEXT DEFAULT '',
                last_run_at TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                environment TEXT NOT NULL DEFAULT 'production'
            );
            CREATE INDEX IF NOT EXISTS idx_autonomous_schedule_enabled
                ON autonomous_schedule(enabled) WHERE enabled = 1;
            CREATE INDEX IF NOT EXISTS idx_autonomous_schedule_environment
                ON autonomous_schedule(environment);
            CREATE INDEX IF NOT EXISTS idx_autonomous_schedule_next_run
                ON autonomous_schedule(next_run_at) WHERE next_run_at != '';
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(autonomous_jobs)")}
        if "claim_token" not in columns:
            conn.execute("ALTER TABLE autonomous_jobs ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''")
        conn.commit()
        conn.close()

    def register_handler(self, handler: JobHandler) -> None:
        """Register a job handler for a specific job type."""
        if (storage.manages_schema(self.state.db_path)
                and not self._is_builtin_mock_handler(handler)):
            raise RuntimeError("PostgreSQL autonomous runtime only permits built-in mock handlers")
        self._handlers[handler.job_type] = handler
        logger.info(f"Registered handler for job type: {handler.job_type}")

    @staticmethod
    def _is_builtin_mock_handler(handler: JobHandler) -> bool:
        return type(handler) in (
            MockDiscoveryHandler, MockProfilingHandler, MockEmailVerificationHandler,
            MockDraftGenerationHandler, MockInboxPollingHandler,
            MockReplyClassificationHandler, MockFollowupHandler,
        )

    async def add_schedule(
        self,
        name: str,
        job_type: str,
        payload: dict,
        cron_expression: str,
        enabled: bool = True,
        environment: str = "production",
    ) -> str:
        """Add a cron-like schedule for recurring jobs."""
        if environment not in self.VALID_ENVIRONMENTS:
            raise ValueError(f"Invalid environment: {environment}. Must be one of {self.VALID_ENVIRONMENTS}")

        import aiosqlite
        now = datetime.now(UTC)
        next_run = cron_next_run(cron_expression, now)
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_schedule
                   (id, name, job_type, payload_json, cron_expression, enabled, environment, next_run_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                     job_type = excluded.job_type,
                     payload_json = excluded.payload_json,
                     cron_expression = excluded.cron_expression,
                     enabled = excluded.enabled,
                     next_run_at = excluded.next_run_at""",
                (
                    f"sched_{uuid.uuid4().hex[:24]}",
                    name,
                    job_type,
                    json.dumps(payload),
                    cron_expression,
                    int(enabled),
                    environment,
                    next_run.isoformat(),
                ),
            )
            await db.commit()

        logger.info(f"Added schedule '{name}' for job type '{job_type}' with cron '{cron_expression}'")
        return name

    def set_pause_all(self, paused: bool) -> None:
        """Set global pause state (safety lock)."""
        self._pause_all = paused
        logger.info(f"Global pause set to: {paused}")

    def is_paused(self) -> bool:
        """Check if global pause is active."""
        return self._pause_all

    async def set_emergency_stop(self, stopped: bool, reason: str = "", actor: str = "") -> None:
        """Set emergency stop state (persists across restarts)."""
        async with self._emergency_stop_lock:
            if stopped:
                self._emergency_stop = True
                self._lifecycle_state = RuntimeLifecycleState.FAILED
            await self._persist_emergency_stop(stopped, reason, actor)
            if not stopped:
                self._emergency_stop = False
                if self._lifecycle_state == RuntimeLifecycleState.FAILED:
                    self._lifecycle_state = RuntimeLifecycleState.STOPPED
        logger.warning(f"Emergency stop set to: {stopped} (reason: {reason}, actor: {actor})")

    async def _persist_emergency_stop(self, stopped: bool, reason: str, actor: str) -> None:
        """Persist emergency stop state to database."""
        now = datetime.now(UTC).isoformat()
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            cursor = await db.execute(
                """UPDATE runtime_state SET
                   emergency_stop = ?,
                   emergency_stop_reason = ?,
                   emergency_stop_actor = ?,
                   emergency_stop_at = ?,
                   lifecycle_state = ?
                   WHERE environment = ?""",
                (
                    int(stopped), reason, actor,
                    now if stopped else None,
                    RuntimeLifecycleState.FAILED.value if stopped else RuntimeLifecycleState.STOPPED.value,
                    self.worker_environment
                )
            )
            if cursor.rowcount != 1:
                await db.rollback()
                raise RuntimeError("Emergency stop state could not be persisted")
            await db.commit()

    async def _load_emergency_stop(self) -> None:
        """Load emergency stop state from database on startup."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT emergency_stop FROM runtime_state WHERE environment = ?",
                (self.worker_environment,)
            ) as cursor:
                row = await cursor.fetchone()
                if row and row["emergency_stop"]:
                    self._emergency_stop = True
                    self._lifecycle_state = RuntimeLifecycleState.FAILED
                    logger.warning(f"Emergency stop loaded from database for environment {self.worker_environment}")

    async def _shared_emergency_stop(self) -> bool:
        async with storage.connect(self.state.db_path) as db:
            row = await (await db.execute(
                "SELECT emergency_stop FROM runtime_state WHERE environment=?",
                (self.worker_environment,),
            )).fetchone()
        if not row or row[0] not in (0, 1):
            raise RuntimeError("Emergency stop state is missing or invalid")
        return row[0] == 1

    async def _set_lifecycle_state(self, new_state: RuntimeLifecycleState) -> bool:
        """Transition runtime lifecycle state with validation."""
        current = self._lifecycle_state

        if new_state not in VALID_LIFECYCLE_TRANSITIONS.get(current, set()):
            logger.error(f"Invalid lifecycle transition: {current.value} -> {new_state.value}")
            return False

        self._lifecycle_state = new_state

        # Persist to database
        now = datetime.now(UTC).isoformat()
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            update_fields = ["lifecycle_state = ?"]
            params = [new_state.value]

            if new_state == RuntimeLifecycleState.STARTING:
                update_fields.append("started_at = ?")
                params.append(now)
            elif new_state == RuntimeLifecycleState.PAUSED:
                update_fields.append("paused_at = ?")
                params.append(now)
            elif new_state == RuntimeLifecycleState.STOPPED:
                update_fields.append("stopped_at = ?")
                params.append(now)

            params.append(self.worker_environment)

            await db.execute(
                f"UPDATE runtime_state SET {', '.join(update_fields)} WHERE environment = ?",
                params
            )
            await db.commit()

        logger.info(f"Runtime lifecycle state: {current.value} -> {new_state.value}")
        return True

    async def _register_worker(self) -> None:
        """Register this worker in the worker registry."""
        now = datetime.now(UTC).isoformat()
        pid = os.getpid()

        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                """INSERT INTO worker_registry
                   (id, environment, process_id, status, current_job_id,
                    last_heartbeat, started_at, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id, environment) DO UPDATE SET
                     process_id = excluded.process_id,
                     status = excluded.status,
                     last_heartbeat = excluded.last_heartbeat,
                     metadata_json = excluded.metadata_json""",
                (
                    self.worker_id, self.worker_environment, pid,
                    WorkerStatus.STARTING.value, "",
                    now, now, json.dumps({"runtime_version": "4.3"})
                )
            )
            await db.commit()

        logger.info(f"Worker {self.worker_id} registered (PID: {pid})")

    async def _deregister_worker(self) -> None:
        """Deregister this worker from the registry."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                "UPDATE worker_registry SET status = ? WHERE id = ? AND environment = ?",
                (WorkerStatus.STOPPING.value, self.worker_id, self.worker_environment)
            )
            await db.commit()

        logger.info(f"Worker {self.worker_id} deregistered")

    async def _heartbeat(self) -> None:
        """Update worker heartbeat."""
        now = datetime.now(UTC).isoformat()

        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                """UPDATE worker_registry SET
                   last_heartbeat = ?,
                   status = ?,
                   current_job_id = ?
                   WHERE id = ? AND environment = ?""",
                (
                    now,
                    WorkerStatus.HEALTHY.value if not self._pause_all else WorkerStatus.DEGRADED.value,
                    "",  # current_job_id would be set during job execution
                    self.worker_id, self.worker_environment
                )
            )
            await db.commit()

    async def _heartbeat_loop(self) -> None:
        """Heartbeat loop."""
        logger.info(f"Heartbeat loop started for worker {self.worker_id}")

        while self._running:
            try:
                await self._heartbeat()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Heartbeat error: {e}")
            await asyncio.sleep(10)  # Heartbeat every 10 seconds

        logger.info(f"Heartbeat loop stopped for worker {self.worker_id}")

    async def enqueue_job(
        self,
        job_type: str,
        payload: dict,
        *,
        priority: JobPriority = JobPriority.NORMAL,
        idempotency_key: str = "",
        scheduled_at: str = "",
        max_attempts: int = 3,
        environment: str = "production",
    ) -> str:
        """Add a job to the queue."""
        # Validate environment
        if environment not in self.VALID_ENVIRONMENTS:
            raise ValueError(f"Invalid environment: {environment}. Must be one of {self.VALID_ENVIRONMENTS}")

        job = Job(
            id=f"job_{uuid.uuid4().hex[:24]}",
            type=job_type,
            payload=payload,
            priority=priority,
            idempotency_key=idempotency_key,
            scheduled_at=scheduled_at,
            max_attempts=max_attempts,
            status=JobStatus.SCHEDULED if scheduled_at else JobStatus.PENDING,
            environment=environment,
        )

        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            async with db.execute(
                    """INSERT INTO autonomous_jobs
                       (id, type, payload_json, status, priority, idempotency_key,
                        scheduled_at, max_attempts, created_at, updated_at, environment)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(idempotency_key, environment)
                       WHERE idempotency_key != '' DO NOTHING RETURNING id""",
                    (
                        job.id, job.type, json.dumps(job.payload), job.status.value,
                        job.priority.value, job.idempotency_key, job.scheduled_at,
                        job.max_attempts, job.created_at, job.updated_at, job.environment,
                    )
            ) as cursor:
                inserted = await cursor.fetchone()
            if not inserted:
                async with db.execute(
                    "SELECT id FROM autonomous_jobs WHERE idempotency_key = ? AND environment = ?",
                    (idempotency_key, environment),
                ) as cursor:
                    existing = await cursor.fetchone()
                if not existing:
                    raise RuntimeError("The idempotent job conflict could not be resolved")
                return existing[0]
            await db.commit()

        logger.info(f"Enqueued job {job.id} of type {job_type} for environment {environment}")
        return job.id

    async def log_audit(
        self,
        worker_id: str,
        job_id: str,
        action: str,
        details: dict,
        success: bool = True,
        error: str = "",
        environment: str = "production",
    ) -> None:
        """Log an audit entry."""
        entry = AuditEntry(
            id=f"audit_{uuid.uuid4().hex[:24]}",
            timestamp=datetime.now(UTC).isoformat(),
            worker_id=worker_id,
            job_id=job_id,
            action=action,
            details=details,
            success=success,
            error=error,
        )

        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                """INSERT INTO autonomous_audit
                   (id, timestamp, worker_id, job_id, action, details_json, success, error, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    entry.id, entry.timestamp, entry.worker_id, entry.job_id,
                    entry.action, json.dumps(entry.details), int(entry.success), entry.error,
                    environment,
                )
            )
            await db.commit()

    async def _fetch_next_job(self) -> Job | None:
        """Fetch the next available job using atomic claim."""
        import aiosqlite
        claim_token = uuid.uuid4().hex

        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            postgres = storage.manages_schema(self.state.db_path)
            if postgres:
                async with db.execute("SELECT clock_timestamp()") as cursor:
                    clock = (await cursor.fetchone())[0].astimezone(UTC)
            else:
                clock = datetime.now(UTC)
            now = clock.isoformat()
            lock_expires_iso = (clock + timedelta(seconds=self.lock_ttl)).isoformat()
            lock_clause = " FOR UPDATE SKIP LOCKED" if postgres else ""
            async with db.execute(
                f"""UPDATE autonomous_jobs SET
                    status = 'running',
                    worker_id = ?,
                    claim_token = ?,
                    started_at = ?,
                    lock_expires_at = ?,
                    updated_at = ?
                    WHERE id = (
                        SELECT id FROM autonomous_jobs
                        WHERE status IN ('pending', 'scheduled')
                          AND environment = ?
                          AND (scheduled_at = '' OR scheduled_at <= ?)
                          AND (worker_id = '' OR lock_expires_at = '' OR lock_expires_at <= ?)
                        ORDER BY priority DESC, created_at ASC
                        LIMIT 1{lock_clause}
                    )
                    RETURNING *""",
                (self.worker_id, claim_token, now, lock_expires_iso, now,
                 self.worker_environment, now, now)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return None

                await db.commit()
                job = Job.from_dict(dict(row))
                return job

    async def _renew_job_claim(self, job: Job) -> bool:
        """Renew a live claim without reviving an expired or replaced claim."""
        async with storage.connect(self.state.db_path) as db:
            postgres = storage.manages_schema(self.state.db_path)
            if postgres:
                async with db.execute(
                    "SELECT id FROM autonomous_jobs WHERE id=? FOR UPDATE", (job.id,)
                ) as cursor:
                    await cursor.fetchone()
                async with db.execute("SELECT clock_timestamp()") as cursor:
                    clock = (await cursor.fetchone())[0].astimezone(UTC)
                unexpired = "NULLIF(lock_expires_at, '')::timestamptz > clock_timestamp()"
            else:
                await db.execute("BEGIN IMMEDIATE")
                clock = datetime.now(UTC)
                unexpired = "julianday(lock_expires_at) > julianday('now')"
            expires = (clock + timedelta(seconds=self.lock_ttl)).isoformat()
            cursor = await db.execute(
                f"""UPDATE autonomous_jobs SET lock_expires_at=?,updated_at=?
                    WHERE id=? AND environment=? AND status='running'
                      AND worker_id=? AND claim_token=? AND {unexpired}""",
                (expires, clock.isoformat(), job.id, job.environment,
                 self.worker_id, job.claim_token),
            )
            renewed = cursor.rowcount == 1
            await db.commit()
            return renewed

    async def _execute_with_lease(self, handler: JobHandler, job: Job, context: RuntimeContext):
        async def renew():
            while True:
                await asyncio.sleep(max(0.05, self.lock_ttl / 3))
                if not await self._renew_job_claim(job):
                    raise JobLeaseLost(f"Job {job.id} lost its claim")

        work = asyncio.create_task(handler.execute(job, context))
        renewal = asyncio.create_task(renew())
        try:
            done, _ = await asyncio.wait((work, renewal), return_when=asyncio.FIRST_COMPLETED)
            if renewal in done:
                await renewal
            return await work
        finally:
            for task in (work, renewal):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, renewal, return_exceptions=True)

    async def _validate_execution_boundary(self, job: Job) -> None:
        """
        Centralized execution guard: re-validate job against persisted state
        and enforce environment/safety constraints before handler execution.

        Raises:
            ExecutionGuardError: If validation fails, job should not execute.
        """
        if storage.manages_schema(self.state.db_path) and not self.mock_mode:
            raise ExecutionGuardError(
                "PostgreSQL autonomous runtime requires mock mode",
                job.id, "postgres_non_mock",
            )
        import aiosqlite

        # 1. Re-fetch job from database to get current persisted state
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            postgres = storage.manages_schema(self.state.db_path)
            columns = "*, clock_timestamp() AS boundary_clock" if postgres else "*"
            async with db.execute(
                f"SELECT {columns} FROM autonomous_jobs WHERE id = ?",
                (job.id,)
            ) as cursor:
                row = await cursor.fetchone()

                if not row:
                    raise ExecutionGuardError(
                        f"Job {job.id} not found in database",
                        job.id, "job_not_found"
                    )

                persisted = Job.from_dict(dict(row))
                boundary_clock = (
                    row["boundary_clock"].astimezone(UTC) if postgres else datetime.now(UTC)
                )

        # 2. Validate job still exists and is in a runnable state
        if persisted.status in (JobStatus.PENDING, JobStatus.SCHEDULED):
            raise ExecutionGuardError(
                f"Job {job.id} has not been claimed",
                job.id, "unclaimed_job",
            )
        if persisted.status != JobStatus.RUNNING:
            raise ExecutionGuardError(
                f"Job {job.id} is in terminal state: {persisted.status.value}",
                job.id, "terminal_state"
            )

        if (
            persisted.worker_id != self.worker_id
            or not job.claim_token
            or persisted.claim_token != job.claim_token
        ):
            raise ExecutionGuardError(
                f"Job {job.id} is owned by a different claim",
                job.id, "worker_mismatch"
            )

        # 3. Validate environment match: job.environment == worker.environment
        if persisted.environment != self.worker_environment:
            # Quarantine the job
            await self._quarantine_job(persisted, f"environment_mismatch: job={persisted.environment}, worker={self.worker_environment}")
            raise ExecutionGuardError(
                f"Environment mismatch: job={persisted.environment}, worker={self.worker_environment}",
                job.id, "environment_mismatch"
            )

        # 4. Validate payload environment if present
        for payload_env in (job.payload.get("environment"), persisted.payload.get("environment")):
            if payload_env and payload_env != self.worker_environment:
                await self._quarantine_job(persisted, f"payload_environment_mismatch: payload={payload_env}, worker={self.worker_environment}")
                raise ExecutionGuardError(
                    f"Payload environment mismatch: payload={payload_env}, worker={self.worker_environment}",
                    job.id, "payload_environment_mismatch"
                )
        # 5. Validate the claim has a usable, unexpired lease.
        try:
            lock_expires = datetime.fromisoformat(persisted.lock_expires_at.replace('Z', '+00:00'))
            if lock_expires.tzinfo is None:
                raise ValueError("Lease expiry has no timezone")
        except (TypeError, ValueError, AttributeError) as exc:
            raise ExecutionGuardError(
                f"Job {job.id} has an invalid lease expiry",
                job.id, "lease_expired",
            ) from exc
        if boundary_clock >= lock_expires:
            raise ExecutionGuardError(
                f"Job {job.id} lease expired",
                job.id, "lease_expired"
            )
        if (job.type != persisted.type or job.payload != persisted.payload
                or job.environment != persisted.environment):
            raise ExecutionGuardError(
                f"Job {job.id} differs from its persisted claim",
                job.id, "job_changed",
            )

        # 6. Safety controls: Pause All
        if self._pause_all:
            raise ExecutionGuardError(
                "Global pause (Safety Lock) is active",
                job.id, "pause_all"
            )

        # 7. Safety controls: Emergency Stop
        if self._emergency_stop:
            raise ExecutionGuardError(
                "Emergency stop is active",
                job.id, "emergency_stop"
            )
        from psycopg import Error as PostgresError
        try:
            stopped = await self._shared_emergency_stop()
        except (OSError, RuntimeError, sqlite3.Error, PostgresError) as exc:
            logger.error("Emergency stop state unavailable for job %s: %s", job.id, exc)
            raise ExecutionGuardError(
                "Emergency stop state is unavailable",
                job.id, "emergency_stop_unavailable",
            ) from exc
        if stopped:
            raise ExecutionGuardError(
                "Emergency stop is active",
                job.id, "emergency_stop",
            )

        # 8. Safety controls: SHADOW mode blocks external side effects
        # This is informational - handlers should check context.mock_mode
        # But we log it for audit
        if not self.mock_mode:
            logger.warning(f"Job {job.id} executing in non-mock mode (SHADOW mode should be ON)")

        # 9. Validate job type is registered
        if job.type not in self._handlers:
            raise ExecutionGuardError(
                f"No handler registered for job type: {job.type}",
                job.id, "no_handler"
            )
        if (storage.manages_schema(self.state.db_path)
                and not self._is_builtin_mock_handler(self._handlers[job.type])):
            raise ExecutionGuardError(
                "PostgreSQL autonomous runtime only permits built-in mock handlers",
                job.id, "postgres_non_mock_handler",
            )
        if not self.mock_mode and self._is_builtin_mock_handler(self._handlers[job.type]):
            raise ExecutionGuardError(
                "Mock handlers cannot execute in non-mock mode",
                job.id, "mock_handler_in_real_mode",
            )

        # 10. Check budget if available (via CostControlManager)
        await self._check_budget_guard(job)

        # 11. Check circuit breaker for job type
        await self._check_circuit_breaker_guard(job)

        # 12. Check rate limits
        await self._check_rate_limits(job)

    async def _check_budget_guard(self, job: Job) -> None:
        """Check budget availability for the job."""
        # Skip budget check in mock mode
        if self.mock_mode:
            return

        from psycopg import Error as PostgresError
        try:
            from rflow.ai_cost_control import CostControlManager
            cost_manager = CostControlManager(self.state)

            activation = await cost_manager.get_activation_state()
            if not activation.active:
                raise ExecutionGuardError(
                    f"Budget not active: {activation.state} ({activation.reason})",
                    job.id, "budget_inactive"
                )

            if await cost_manager.is_hard_stopped():
                raise ExecutionGuardError(
                    "Hard budget limit reached",
                    job.id, "budget_exhausted"
                )

        except ExecutionGuardError:
            raise
        except (ImportError, OSError, RuntimeError, ValueError, sqlite3.Error, PostgresError) as exc:
            logger.error("Budget guard unavailable for job %s: %s", job.id, exc)
            raise ExecutionGuardError(
                "Budget control is unavailable",
                job.id, "budget_unavailable",
            ) from exc

    async def _check_circuit_breaker_guard(self, job: Job) -> None:
        """Check circuit breaker for job type dependencies."""
        if not self._circuit_breaker_manager:
            return

        # Map job types to circuit breaker IDs
        breaker_map = {
            "discovery": "serp_provider",
            "profiling": "website_fetcher",
            "email_verification": "email_verifier",
            "draft_generation": "llm_provider",
            "inbox_polling": "imap_provider",
            "reply_classification": "llm_provider",
            "followup_scheduling": "llm_provider",
        }

        breaker_id = breaker_map.get(job.type)
        if not breaker_id:
            return

        allowed, reason = await self._circuit_breaker_manager.can_execute(breaker_id, job=job)
        if not allowed:
            raise ExecutionGuardError(
                f"Circuit breaker open: {breaker_id} ({reason})",
                job.id, "circuit_breaker_open"
            )

    async def _check_rate_limits(self, job: Job) -> None:
        """Check rate limits for the job."""
        # Per-environment execution rate limit
        import aiosqlite
        now = datetime.now(UTC)
        window_start = (now.timestamp() - 60)  # 1 minute window
        window_start_iso = datetime.fromtimestamp(window_start, UTC).isoformat()

        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT COUNT(*) as count FROM autonomous_jobs
                   WHERE environment = ? AND status = 'completed'
                   AND completed_at >= ?""",
                (self.worker_environment, window_start_iso)
            ) as cursor:
                row = await cursor.fetchone()
                completed_last_minute = row["count"] if row else 0

        # Max 30 jobs per minute per environment
        if completed_last_minute >= 30:
            raise ExecutionGuardError(
                f"Rate limit exceeded: {completed_last_minute} jobs completed in last minute",
                job.id, "rate_limit_exceeded"
            )

        # Per-job-type rate limits could be added here

    async def _quarantine_job(self, job: Job, reason: str) -> None:
        """Move job to quarantined state with audit trail."""
        job.status = JobStatus.QUARANTINED
        job.completed_at = datetime.now(UTC).isoformat()
        job.last_error = f"QUARANTINED: {reason}"
        job.updated_at = job.completed_at
        job.worker_id = ""
        job.lock_expires_at = ""

        await self._update_job(job)
        await self.log_audit(
            self.worker_id, job.id, "job_quarantined",
            {"reason": reason, "original_environment": job.environment, "worker_environment": self.worker_environment},
            success=False, error=reason,
            environment=job.environment
        )
        logger.error(f"Job {job.id} quarantined: {reason}")

    async def _execute_job(self, job: Job) -> None:
        """Execute a single job with retry logic and execution boundary validation."""
        # Update worker current job
        await self._update_worker_current_job(job.id)

        # EXECUTION BOUNDARY: Validate before any handler execution
        try:
            await self._validate_execution_boundary(job)
        except ExecutionGuardError as e:
            # Job has been quarantined or rejected, don't execute
            logger.warning(f"Execution guard rejected job {job.id}: {e.reason}")
            if e.reason in {"emergency_stop", "emergency_stop_unavailable"}:
                try:
                    job.status = JobStatus.PENDING
                    job.worker_id = ""
                    job.lock_expires_at = ""
                    job.updated_at = datetime.now(UTC).isoformat()
                    await self._update_job(job)
                except JobLeaseLost:
                    logger.warning("Job %s lost its claim before it could be held", job.id)
            elif e.reason not in {"job_not_found", "terminal_state", "worker_mismatch", "lease_expired", "unclaimed_job", "job_changed"}:
                try:
                    await self._quarantine_job(job, f"Execution guard: {e.reason}")
                except JobLeaseLost:
                    logger.warning("Job %s lost its claim before quarantine", job.id)
            await self._update_worker_current_job("")
            return

        handler = self._handlers.get(job.type)
        if not handler:
            await self._quarantine_job(job, f"No handler registered for job type: {job.type}")
            await self._update_worker_current_job("")
            return
        if (storage.manages_schema(self.state.db_path)
                and (not self.mock_mode or not self._is_builtin_mock_handler(handler))):
            await self._quarantine_job(job, "PostgreSQL requires a built-in mock handler")
            await self._update_worker_current_job("")
            return
        if not self.mock_mode and self._is_builtin_mock_handler(handler):
            await self._quarantine_job(job, "Mock handler cannot execute in non-mock mode")
            await self._update_worker_current_job("")
            return

        context = RuntimeContext(self)

        try:
            await self.log_audit(self.worker_id, job.id, "job_started", {"type": job.type, "environment": job.environment}, environment=job.environment)

            if not self.mock_mode and self._is_builtin_mock_handler(handler):
                await self._quarantine_job(job, "Mock mode changed before mock handler execution")
                return
            result = await self._execute_with_lease(handler, job, context)

            if not self.mock_mode and self._is_builtin_mock_handler(handler):
                await self._quarantine_job(job, "Mock mode changed during mock handler execution")
                return

            # Success
            job.status = JobStatus.COMPLETED
            job.completed_at = datetime.now(UTC).isoformat()
            job.result = result
            job.updated_at = job.completed_at

            await self._update_job(job)
            await handler.on_success(job, context, result)
            await self.log_audit(self.worker_id, job.id, "job_completed", {"result_keys": list(result.keys()), "environment": job.environment}, environment=job.environment)

            # Record success for circuit breaker
            if self._circuit_breaker_manager:
                breaker_map = {
                    "discovery": "serp_provider",
                    "profiling": "website_fetcher",
                    "email_verification": "email_verifier",
                    "draft_generation": "llm_provider",
                    "inbox_polling": "imap_provider",
                    "reply_classification": "llm_provider",
                    "followup_scheduling": "llm_provider",
                }
                breaker_id = breaker_map.get(job.type)
                if breaker_id:
                    await self._circuit_breaker_manager.record_success(breaker_id, job=job)

        except JobLeaseLost:
            logger.warning("Job %s lost its claim during execution", job.id)
        except Exception as e:
            job.attempts += 1
            job.last_error = str(e)
            job.updated_at = datetime.now(UTC).isoformat()

            await handler.on_retry(job, context, job.attempts)
            await self.log_audit(self.worker_id, job.id, "job_retry", {"attempt": job.attempts, "error": str(e), "environment": job.environment}, success=False, error=str(e), environment=job.environment)

            # Record failure for circuit breaker
            if self._circuit_breaker_manager:
                breaker_map = {
                    "discovery": "serp_provider",
                    "profiling": "website_fetcher",
                    "email_verification": "email_verifier",
                    "draft_generation": "llm_provider",
                    "inbox_polling": "imap_provider",
                    "reply_classification": "llm_provider",
                    "followup_scheduling": "llm_provider",
                }
                breaker_id = breaker_map.get(job.type)
                if breaker_id:
                    await self._circuit_breaker_manager.record_failure(breaker_id, str(e), job=job)

            if job.attempts >= job.max_attempts:
                await self._fail_job(job, f"Max attempts reached: {e}")
            else:
                # Schedule retry with exponential backoff
                backoff = min(2 ** job.attempts * 60, 3600)  # Max 1 hour
                retry_at = (datetime.now(UTC).timestamp() + backoff)
                job.scheduled_at = datetime.fromtimestamp(retry_at, UTC).isoformat()
                job.status = JobStatus.SCHEDULED
                job.worker_id = ""
                job.lock_expires_at = ""
                await self._update_job(job)

        finally:
            await self._update_worker_current_job("")

    async def _update_worker_current_job(self, job_id: str) -> None:
        """Update worker's current job in registry."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                "UPDATE worker_registry SET current_job_id = ? WHERE id = ? AND environment = ?",
                (job_id, self.worker_id, self.worker_environment)
            )
            await db.commit()

    async def _fail_job(self, job: Job, error: str) -> None:
        """Move job to dead letter queue."""
        job.status = JobStatus.DEAD_LETTER
        job.completed_at = datetime.now(UTC).isoformat()
        job.last_error = error
        job.updated_at = job.completed_at

        await self._update_job(job)

        handler = self._handlers.get(job.type)
        if handler:
            context = RuntimeContext(self)
            await handler.on_failure(job, context, Exception(error))

        await self.log_audit(self.worker_id, job.id, "job_failed", {"error": error, "environment": job.environment}, success=False, error=error, environment=job.environment)

    async def _update_job(self, job: Job) -> None:
        """Update job in database."""
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            if storage.manages_schema(self.state.db_path):
                async with db.execute(
                    "SELECT id FROM autonomous_jobs WHERE id = ? FOR UPDATE", (job.id,)
                ) as cursor:
                    await cursor.fetchone()
                unexpired = "NULLIF(lock_expires_at, '')::timestamptz > clock_timestamp()"
            else:
                await db.execute("BEGIN IMMEDIATE")
                unexpired = "julianday(lock_expires_at) > julianday('now')"
            if job.claim_token:
                condition = (
                    "status = 'running' AND worker_id = ? AND claim_token = ? "
                    f"AND {unexpired}"
                )
                ownership = (self.worker_id, job.claim_token)
            else:
                condition = "status IN ('pending', 'scheduled') AND worker_id = ''"
                ownership = ()
            cursor = await db.execute(
                f"""UPDATE autonomous_jobs SET
                   status = ?, attempts = ?, last_error = ?, result_json = ?,
                   started_at = ?, completed_at = ?, scheduled_at = ?,
                   worker_id = ?, lock_expires_at = ?, updated_at = ?
                   WHERE id = ? AND environment = ? AND {condition}""",
                (
                    job.status.value, job.attempts, job.last_error, json.dumps(job.result),
                    job.started_at, job.completed_at, job.scheduled_at,
                    job.worker_id, job.lock_expires_at, job.updated_at, job.id,
                    job.environment, *ownership,
                )
            )
            if cursor.rowcount != 1:
                raise JobLeaseLost(f"Job {job.id} is no longer owned by this worker")
            await db.commit()

    async def _recover_stale_locks(self) -> None:
        """Release locks from dead workers (only for this worker's environment)."""
        now = datetime.now(UTC).isoformat()
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            expired = (
                "NULLIF(lock_expires_at, '')::timestamptz <= clock_timestamp()"
                if storage.manages_schema(self.state.db_path)
                else "julianday(lock_expires_at) <= julianday('now')"
            )
            async with db.execute(
                f"""UPDATE autonomous_jobs SET
                   status = 'pending',
                   worker_id = '',
                   claim_token = '',
                   lock_expires_at = '',
                   updated_at = ?
                   WHERE status = 'running'
                     AND environment = ?
                     AND lock_expires_at != ''
                     AND {expired}
                   RETURNING id""",
                (now, self.worker_environment),
            ) as cursor:
                job_ids = [row["id"] for row in await cursor.fetchall()]
            await db.commit()

        # Log audit events for each recovered job
        for job_id in job_ids:
            await self.log_audit(
                self.worker_id, job_id, "lock_recovered",
                {"environment": self.worker_environment, "reason": "stale_lock_expired"},
                success=True, error="",
                environment=self.worker_environment
            )

    async def _process_scheduled_jobs(self) -> None:
        """Process scheduled jobs (cron-like) - only for this worker's environment."""
        now = datetime.now(UTC)

        import aiosqlite
        # First, fetch schedules that need to run FOR THIS ENVIRONMENT
        schedules_to_run = []
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT * FROM autonomous_schedule
                   WHERE enabled = 1 AND next_run_at != '' AND next_run_at <= ?
                    AND environment = ?""",
                (now.isoformat(), self.worker_environment)
            ) as cursor:
                schedules = await cursor.fetchall()
                for sched in schedules:
                    schedules_to_run.append(dict(sched))

        # Now enqueue jobs and update schedules
        for sched in schedules_to_run:
            # Enqueue the job with schedule's environment
            schedule_env = sched.get("environment", "production")
            await self.enqueue_job(
                sched["job_type"],
                json.loads(sched["payload_json"]),
                idempotency_key=f"schedule_{sched['id']}_{sched['next_run_at']}",
                environment=schedule_env,
            )

            # Update schedule next run (recompute from cron for recurring execution)
            async with storage.connect(self.state.db_path) as db:
                try:
                    next_run = cron_next_run(sched["cron_expression"], now)
                    next_run_iso = next_run.isoformat()
                except ValueError:
                    next_run_iso = ""
                await db.execute(
                    """UPDATE autonomous_schedule SET
                       last_run_at = ?, next_run_at = ?
                       WHERE id = ?""",
                    (now.isoformat(), next_run_iso, sched["id"]),
                )
                await db.commit()

    async def _worker_loop(self) -> None:
        """Main worker loop."""
        logger.info(f"Worker {self.worker_id} started (environment: {self.worker_environment})")

        while self._running:
            try:
                # Check global pause
                if self._pause_all:
                    await asyncio.sleep(self.poll_interval)
                    continue

                # Check emergency stop
                if self._emergency_stop:
                    logger.warning("Emergency stop active, worker pausing")
                    await asyncio.sleep(self.poll_interval)
                    continue
                if await self._shared_emergency_stop():
                    logger.warning("Shared emergency stop active, worker pausing")
                    await asyncio.sleep(self.poll_interval)
                    continue

                # Recover stale locks
                await self._recover_stale_locks()

                # Fetch and execute next job
                job = await self._fetch_next_job()
                if job:
                    await self._execute_job(job)
                else:
                    await asyncio.sleep(self.poll_interval)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Worker loop error: {e}")
                await asyncio.sleep(self.poll_interval)

        logger.info(f"Worker {self.worker_id} stopped")

    async def _scheduler_loop(self) -> None:
        """Scheduler loop for cron jobs."""
        logger.info(f"Scheduler started (environment: {self.worker_environment})")

        while self._running:
            try:
                if not self._pause_all and not self._emergency_stop:
                    await self._process_scheduled_jobs()
                await asyncio.sleep(60)  # Check every minute
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Scheduler loop error: {e}")
                await asyncio.sleep(60)

        logger.info("Scheduler stopped")

    async def start(self, *, start_worker: bool = True) -> None:
        """Start the runtime.

        Args:
            start_worker: If True, start the background worker and scheduler loops.
                          Set to False for testing when you want manual control.
        """
        if self._running:
            return

        # Load emergency stop state
        await self._load_emergency_stop()

        if self._emergency_stop:
            logger.error("Cannot start runtime: emergency stop is active")
            return

        # Transition to STARTING
        await self._set_lifecycle_state(RuntimeLifecycleState.STARTING)

        # Register worker
        await self._register_worker()

        # Initialize homeostasis and circuit breaker manager
        self._homeostasis = HomeostasisEngine(self)
        self._circuit_breaker_manager = CircuitBreakerManager(self)

        # Initialize circuit breakers for external dependencies
        for breaker_id in ("smtp_zoho", "imap_zoho", "ai_provider"):
            try:
                await self._circuit_breaker_manager.record_success(breaker_id)
            except Exception:
                pass  # record_success creates the breaker via INSERT ON CONFLICT DO NOTHING

        self._running = True
        if start_worker:
            self._worker_task = asyncio.create_task(self._worker_loop())
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            await self._homeostasis.start()

        # Transition to RUNNING
        await self._set_lifecycle_state(RuntimeLifecycleState.RUNNING)

        logger.info("Autonomous runtime started" + (" (worker disabled)" if not start_worker else ""))

    async def stop(self) -> None:
        """Stop the runtime gracefully."""
        if not self._running:
            return

        # Transition to STOPPING
        await self._set_lifecycle_state(RuntimeLifecycleState.STOPPING)

        self._running = False

        # Stop homeostasis
        if self._homeostasis:
            await self._homeostasis.stop()

        # Stop tasks
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass

        if self._scheduler_task:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass

        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

        # Release any held locks
        import aiosqlite
        now = datetime.now(UTC).isoformat()
        async with storage.connect(self.state.db_path) as db:
            await db.execute(
                """UPDATE autonomous_jobs SET
                   worker_id = '', lock_expires_at = '', claim_token = '',
                   status = CASE WHEN status = 'running' THEN 'pending' ELSE status END,
                   updated_at = ?
                   WHERE worker_id = ? AND environment = ?""",
                (now, self.worker_id, self.worker_environment)
            )
            await db.commit()

        # Deregister worker
        await self._deregister_worker()

        # Transition to STOPPED
        await self._set_lifecycle_state(RuntimeLifecycleState.STOPPED)

        logger.info("Autonomous runtime stopped")

    def get_stats(self) -> dict:
        """Get runtime statistics."""
        stats = {}
        with storage.connect_sync(self.state.db_path) as conn:
            if not storage.manages_schema(self.state.db_path):
                conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                "SELECT status, COUNT(*) as count FROM autonomous_jobs GROUP BY status"
            )
            for row in cursor:
                stats[row["status"]] = row["count"]

            cursor = conn.execute(
                "SELECT environment, COUNT(*) as count FROM autonomous_jobs GROUP BY environment"
            )
            stats["by_environment"] = {row["environment"]: row["count"] for row in cursor}
            cursor = conn.execute("SELECT COUNT(*) as count FROM autonomous_audit")
            stats["audit_entries"] = cursor.fetchone()["count"]

        stats["worker_id"] = self.worker_id
        stats["worker_environment"] = self.worker_environment
        stats["running"] = self._running
        stats["paused"] = self._pause_all
        stats["emergency_stop"] = self._emergency_stop
        stats["lifecycle_state"] = self._lifecycle_state.value
        stats["mock_mode"] = self.mock_mode

        return stats

    async def get_runtime_health(self) -> dict:
        """Get comprehensive runtime health status."""
        stats = self.get_stats()

        # Worker health
        workers = await self._get_worker_registry()

        # Circuit breakers
        breakers = []
        if self._circuit_breaker_manager:
            # Get all breakers for this environment
            import aiosqlite
            async with storage.connect(self.state.db_path) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT * FROM circuit_breakers WHERE environment = ?",
                    (self.worker_environment,)
                ) as cursor:
                    rows = await cursor.fetchall()
                    breakers = [dict(row) for row in rows]

        # Recent homeostasis events
        events = []
        import aiosqlite
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT * FROM homeostasis_events
                   WHERE environment = ?
                   ORDER BY timestamp DESC LIMIT 20""",
                (self.worker_environment,)
            ) as cursor:
                rows = await cursor.fetchall()
                events = [dict(row) for row in rows]

        # Budget status
        budget_status = {}
        try:
            from rflow.ai_cost_control import CostControlManager
            cost_manager = CostControlManager(self.state)
            activation = await cost_manager.get_activation_state()
            remaining = await cost_manager.get_remaining()
            budget_status = {
                "activation_state": activation.state,
                "active": activation.active,
                "remaining": remaining,
            }
        except Exception:
            budget_status = {"activation_state": "unknown", "active": False}

        # Determine overall health
        health = "healthy"
        if self._emergency_stop:
            health = "failed"
        elif self._pause_all:
            health = "paused"
        elif stats.get("failed", 0) + stats.get("dead_letter", 0) > 10:
            health = "degraded"
        elif any(b["state"] == "open" for b in breakers):
            health = "degraded"
        elif budget_status.get("activation_state") == "exhausted":
            health = "degraded"

        return {
            "health": health,
            "lifecycle_state": self._lifecycle_state.value,
            "environment": self.worker_environment,
            "worker_id": self.worker_id,
            "uptime_seconds": 0,  # Would need start time tracking
            "queue": stats,
            "workers": workers,
            "circuit_breakers": breakers,
            "budget": budget_status,
            "safety": {
                "pause_all": self._pause_all,
                "emergency_stop": self._emergency_stop,
                "mock_mode": self.mock_mode,
            },
            "recent_events": events,
        }

    async def _get_worker_registry(self) -> list[dict]:
        """Get worker registry for this environment with computed health fields."""
        import aiosqlite
        from datetime import UTC, datetime
        
        now = datetime.now(UTC)
        async with storage.connect(self.state.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM worker_registry WHERE environment = ?",
                (self.worker_environment,)
            ) as cursor:
                rows = await cursor.fetchall()
                workers = [dict(row) for row in rows]
        
        # Add computed health fields
        for worker in workers:
            last_heartbeat_str = worker.get("last_heartbeat")
            if last_heartbeat_str:
                try:
                    # Handle both Z and +00:00 formats
                    if last_heartbeat_str.endswith('Z'):
                        last_heartbeat_str = last_heartbeat_str[:-1] + '+00:00'
                    last_heartbeat = datetime.fromisoformat(last_heartbeat_str)
                    age_seconds = (now - last_heartbeat).total_seconds()
                    worker["heartbeat_age_seconds"] = int(age_seconds)
                    worker["is_stale"] = age_seconds > self.worker_stale_threshold
                except Exception as e:
                    logger.debug(f"Failed to parse heartbeat for worker {worker.get('id')}: {e}")
                    worker["heartbeat_age_seconds"] = None
                    worker["is_stale"] = False
            else:
                worker["heartbeat_age_seconds"] = None
                worker["is_stale"] = False
        
        return workers

    async def pause(self) -> None:
        """Pause the runtime (stop accepting new jobs)."""
        if not self._running:
            return
        await self._set_lifecycle_state(RuntimeLifecycleState.PAUSING)
        self._pause_all = True
        await self._set_lifecycle_state(RuntimeLifecycleState.PAUSED)
        logger.info("Runtime paused")

    async def resume(self) -> None:
        """Resume the runtime from paused state."""
        if not self._running:
            return
        if self._emergency_stop:
            raise RuntimeError("Cannot resume: emergency stop is active")
        await self._set_lifecycle_state(RuntimeLifecycleState.STARTING)
        self._pause_all = False
        await self._set_lifecycle_state(RuntimeLifecycleState.RUNNING)
        logger.info("Runtime resumed")

    def is_emergency_stop_active(self) -> bool:
        """Check if emergency stop is active."""
        return self._emergency_stop


# ── Built-in Mock Handlers ──

class MockDiscoveryHandler(JobHandler):
    """Mock handler for discovery jobs."""

    @property
    def job_type(self) -> str:
        return "discovery"

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        # Mock: simulate discovering companies
        companies = [
            {"name": f"Company {i}", "domain": f"company{i}.example.com", "industry": "SaaS"}
            for i in range(job.payload.get("limit", 5))
        ]

        # In mock mode, just return the companies without persisting
        if context.mock_mode:
            return {"discovered": len(companies), "companies": companies, "mock": True}

        # Real mode would persist to database
        return {"discovered": len(companies), "mock": False}


class MockProfilingHandler(JobHandler):
    """Mock handler for profiling jobs."""

    @property
    def job_type(self) -> str:
        return "profiling"

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        company_id = job.payload.get("company_id")
        if not company_id:
            raise ValueError("company_id required")

        # Mock: return fake profile data
        return {
            "company_id": company_id,
            "profile": {
                "description": "Mock company description",
                "tech_stack": ["React", "Node.js"],
                "size": "11-50",
            },
            "mock": True,
        }


class MockEmailVerificationHandler(JobHandler):
    """Mock handler for email verification jobs."""

    @property
    def job_type(self) -> str:
        return "email_verification"

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        email = job.payload.get("email")
        if not email:
            raise ValueError("email required")

        # Mock verification result
        return {
            "email": email,
            "status": "verified",
            "provider": "mock",
            "confidence": 0.9,
            "mock": True,
        }


class MockDraftGenerationHandler(JobHandler):
    """Mock handler for draft generation jobs."""

    @property
    def job_type(self) -> str:
        return "draft_generation"

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        prospect_id = job.payload.get("prospect_id")
        if not prospect_id:
            raise ValueError("prospect_id required")

        return {
            "prospect_id": prospect_id,
            "draft": "Mock email draft content",
            "language": "cs",
            "mock": True,
        }


class MockInboxPollingHandler(JobHandler):
    """Mock handler for inbox polling jobs."""

    @property
    def job_type(self) -> str:
        return "inbox_polling"

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        return {
            "polled": True,
            "new_messages": 0,
            "mock": True,
        }


class MockReplyClassificationHandler(JobHandler):
    """Mock handler for reply classification jobs."""

    @property
    def job_type(self) -> str:
        return "reply_classification"

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        return {
            "classified": True,
            "intent": "interested",
            "mock": True,
        }


class MockFollowupHandler(JobHandler):
    """Mock handler for follow-up scheduling jobs."""

    @property
    def job_type(self) -> str:
        return "followup_scheduling"

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        return {
            "scheduled": True,
            "followup_count": 1,
            "mock": True,
        }


def create_default_runtime(state, config) -> AutonomousRuntime:
    """Create an autonomous runtime with default mock handlers."""
    runtime = AutonomousRuntime(state, config, mock_mode=True)

    # Register default mock handlers
    runtime.register_handler(MockDiscoveryHandler())
    runtime.register_handler(MockProfilingHandler())
    runtime.register_handler(MockEmailVerificationHandler())
    runtime.register_handler(MockDraftGenerationHandler())
    runtime.register_handler(MockInboxPollingHandler())
    runtime.register_handler(MockReplyClassificationHandler())
    runtime.register_handler(MockFollowupHandler())

    return runtime