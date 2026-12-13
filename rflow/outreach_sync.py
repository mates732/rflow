"""Durable synchronization queue for outreach ledger events.

Implements an idempotent outbox pattern for synchronizing outreach events
from local SQLite to the central Supabase ledger.

Events are recorded in a sync queue (outreach_sync_queue table) and
processed by a background worker. Failed syncs are retried with exponential
backoff.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from rflow.database_config import validate_sqlite_path

logger = logging.getLogger("rflow.outreach_sync")
AMBIGUOUS_DELIVERY = "Remote delivery may have occurred; reconciliation required"

# Sync queue table schema
SYNC_QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS outreach_sync_queue (
    id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT DEFAULT 'pending' CHECK (status IN ('pending', 'synced', 'failed', 'dead_letter')),
    attempts INTEGER DEFAULT 0,
    last_attempt_at TIMESTAMP,
    next_retry_at TIMESTAMP,
    error_message TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    synced_at TIMESTAMP,
    claim_token TEXT,
    claim_expires_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_sync_queue_status ON outreach_sync_queue(status);
CREATE INDEX IF NOT EXISTS idx_sync_queue_next_retry ON outreach_sync_queue(next_retry_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_queue_event ON outreach_sync_queue(entity_type, entity_id, event_type);
"""


class OutreachSyncQueue:
    """Durable sync queue using SQLite or migration-managed PostgreSQL."""

    def __init__(self, db_path: str):
        self._postgres = str(db_path).startswith("pg:")
        self.db_path = str(db_path) if self._postgres else validate_sqlite_path(db_path)
        self._init_schema()

    def _connect(self):
        if self._postgres:
            from rflow.postgres_backend import PostgresBackend
            return PostgresBackend().connect_sync(self.db_path[3:], timeout=30.0)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self):
        if self._postgres:
            return
        conn = self._connect()
        try:
            conn.executescript(SYNC_QUEUE_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(outreach_sync_queue)"
            )}
            for name in ("claim_token", "claim_expires_at"):
                if name not in columns:
                    conn.execute(f"ALTER TABLE outreach_sync_queue ADD COLUMN {name} TEXT")
            conn.commit()
        finally:
            conn.close()

    def enqueue(self, event_type: str, entity_type: str, entity_id: str, payload: dict[str, Any]) -> str:
        """Enqueue a sync event, rejecting duplicate keys with different payloads."""
        conn = self._connect()
        try:
            event_id = self.enqueue_in_transaction(
                conn, event_type, entity_type, entity_id, payload, postgres=self._postgres,
            )
            conn.commit()
            return event_id
        except Exception as e:
            conn.rollback()
            logger.error(f"Enqueue failed: {e}")
            return ""
        finally:
            conn.close()

    @staticmethod
    def enqueue_in_transaction(
        conn, event_type: str, entity_type: str, entity_id: str, payload: dict[str, Any],
        *, postgres: bool,
    ) -> str:
        """Insert or verify an event without committing the caller's transaction."""
        event_id = str(uuid.uuid4())
        serialized = json.dumps(payload, sort_keys=True, allow_nan=False)
        if postgres:
            conn.execute("SELECT pg_advisory_xact_lock(7281, 53)")
        conn.execute(
            """INSERT INTO outreach_sync_queue
               (id, event_type, entity_type, entity_id, payload, status)
               VALUES (?, ?, ?, ?, ?, 'pending')
               ON CONFLICT(entity_type, entity_id, event_type) DO NOTHING""",
            (event_id, event_type, entity_type, entity_id, serialized),
        )
        row = conn.execute(
            """SELECT id, payload FROM outreach_sync_queue
               WHERE entity_type=? AND entity_id=? AND event_type=?""",
            (entity_type, entity_id, event_type),
        ).fetchone()
        if not row:
            raise RuntimeError("Sync queue conflict could not be resolved")
        existing = row["payload"]
        if isinstance(existing, str):
            existing = json.loads(existing)
        if json.dumps(existing, sort_keys=True, allow_nan=False) != serialized:
            raise ValueError("Sync queue event conflicts with existing payload")
        return row["id"]

    def get_pending(self, limit: int = 50) -> list[dict]:
        """Get pending sync events ready for retry."""
        conn = self._connect()
        try:
            if self._postgres:
                due = "next_retry_at <= timezone('UTC', clock_timestamp())"
                expired = "claim_expires_at <= timezone('UTC', clock_timestamp())"
            else:
                due = "julianday(next_retry_at) <= julianday('now')"
                expired = "julianday(claim_expires_at) <= julianday('now')"
            rows = conn.execute(
                f"""SELECT * FROM outreach_sync_queue
                   WHERE status = 'pending' AND (next_retry_at IS NULL OR {due})
                     AND (claim_expires_at IS NULL OR {expired})
                   ORDER BY created_at LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def claim_one(self, lease_seconds: int = 300, *, ordered: bool = False) -> dict | None:
        """Claim one due event with a fresh fencing token."""
        if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be a positive integer")
        if ordered and not self._postgres:
            raise ValueError("Ordered queue claims require PostgreSQL")
        token = str(uuid.uuid4())
        conn = self._connect()
        try:
            if self._postgres:
                head = (
                    "AND rflow_rowid = (SELECT min(rflow_rowid) FROM outreach_sync_queue "
                    "WHERE status IS NULL OR status <> 'synced')"
                    if ordered else ""
                )
                row = conn.execute(
                    f"""WITH candidate AS (
                           SELECT id FROM outreach_sync_queue
                           WHERE status='pending'
                             {head}
                             AND (next_retry_at IS NULL OR next_retry_at <= timezone('UTC', clock_timestamp()))
                             AND (claim_expires_at IS NULL OR claim_expires_at <= timezone('UTC', clock_timestamp()))
                           ORDER BY rflow_rowid
                           FOR UPDATE SKIP LOCKED LIMIT 1
                       )
                       UPDATE outreach_sync_queue q
                       SET claim_token=?, claim_expires_at=timezone(
                           'UTC', clock_timestamp() + (? * interval '1 second'))
                       FROM candidate WHERE q.id=candidate.id RETURNING q.*""",
                    (token, lease_seconds),
                ).fetchone()
            else:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """SELECT id FROM outreach_sync_queue WHERE status='pending'
                       AND (next_retry_at IS NULL OR julianday(next_retry_at) <= julianday('now'))
                       AND (claim_expires_at IS NULL OR julianday(claim_expires_at) <= julianday('now'))
                       ORDER BY created_at, id LIMIT 1"""
                ).fetchone()
                if row:
                    row = conn.execute(
                        """UPDATE outreach_sync_queue SET claim_token=?,
                           claim_expires_at=strftime('%Y-%m-%d %H:%M:%f', 'now', ?)
                           WHERE id=? RETURNING *""",
                        (token, f"+{lease_seconds} seconds", row["id"]),
                    ).fetchone()
            conn.commit()
            return dict(row) if row else None
        finally:
            conn.close()

    def _claim_condition(self, token: str | None) -> tuple[str, tuple]:
        if token is None:
            return "claim_token IS NULL", ()
        if self._postgres:
            unexpired = "claim_expires_at > timezone('UTC', clock_timestamp())"
        else:
            unexpired = "julianday(claim_expires_at) > julianday('now')"
        return f"claim_token = ? AND {unexpired}", (token,)

    def mark_synced(self, event_id: str, claim_token: str | None = None) -> bool:
        """Mark an event as successfully synced."""
        conn = self._connect()
        try:
            if self._postgres:
                conn.execute(
                    "SELECT id FROM outreach_sync_queue WHERE id = ? FOR UPDATE",
                    (event_id,),
                ).fetchone()
            else:
                conn.execute("BEGIN IMMEDIATE")
            condition, parameters = self._claim_condition(claim_token)
            now = "timezone('UTC', clock_timestamp())" if self._postgres else "CURRENT_TIMESTAMP"
            result = conn.execute(
                f"""UPDATE outreach_sync_queue
                   SET status = 'synced', synced_at = {now},
                       claim_token = NULL, claim_expires_at = NULL
                   WHERE id = ? AND status = 'pending' AND {condition}""",
                (event_id, *parameters),
            )
            conn.commit()
            return result.rowcount == 1
        except Exception as e:
            logger.error(f"mark_synced failed: {e}")
            return False
        finally:
            conn.close()

    def mark_delivery_started(self, event_id: str, claim_token: str) -> bool:
        """Hold an event before a non-idempotent remote request can be sent."""
        if not claim_token:
            raise ValueError("A delivery claim is required")
        conn = self._connect()
        try:
            if self._postgres:
                conn.execute(
                    "SELECT id FROM outreach_sync_queue WHERE id=? FOR UPDATE", (event_id,),
                ).fetchone()
            else:
                conn.execute("BEGIN IMMEDIATE")
            condition, parameters = self._claim_condition(claim_token)
            result = conn.execute(
                f"""UPDATE outreach_sync_queue SET status='failed', error_message=?
                    WHERE id=? AND status='pending' AND {condition}""",
                (AMBIGUOUS_DELIVERY, event_id, *parameters),
            )
            conn.commit()
            return result.rowcount == 1
        finally:
            conn.close()

    def mark_delivery_synced(self, event_id: str, claim_token: str) -> bool:
        """Acknowledge a held delivery only while its original claim is live."""
        if not claim_token:
            raise ValueError("A delivery claim is required")
        conn = self._connect()
        try:
            if self._postgres:
                conn.execute(
                    "SELECT id FROM outreach_sync_queue WHERE id=? FOR UPDATE", (event_id,),
                ).fetchone()
                now = "timezone('UTC', clock_timestamp())"
            else:
                conn.execute("BEGIN IMMEDIATE")
                now = "CURRENT_TIMESTAMP"
            condition, parameters = self._claim_condition(claim_token)
            result = conn.execute(
                f"""UPDATE outreach_sync_queue SET status='synced', synced_at={now},
                    error_message='', claim_token=NULL, claim_expires_at=NULL
                    WHERE id=? AND status='failed' AND error_message=? AND {condition}""",
                (event_id, AMBIGUOUS_DELIVERY, *parameters),
            )
            conn.commit()
            return result.rowcount == 1
        finally:
            conn.close()

    def mark_failed(
        self, event_id: str, error: str, max_attempts: int = 5,
        claim_token: str | None = None,
    ) -> bool:
        """Mark an event as failed and schedule retry with backoff."""
        conn = self._connect()
        try:
            if not self._postgres:
                conn.execute("BEGIN IMMEDIATE")
            condition, parameters = self._claim_condition(claim_token)
            lock = " FOR UPDATE" if self._postgres else ""
            row = conn.execute(
                f"""SELECT attempts FROM outreach_sync_queue
                    WHERE id = ? AND status = 'pending' AND {condition}{lock}""",
                (event_id, *parameters),
            ).fetchone()
            if row is None:
                return False
            attempts = row["attempts"] + 1
            if attempts >= max_attempts:
                status = "dead_letter"
                next_retry = None
            else:
                status = "pending"
                backoff = min(2 ** attempts * 60, 3600)  # max 1 hour
                next_retry = (datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat()
            now = "timezone('UTC', clock_timestamp())" if self._postgres else "CURRENT_TIMESTAMP"
            result = conn.execute(
                f"""UPDATE outreach_sync_queue
                   SET status = ?, attempts = ?, last_attempt_at = {now},
                       next_retry_at = ?, error_message = ?,
                       claim_token = NULL, claim_expires_at = NULL
                   WHERE id = ? AND status = 'pending' AND {condition}""",
                (status, attempts, next_retry, error[:500], event_id, *parameters),
            )
            conn.commit()
            return result.rowcount == 1
        except Exception as e:
            logger.error(f"mark_failed failed: {e}")
            return False
        finally:
            conn.close()

    def get_backlog_count(self) -> dict:
        """Get sync queue statistics."""
        conn = self._connect()
        try:
            return {
                "pending": conn.execute("SELECT COUNT(*) FROM outreach_sync_queue WHERE status = 'pending'").fetchone()[0],
                "failed": conn.execute("SELECT COUNT(*) FROM outreach_sync_queue WHERE status = 'failed'").fetchone()[0],
                "dead_letter": conn.execute("SELECT COUNT(*) FROM outreach_sync_queue WHERE status = 'dead_letter'").fetchone()[0],
                "synced": conn.execute("SELECT COUNT(*) FROM outreach_sync_queue WHERE status = 'synced'").fetchone()[0],
            }
        finally:
            conn.close()
