"""Base Worker — Foundation for all autonomous stage workers.

Each worker is an independent, horizontally-scalable process that:
- Claims jobs from the autonomous_jobs queue using optimistic locking
- Heartbeats to worker_registry every 30 seconds
- Implements exponential backoff retry with max_attempts
- Uses circuit breakers for external dependencies
- Enforces idempotency via unique idempotency keys
- Logs audit trail to autonomous_audit
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sqlite3
import time
import uuid
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, Optional

from rflow.config import rFlowConfig
from rflow.database_config import validate_sqlite_path
from rflow.state import StateManager

logger = logging.getLogger("rflow.workers.base")

# Constants
MAX_CLAIM_LIFETIME_SECONDS = 1200  # 20 minutes
HEARTBEAT_INTERVAL_SECONDS = 30
DEFAULT_MAX_ATTEMPTS = 3
BASE_RETRY_DELAY_SECONDS = 60


class WorkerState(Enum):
    STARTING = "starting"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STOPPED = "stopped"


@dataclass
class WorkerConfig:
    """Configuration for a worker instance."""
    worker_type: str
    environment: str = "production"
    max_concurrent_jobs: int = 10
    job_lease_seconds: int = MAX_CLAIM_LIFETIME_SECONDS
    heartbeat_interval: int = HEARTBEAT_INTERVAL_SECONDS
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_retry_delay: int = BASE_RETRY_DELAY_SECONDS
    circuit_breaker_threshold: int = 5
    circuit_breaker_timeout: int = 300
    poll_interval: float = 5.0  # seconds between queue polls


@dataclass
class CircuitBreakerState:
    """In-memory circuit breaker state for a dependency."""
    name: str
    state: str = "closed"  # closed, open, half_open
    failure_count: int = 0
    success_count: int = 0
    last_failure_at: Optional[str] = None
    last_success_at: Optional[str] = None
    opened_at: Optional[str] = None
    next_probe_at: Optional[str] = None


class CircuitBreaker:
    """Circuit breaker for external dependency protection."""

    def __init__(self, name: str, threshold: int = 5, timeout: int = 300):
        self.name = name
        self.threshold = threshold
        self.timeout = timeout
        self._state = CircuitBreakerState(name=name)
        self._lock = asyncio.Lock()

    @property
    def state(self) -> str:
        return self._state.state

    async def call(self, func, *args, **kwargs):
        """Execute function with circuit breaker protection."""
        async with self._lock:
            if self._state.state == "open":
                # Check if timeout has passed to transition to half-open
                if self._state.next_probe_at:
                    try:
                        next_probe = datetime.fromisoformat(self._state.next_probe_at.replace('Z', '+00:00'))
                        if datetime.now(UTC) >= next_probe:
                            self._state.state = "half_open"
                            logger.info(f"Circuit breaker {self.name} transitioned to half-open")
                        else:
                            raise CircuitBreakerOpenError(f"Circuit breaker {self.name} is open")
                    except ValueError:
                        raise CircuitBreakerOpenError(f"Circuit breaker {self.name} is open")
                else:
                    raise CircuitBreakerOpenError(f"Circuit breaker {self.name} is open")

        try:
            result = await func(*args, **kwargs)
            await self._on_success()
            return result
        except Exception as e:
            await self._on_failure()
            raise

    async def _on_success(self):
        async with self._lock:
            self._state.success_count += 1
            self._state.last_success_at = datetime.now(UTC).isoformat()
            self._state.failure_count = 0

            if self._state.state == "half_open":
                # Need 3 successful calls to close
                if self._state.success_count >= 3:
                    self._state.state = "closed"
                    self._state.success_count = 0
                    logger.info(f"Circuit breaker {self.name} closed")

    async def _on_failure(self):
        async with self._lock:
            self._state.failure_count += 1
            self._state.last_failure_at = datetime.now(UTC).isoformat()
            self._state.success_count = 0

            if self._state.state == "half_open":
                # Any failure in half-open reopens the circuit
                self._state.state = "open"
                self._state.opened_at = datetime.now(UTC).isoformat()
                self._state.next_probe_at = (datetime.now(UTC) + timedelta(seconds=self.timeout)).isoformat()
                logger.warning(f"Circuit breaker {self.name} reopened after half-open failure")
            elif self._state.state == "closed" and self._state.failure_count >= self.threshold:
                self._state.state = "open"
                self._state.opened_at = datetime.now(UTC).isoformat()
                self._state.next_probe_at = (datetime.now(UTC) + timedelta(seconds=self.timeout)).isoformat()
                logger.warning(f"Circuit breaker {self.name} opened after {self.threshold} failures")


class CircuitBreakerOpenError(Exception):
    """Raised when circuit breaker is open and call is rejected."""
    pass


@dataclass
class Job:
    """Job from the autonomous_jobs queue."""
    id: str
    type: str
    payload: dict
    status: str = "pending"
    priority: int = 50
    idempotency_key: str = ""
    scheduled_at: str = ""
    started_at: str = ""
    completed_at: str = ""
    attempts: int = 0
    max_attempts: int = 3
    last_error: str = ""
    result: dict = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    worker_id: str = ""
    lock_expires_at: str = ""
    claim_token: str = ""
    environment: str = "production"


class BaseWorker(ABC):
    """Abstract base class for all autonomous workers."""

    def __init__(
        self,
        state: StateManager,
        config: rFlowConfig,
        worker_config: WorkerConfig,
    ):
        self.state = state
        self.config = config
        self.worker_config = worker_config
        self.worker_id = f"{worker_config.worker_type}_{uuid.uuid4().hex[:12]}"
        self._running = False
        self._tasks: list[asyncio.Task] = []
        self._state = WorkerState.STARTING
        self._circuit_breakers: dict[str, CircuitBreaker] = {}
        self._shutdown_event = asyncio.Event()

        # Signal handlers for graceful shutdown
        self._setup_signals()

    def _setup_signals(self):
        """Set up signal handlers for graceful shutdown."""
        try:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, self._signal_shutdown)
        except (RuntimeError, NotImplementedError):
            # Not in async context or signals not supported (Windows)
            pass

    def _signal_shutdown(self):
        """Signal handler to initiate graceful shutdown."""
        logger.info(f"Worker {self.worker_id} received shutdown signal")
        self._shutdown_event.set()

    @property
    @abstractmethod
    def job_type(self) -> str:
        """The job type this worker processes."""
        pass

    @abstractmethod
    async def process_job(self, job: Job) -> dict:
        """Process a single job and return result dict."""
        pass

    async def on_startup(self) -> None:
        """Called when worker starts. Override for initialization."""
        pass

    async def on_shutdown(self) -> None:
        """Called when worker stops. Override for cleanup."""
        pass

    def get_circuit_breaker(self, name: str) -> CircuitBreaker:
        """Get or create a circuit breaker for an external dependency."""
        if name not in self._circuit_breakers:
            self._circuit_breakers[name] = CircuitBreaker(
                name=name,
                threshold=self.worker_config.circuit_breaker_threshold,
                timeout=self.worker_config.circuit_breaker_timeout,
            )
        return self._circuit_breakers[name]

    async def run(self) -> None:
        """Main worker loop."""
        self._running = True
        self._state = WorkerState.HEALTHY

        await self.on_startup()
        await self._register_worker()

        # Start background tasks
        self._tasks = [
            asyncio.create_task(self._heartbeat_loop()),
            asyncio.create_task(self._job_poll_loop()),
        ]

        logger.info(f"Worker {self.worker_id} started (type: {self.worker_config.worker_type})")

        try:
            await self._shutdown_event.wait()
        finally:
            await self._shutdown()

    async def _register_worker(self) -> None:
        """Register this worker in the worker_registry."""
        now = datetime.now(UTC).isoformat()
        db_path = self.state.db_path

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            is_pg = False

        try:
            pid = os.getpid()
            if is_pg:
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO rflow.worker_registry
                        (id, environment, process_id, status, last_heartbeat, started_at, metadata_json)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        process_id = EXCLUDED.process_id,
                        status = EXCLUDED.status,
                        last_heartbeat = EXCLUDED.last_heartbeat,
                        metadata_json = EXCLUDED.metadata_json
                """, (
                    self.worker_id,
                    self.worker_config.environment,
                    pid,
                    self._state.value,
                    now,
                    now,
                    json.dumps({"job_type": self.job_type, "config": self.worker_config.__dict__}),
                ))
                conn.commit()
                cur.close()
            else:
                conn.execute("""
                    INSERT INTO worker_registry
                        (id, environment, process_id, status, last_heartbeat, started_at, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        process_id = excluded.process_id,
                        status = excluded.status,
                        last_heartbeat = excluded.last_heartbeat,
                        metadata_json = excluded.metadata_json
                """, (
                    self.worker_id,
                    self.worker_config.environment,
                    pid,
                    self._state.value,
                    now,
                    now,
                    json.dumps({"job_type": self.job_type, "config": self.worker_config.__dict__}),
                ))
                conn.commit()
        finally:
            conn.close()

    async def _unregister_worker(self) -> None:
        """Unregister this worker from the worker_registry."""
        db_path = self.state.db_path

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            is_pg = False

        try:
            if is_pg:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE rflow.worker_registry SET status = %s, last_heartbeat = %s WHERE id = %s",
                    (WorkerState.STOPPED.value, datetime.now(UTC).isoformat(), self.worker_id),
                )
                conn.commit()
                cur.close()
            else:
                conn.execute(
                    "UPDATE worker_registry SET status = ?, last_heartbeat = ? WHERE id = ?",
                    (WorkerState.STOPPED.value, datetime.now(UTC).isoformat(), self.worker_id),
                )
                conn.commit()
        finally:
            conn.close()

    async def _heartbeat_loop(self) -> None:
        """Periodically update worker heartbeat."""
        while self._running:
            try:
                await self._update_heartbeat()
            except Exception as e:
                logger.error(f"Worker {self.worker_id} heartbeat error: {e}")
            await asyncio.sleep(self.worker_config.heartbeat_interval)

    async def _update_heartbeat(self) -> None:
        """Update worker heartbeat timestamp."""
        db_path = self.state.db_path
        now = datetime.now(UTC).isoformat()

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            is_pg = False

        try:
            if is_pg:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE rflow.worker_registry SET last_heartbeat = %s, status = %s WHERE id = %s",
                    (now, self._state.value, self.worker_id),
                )
                conn.commit()
                cur.close()
            else:
                conn.execute(
                    "UPDATE worker_registry SET last_heartbeat = ?, status = ? WHERE id = ?",
                    (now, self._state.value, self.worker_id),
                )
                conn.commit()
        finally:
            conn.close()

    async def _job_poll_loop(self) -> None:
        """Poll for jobs and process them."""
        while self._running:
            if self._state == WorkerState.STOPPING:
                break

            try:
                job = await self._claim_next_job()
                if job:
                    await self._execute_job(job)
                else:
                    # No jobs available, wait before polling again
                    await asyncio.sleep(self.worker_config.poll_interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Worker {self.worker_id} job poll error: {e}")
                await asyncio.sleep(self.worker_config.poll_interval * 2)

    async def _claim_next_job(self) -> Optional[Job]:
        """Atomically claim the next available job."""
        db_path = self.state.db_path
        now = datetime.now(UTC).isoformat()
        lock_expires = (datetime.now(UTC) + timedelta(seconds=self.worker_config.job_lease_seconds)).isoformat()
        claim_token = uuid.uuid4().hex

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            is_pg = False

        try:
            if is_pg:
                cur = conn.cursor()
                # Atomic claim: find and lock in one transaction
                cur.execute("""
                    UPDATE rflow.autonomous_jobs
                    SET status = 'running',
                        worker_id = %s,
                        lock_expires_at = %s,
                        claim_token = %s,
                        attempts = attempts + 1,
                        started_at = %s,
                        updated_at = %s
                    WHERE id = (
                        SELECT id FROM rflow.autonomous_jobs
                        WHERE status IN ('pending', 'scheduled')
                            AND environment = %s
                            AND type = %s
                            AND (scheduled_at = '' OR scheduled_at <= %s)
                            AND (lock_expires_at = '' OR lock_expires_at <= %s)
                            AND attempts < max_attempts
                        ORDER BY priority DESC, scheduled_at, created_at
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING id, type, payload_json, status, priority, idempotency_key,
                              scheduled_at, started_at, completed_at, attempts, max_attempts,
                              last_error, result_json, created_at, updated_at,
                              worker_id, lock_expires_at, claim_token, environment
                """, (
                    self.worker_id, lock_expires, claim_token, now, now,
                    self.worker_config.environment, self.job_type, now, now,
                ))
                row = cur.fetchone()
                conn.commit()
                cur.close()

                if row:
                    return Job(
                        id=row[0], type=row[1], payload=json.loads(row[2]),
                        status=row[3], priority=row[4], idempotency_key=row[5],
                        scheduled_at=row[6], started_at=row[7], completed_at=row[8],
                        attempts=row[9], max_attempts=row[10], last_error=row[11],
                        result=json.loads(row[12]) if row[12] else {},
                        created_at=row[13], updated_at=row[14],
                        worker_id=row[15], lock_expires_at=row[16], claim_token=row[17],
                        environment=row[18],
                    )
            else:
                # SQLite doesn't support RETURNING with UPDATE...FROM in older versions
                # Use a two-step approach with transaction
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT id FROM autonomous_jobs
                        WHERE status IN ('pending', 'scheduled')
                            AND environment = ?
                            AND type = ?
                            AND (scheduled_at = '' OR scheduled_at <= ?)
                            AND (lock_expires_at = '' OR lock_expires_at <= ?)
                            AND attempts < max_attempts
                        ORDER BY priority DESC, scheduled_at, created_at
                        LIMIT 1
                    """, (
                        self.worker_config.environment, self.job_type, now, now,
                    ))
                    row = cur.fetchone()
                    if row:
                        job_id = row[0]
                        cur.execute("""
                            UPDATE autonomous_jobs
                            SET status = 'running',
                                worker_id = ?,
                                lock_expires_at = ?,
                                claim_token = ?,
                                attempts = attempts + 1,
                                started_at = ?,
                                updated_at = ?
                            WHERE id = ? AND claim_token = ''
                        """, (self.worker_id, lock_expires, claim_token, now, now, job_id))
                        if cur.rowcount > 0:
                            conn.commit()
                            # Fetch full job details
                            cur.execute("SELECT * FROM autonomous_jobs WHERE id = ?", (job_id,))
                            job_row = cur.fetchone()
                            if job_row:
                                return Job(
                                    id=job_row["id"], type=job_row["type"],
                                    payload=json.loads(job_row["payload_json"]),
                                    status=job_row["status"], priority=job_row["priority"],
                                    idempotency_key=job_row["idempotency_key"],
                                    scheduled_at=job_row["scheduled_at"],
                                    started_at=job_row["started_at"],
                                    completed_at=job_row["completed_at"],
                                    attempts=job_row["attempts"],
                                    max_attempts=job_row["max_attempts"],
                                    last_error=job_row["last_error"],
                                    result=json.loads(job_row["result_json"]) if job_row["result_json"] else {},
                                    created_at=job_row["created_at"],
                                    updated_at=job_row["updated_at"],
                                    worker_id=job_row["worker_id"],
                                    lock_expires_at=job_row["lock_expires_at"],
                                    claim_token=job_row["claim_token"],
                                    environment=job_row["environment"],
                                )
                        else:
                            conn.rollback()
                    else:
                        conn.rollback()
                except Exception:
                    conn.rollback()
                    raise
        finally:
            conn.close()

        return None

    async def _execute_job(self, job: Job) -> None:
        """Execute a claimed job with retry logic and audit logging."""
        db_path = self.state.db_path
        job_start = datetime.now(UTC).isoformat()

        try:
            logger.info(f"Worker {self.worker_id} processing job {job.id} (type: {job.type})")

            # Execute the job
            result = await self.process_job(job)

            # Mark job as completed
            await self._complete_job(job, result, success=True)
            await self._log_audit(job, "job_completed", {"result": result}, success=True)

        except CircuitBreakerOpenError as e:
            # Circuit breaker open - requeue job for later
            logger.warning(f"Worker {self.worker_id} job {job.id} requeued due to open circuit breaker: {e}")
            await self._requeue_job(job, str(e))
            await self._log_audit(job, "job_requeued_circuit_breaker", {"error": str(e)}, success=False)

        except Exception as e:
            logger.error(f"Worker {self.worker_id} job {job.id} failed: {e}")

            if job.attempts >= job.max_attempts:
                # Max attempts reached - move to dead letter
                await self._complete_job(job, {"error": str(e)}, success=False)
                await self._log_audit(job, "job_failed_permanent", {"error": str(e), "attempts": job.attempts}, success=False)
            else:
                # Requeue with exponential backoff
                delay = self.worker_config.base_retry_delay * (2 ** (job.attempts - 1))
                scheduled_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                await self._requeue_job(job, str(e), scheduled_at=scheduled_at)
                await self._log_audit(job, "job_requeued", {"error": str(e), "attempt": job.attempts, "next_retry": scheduled_at}, success=False)

    async def _complete_job(self, job: Job, result: dict, success: bool) -> None:
        """Mark job as completed or failed."""
        db_path = self.state.db_path
        now = datetime.now(UTC).isoformat()
        status = "completed" if success else "dead_letter"

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            is_pg = False

        try:
            if is_pg:
                cur = conn.cursor()
                cur.execute("""
                    UPDATE rflow.autonomous_jobs
                    SET status = %s,
                        result_json = %s,
                        completed_at = %s,
                        updated_at = %s,
                        last_error = %s,
                        lock_expires_at = '',
                        claim_token = ''
                    WHERE id = %s AND worker_id = %s AND claim_token = %s
                """, (status, json.dumps(result), now, now, "" if success else str(result.get("error", "")), job.id, self.worker_id, job.claim_token))
                conn.commit()
                cur.close()
            else:
                conn.execute("""
                    UPDATE autonomous_jobs
                    SET status = ?,
                        result_json = ?,
                        completed_at = ?,
                        updated_at = ?,
                        last_error = ?,
                        lock_expires_at = '',
                        claim_token = ''
                    WHERE id = ? AND worker_id = ? AND claim_token = ?
                """, (status, json.dumps(result), now, now, "" if success else str(result.get("error", "")), job.id, self.worker_id, job.claim_token))
                conn.commit()
        finally:
            conn.close()

    async def _requeue_job(self, job: Job, error: str, scheduled_at: str = "") -> None:
        """Requeue job for retry."""
        db_path = self.state.db_path
        now = datetime.now(UTC).isoformat()

        if not scheduled_at:
            scheduled_at = now

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            is_pg = False

        try:
            if is_pg:
                cur = conn.cursor()
                cur.execute("""
                    UPDATE rflow.autonomous_jobs
                    SET status = 'pending',
                        last_error = %s,
                        scheduled_at = %s,
                        updated_at = %s,
                        lock_expires_at = '',
                        claim_token = '',
                        worker_id = ''
                    WHERE id = %s AND worker_id = %s AND claim_token = %s
                """, (error, scheduled_at, now, job.id, self.worker_id, job.claim_token))
                conn.commit()
                cur.close()
            else:
                conn.execute("""
                    UPDATE autonomous_jobs
                    SET status = 'pending',
                        last_error = ?,
                        scheduled_at = ?,
                        updated_at = ?,
                        lock_expires_at = '',
                        claim_token = '',
                        worker_id = ''
                    WHERE id = ? AND worker_id = ? AND claim_token = ?
                """, (error, scheduled_at, now, job.id, self.worker_id, job.claim_token))
                conn.commit()
        finally:
            conn.close()

    async def _log_audit(
        self,
        job: Job,
        action: str,
        details: dict,
        success: bool = True,
        error: str = "",
    ) -> None:
        """Log audit entry to autonomous_audit."""
        db_path = self.state.db_path
        audit_id = f"audit_{uuid.uuid4().hex[:24]}"
        now = datetime.now(UTC).isoformat()

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            is_pg = False

        try:
            if is_pg:
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO rflow.autonomous_audit
                        (id, timestamp, worker_id, job_id, action, details_json, success, error, environment)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (audit_id, now, self.worker_id, job.id, action, json.dumps(details), int(success), error, self.worker_config.environment))
                conn.commit()
                cur.close()
            else:
                conn.execute("""
                    INSERT INTO autonomous_audit
                        (id, timestamp, worker_id, job_id, action, details_json, success, error, environment)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (audit_id, now, self.worker_id, job.id, action, json.dumps(details), int(success), error, self.worker_config.environment))
                conn.commit()
        finally:
            conn.close()

    async def _shutdown(self) -> None:
        """Graceful shutdown."""
        logger.info(f"Worker {self.worker_id} shutting down...")
        self._running = False
        self._state = WorkerState.STOPPING

        # Cancel background tasks
        for task in self._tasks:
            task.cancel()

        # Wait for tasks to complete
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        # Unregister worker
        await self._unregister_worker()

        # Call shutdown hook
        await self.on_shutdown()

        logger.info(f"Worker {self.worker_id} stopped")

    async def enqueue_job(
        self,
        job_type: str,
        payload: dict,
        *,
        priority: int = 50,
        idempotency_key: str = "",
        scheduled_at: str = "",
        max_attempts: int = 3,
    ) -> str:
        """Enqueue a new job."""
        db_path = self.state.db_path
        job_id = f"job_{uuid.uuid4().hex[:24]}"
        now = datetime.now(UTC).isoformat()

        if not idempotency_key:
            idempotency_key = f"{job_type}:{json.dumps(payload, sort_keys=True)}"

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            is_pg = False

        try:
            if is_pg:
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO rflow.autonomous_jobs
                        (id, type, payload_json, status, priority, idempotency_key,
                         scheduled_at, created_at, updated_at, max_attempts, environment)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (idempotency_key, environment) DO NOTHING
                    RETURNING id
                """, (job_id, job_type, json.dumps(payload), "pending", priority, idempotency_key,
                      scheduled_at or now, now, now, max_attempts, self.worker_config.environment))
                row = cur.fetchone()
                conn.commit()
                cur.close()
                return row[0] if row else job_id
            else:
                # First try to insert
                conn.execute("""
                    INSERT OR IGNORE INTO autonomous_jobs
                        (id, type, payload_json, status, priority, idempotency_key,
                         scheduled_at, created_at, updated_at, max_attempts, environment)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (job_id, job_type, json.dumps(payload), "pending", priority, idempotency_key,
                      scheduled_at or now, now, now, max_attempts, self.worker_config.environment))
                
                # If insert was ignored due to conflict, fetch the existing ID
                cur = conn.execute("""
                    SELECT id FROM autonomous_jobs 
                    WHERE idempotency_key = ? AND environment = ?
                """, (idempotency_key, self.worker_config.environment))
                row = cur.fetchone()
                conn.commit()
                return row[0] if row else job_id
        finally:
            conn.close()