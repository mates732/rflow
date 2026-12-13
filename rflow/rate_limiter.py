"""Persistent rate limiting for email sending.

Implements configurable, persistent sending limits with SQLite or PostgreSQL.
Counters survive application restarts. Concurrent workers use atomic operations.
"""

from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from datetime import datetime, timezone, date
from typing import Optional
from rflow.database_config import validate_sqlite_path

logger = logging.getLogger("rflow.rate_limiter")


class RateLimiter:
    """Persistent rate limiter with transactional reservations."""

    def __init__(
        self,
        db_path: str,
        global_daily_limit: int = 50,
        per_sender_daily_limit: int = 30,
        per_domain_daily_limit: int = 5,
        min_delay_seconds: int = 60,
        max_consecutive_failures: int = 3,
        global_hourly_limit: int | None = None,
    ):
        if global_hourly_limit is not None and (
            not isinstance(global_hourly_limit, int)
            or isinstance(global_hourly_limit, bool)
            or global_hourly_limit < 1
        ):
            raise ValueError("global_hourly_limit must be a positive integer")
        self._postgres = str(db_path).startswith("pg:")
        self.db_path = str(db_path) if self._postgres else validate_sqlite_path(db_path)
        self.global_daily_limit = global_daily_limit
        self.per_sender_daily_limit = per_sender_daily_limit
        self.per_domain_daily_limit = per_domain_daily_limit
        self.min_delay_seconds = min_delay_seconds
        self.max_consecutive_failures = max_consecutive_failures
        self.global_hourly_limit = global_hourly_limit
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
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS rate_limit_counters (
                    id TEXT PRIMARY KEY,
                    counter_type TEXT NOT NULL,
                    counter_key TEXT NOT NULL,
                    date TEXT NOT NULL,
                    count INTEGER DEFAULT 0,
                    last_action_at TIMESTAMP,
                    UNIQUE(counter_type, counter_key, date)
                );

                CREATE TABLE IF NOT EXISTS rate_limit_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.commit()
        finally:
            conn.close()

    def _today(self) -> str:
        if self._postgres:
            conn = self._connect()
            try:
                return conn.execute(
                    "SELECT (timezone('UTC', clock_timestamp()))::date::text AS today"
                ).fetchone()["today"]
            finally:
                conn.close()
        return date.today().isoformat()

    def _lock_control(self, conn) -> None:
        if not self._postgres:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO rate_limit_state (key, value) VALUES ('control', '')
               ON CONFLICT(key) DO NOTHING"""
        )
        if self._postgres:
            conn.execute(
                "SELECT key FROM rate_limit_state WHERE key='control' FOR UPDATE"
            ).fetchone()

    def _increment_on(self, conn, counter_type: str, counter_key: str, today: str) -> int:
        now = "timezone('UTC', clock_timestamp())" if self._postgres else "CURRENT_TIMESTAMP"
        row = conn.execute(
            f"""INSERT INTO rate_limit_counters (id, counter_type, counter_key, date, count, last_action_at)
               VALUES (?, ?, ?, ?, 1, {now})
               ON CONFLICT(counter_type, counter_key, date)
               DO UPDATE SET count = rate_limit_counters.count + 1, last_action_at = {now}
               RETURNING count""",
            (f"{counter_type}:{counter_key}:{today}", counter_type, counter_key, today),
        ).fetchone()
        return row["count"]

    def _increment(self, counter_type: str, counter_key: str) -> int:
        """Atomically increment a counter and return new count."""
        today = self._today()
        conn = self._connect()
        try:
            self._lock_control(conn)
            count = self._increment_on(conn, counter_type, counter_key, today)
            conn.commit()
            return count
        finally:
            conn.close()

    def _get_count(self, counter_type: str, counter_key: str) -> int:
        today = self._today()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT count FROM rate_limit_counters WHERE counter_type = ? AND counter_key = ? AND date = ?",
                (counter_type, counter_key, today),
            ).fetchone()
            return row["count"] if row else 0
        finally:
            conn.close()

    def _get_last_action(self, counter_type: str, counter_key: str) -> Optional[datetime]:
        conn = self._connect()
        try:
            if self._postgres:
                row = conn.execute(
                    """SELECT MAX(last_action_at) AS last_action_at FROM rate_limit_counters
                       WHERE counter_type = ? AND counter_key = ?""",
                    (counter_type, counter_key),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT last_action_at FROM rate_limit_counters WHERE counter_type = ? AND counter_key = ? AND date = ?",
                    (counter_type, counter_key, self._today()),
                ).fetchone()
            if row and row["last_action_at"]:
                value = row["last_action_at"]
                parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
                return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
            return None
        finally:
            conn.close()

    def _hour_count_on(self, conn) -> int:
        recent = (
            "last_action_at > timezone('UTC', clock_timestamp()) - interval '1 hour'"
            if self._postgres else
            "julianday(last_action_at) > julianday('now', '-1 hour')"
        )
        return conn.execute(
            f"SELECT COUNT(*) AS count FROM rate_limit_counters "
            f"WHERE counter_type='hour_attempt' AND {recent}"
        ).fetchone()["count"]

    def check_can_send(self, sender: str, recipient_domain: str) -> tuple[bool, str]:
        """Check if sending is allowed. Returns (allowed, reason)."""
        # Global daily limit
        global_count = self._get_count("global", "all")
        if global_count >= self.global_daily_limit:
            return False, f"Global daily limit reached ({global_count}/{self.global_daily_limit})"

        # Per-sender daily limit
        sender_count = self._get_count("sender", sender)
        if sender_count >= self.per_sender_daily_limit:
            return False, f"Sender daily limit reached ({sender_count}/{self.per_sender_daily_limit})"

        # Per-domain daily limit
        domain_count = self._get_count("domain", recipient_domain)
        if domain_count >= self.per_domain_daily_limit:
            return False, f"Domain daily limit reached ({domain_count}/{self.per_domain_daily_limit})"

        if self.global_hourly_limit is not None:
            conn = self._connect()
            try:
                count = self._hour_count_on(conn)
            finally:
                conn.close()
            if count >= self.global_hourly_limit:
                return False, f"Global hourly limit reached ({count}/{self.global_hourly_limit})"

        # Minimum delay between messages
        last_action = self._get_last_action("global", "all")
        if last_action:
            elapsed = (datetime.now(timezone.utc) - last_action).total_seconds()
            if elapsed < self.min_delay_seconds:
                return False, f"Minimum delay not met ({elapsed:.0f}s < {self.min_delay_seconds}s)"

        # Check pause state
        if self.is_paused():
            return False, "Sending is paused due to repeated failures"

        return True, "ok"

    def record_send(self, sender: str, recipient_domain: str) -> None:
        """Record a successful send."""
        conn = self._connect()
        try:
            self._lock_control(conn)
            today = (
                conn.execute(
                    "SELECT (timezone('UTC', clock_timestamp()))::date::text AS today"
                ).fetchone()["today"] if self._postgres else self._today()
            )
            self._increment_on(conn, "global", "all", today)
            self._increment_on(conn, "sender", sender, today)
            self._increment_on(conn, "domain", recipient_domain, today)
            if self.global_hourly_limit is not None:
                self._increment_on(conn, "hour_attempt", str(uuid.uuid4()), today)
            conn.commit()
        finally:
            conn.close()

    def try_reserve(self, sender: str, recipient_domain: str) -> tuple[bool, str]:
        """Atomically check and consume a sending slot, even if delivery later fails."""
        conn = self._connect()
        try:
            self._lock_control(conn)
            today = (
                conn.execute(
                    "SELECT (timezone('UTC', clock_timestamp()))::date::text AS today"
                ).fetchone()["today"] if self._postgres else self._today()
            )
            for kind, key, limit, label in (
                ("global", "all", self.global_daily_limit, "Global"),
                ("sender", sender, self.per_sender_daily_limit, "Sender"),
                ("domain", recipient_domain, self.per_domain_daily_limit, "Domain"),
            ):
                row = conn.execute(
                    """SELECT count, last_action_at FROM rate_limit_counters
                       WHERE counter_type=? AND counter_key=? AND date=?""",
                    (kind, key, today),
                ).fetchone()
                count = row["count"] if row else 0
                if count >= limit:
                    return False, f"{label} daily limit reached ({count}/{limit})"
                if kind == "global":
                    if self._postgres:
                        last_row = conn.execute(
                            """SELECT MAX(last_action_at) AS last_action_at
                               FROM rate_limit_counters
                               WHERE counter_type='global' AND counter_key='all'"""
                        ).fetchone()
                    else:
                        last_row = row
                    value = last_row["last_action_at"] if last_row else None
                else:
                    value = None
                if value:
                    last = value if isinstance(value, datetime) else datetime.fromisoformat(value)
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    if self._postgres:
                        current = conn.execute(
                            "SELECT clock_timestamp() AS current_time"
                        ).fetchone()["current_time"]
                    else:
                        current = datetime.now(timezone.utc)
                    elapsed = (current - last).total_seconds()
                    if elapsed < self.min_delay_seconds:
                        return False, f"Minimum delay not met ({elapsed:.0f}s < {self.min_delay_seconds}s)"
            paused = conn.execute(
                "SELECT value FROM rate_limit_state WHERE key='paused'"
            ).fetchone()
            if paused and paused["value"] == "1":
                return False, "Sending is paused due to repeated failures"
            if self.global_hourly_limit is not None:
                count = self._hour_count_on(conn)
                if count >= self.global_hourly_limit:
                    return False, f"Global hourly limit reached ({count}/{self.global_hourly_limit})"
            self._increment_on(conn, "global", "all", today)
            self._increment_on(conn, "sender", sender, today)
            self._increment_on(conn, "domain", recipient_domain, today)
            if self.global_hourly_limit is not None:
                self._increment_on(conn, "hour_attempt", str(uuid.uuid4()), today)
            conn.commit()
            return True, "ok"
        finally:
            conn.close()

    def record_failure(self) -> bool:
        """Record a failure. Returns True if sending should be paused."""
        conn = self._connect()
        try:
            self._lock_control(conn)
            row = conn.execute(
                "SELECT value FROM rate_limit_state WHERE key = 'consecutive_failures'"
            ).fetchone()
            failures = int(row["value"]) if row else 0
            failures += 1
            conn.execute(
                """INSERT INTO rate_limit_state (key, value, updated_at) VALUES ('consecutive_failures', ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = CURRENT_TIMESTAMP""",
                (str(failures), str(failures)),
            )
            if failures >= self.max_consecutive_failures:
                conn.execute(
                    """INSERT INTO rate_limit_state (key, value, updated_at) VALUES ('paused', '1', CURRENT_TIMESTAMP)
                       ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = CURRENT_TIMESTAMP""",
                )
                logger.warning(f"Sending paused after {failures} consecutive failures")
                conn.commit()
                return True
            conn.commit()
            return False
        finally:
            conn.close()

    def record_success(self) -> None:
        """Reset consecutive failure counter on success."""
        conn = self._connect()
        try:
            self._lock_control(conn)
            conn.execute(
                """INSERT INTO rate_limit_state (key, value, updated_at) VALUES ('consecutive_failures', '0', CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET value = '0', updated_at = CURRENT_TIMESTAMP""",
            )
            conn.commit()
        finally:
            conn.close()

    def is_paused(self) -> bool:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM rate_limit_state WHERE key = 'paused'"
            ).fetchone()
            return row is not None and row["value"] == "1"
        finally:
            conn.close()

    def resume(self) -> None:
        """Resume sending after pause."""
        conn = self._connect()
        try:
            self._lock_control(conn)
            conn.execute(
                """INSERT INTO rate_limit_state (key, value, updated_at) VALUES ('paused', '0', CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET value = '0', updated_at = CURRENT_TIMESTAMP""",
            )
            conn.execute(
                """INSERT INTO rate_limit_state (key, value, updated_at) VALUES ('consecutive_failures', '0', CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET value = '0', updated_at = CURRENT_TIMESTAMP""",
            )
            conn.commit()
        finally:
            conn.close()

    def get_status(self) -> dict:
        return {
            "global_count": self._get_count("global", "all"),
            "global_limit": self.global_daily_limit,
            "paused": self.is_paused(),
            "per_sender_limit": self.per_sender_daily_limit,
            "per_domain_limit": self.per_domain_daily_limit,
            "min_delay_seconds": self.min_delay_seconds,
        }
