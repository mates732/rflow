"""Global first-touch reservation guard (v64).

One logical contact must receive exactly ONE initial outreach email,
globally across campaigns, approval paths, workers and processes.
Campaign IDs never create separate eligibility.

Canonical identity: (environment, normalized_email) where
normalized_email = strip().lower() — identical normalization to
prospect ingestion and the send gateway. Environments are fully
separated: test/demo identities never consume production eligibility
and vice versa.

Lifecycle: reserved -> sending -> sent | failed_definite | uncertain.
- Acquire is atomic (SQLite BEGIN IMMEDIATE + INSERT OR IGNORE under
  UNIQUE(environment, normalized_email); PostgreSQL advisory xact lock
  + INSERT ... ON CONFLICT DO NOTHING).
- A retry of the SAME logical message (same outbox_id or same
  idempotency_key) may re-acquire only while the row is still
  reserved/sending. ``sent`` and ``uncertain`` are hard terminal
  blocks for everyone, including the original claimant: an uncertain
  outcome is never automatically retried as a new first touch, and a
  completed first touch is never repeated. ``failed_definite`` means
  the provider definitively did NOT accept the message, so it may be
  re-acquired atomically (exactly one *successful* first touch).
- release() deletes the row ONLY from 'reserved' (evidence the
  provider was never called, e.g. daily-limit denial after acquire).
  Provider outcomes are never released.
- Failures raise; callers fail closed.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("rflow.first_touch")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS first_touch_reservations (
    id TEXT PRIMARY KEY,
    environment TEXT NOT NULL DEFAULT 'production',
    normalized_email TEXT NOT NULL,
    contact_id TEXT DEFAULT '',
    campaign_id TEXT DEFAULT '',
    outbox_id TEXT DEFAULT '',
    idempotency_key TEXT DEFAULT '',
    state TEXT NOT NULL DEFAULT 'reserved'
        CHECK(state IN ('reserved','sending','sent','failed_definite','uncertain')),
    provider_message_id TEXT DEFAULT '',
    daily_reservation_id TEXT DEFAULT '',
    error_message TEXT DEFAULT '',
    sent_at TIMESTAMP DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(environment, normalized_email)
);
CREATE INDEX IF NOT EXISTS idx_first_touch_state
    ON first_touch_reservations(environment, state);
CREATE INDEX IF NOT EXISTS idx_first_touch_campaign
    ON first_touch_reservations(campaign_id);
"""

TERMINAL_STATES = ("sent", "uncertain")


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


@dataclass
class AcquireResult:
    allowed: bool
    reservation_id: str = ""
    state: str = ""
    reason: str = ""  # acquired|owned_retry|duplicate_terminal|duplicate_inflight|invalid_identity
    existing_campaign_id: str = ""
    existing_outbox_id: str = ""


def _row_dict(cursor, row) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    cols = [d[0] for d in (cursor.description or [])]
    return dict(zip(cols, row))


class FirstTouchGuard:
    """Atomic global first-touch reservation (SQLite + PostgreSQL)."""

    def __init__(self, source: Any = None, *, db_path: str | Path | None = None,
                 environment: str | None = None):
        self.environment = (environment or "").strip().lower() or "production"
        resolved: Any = db_path
        if resolved is None and source is not None:
            if isinstance(source, (str, Path)):
                resolved = source
            elif hasattr(source, "db_path"):
                resolved = source.db_path
                env = getattr(source, "environment", "")
                if env:
                    self.environment = str(env).strip().lower() or self.environment
        if resolved is None:
            try:
                from rflow.state import DB_PATH
                resolved = DB_PATH
            except Exception:
                resolved = "data/rflow.db"
        self.db_path = str(resolved)
        self._postgres = False
        try:
            from rflow import storage
            self._postgres = bool(storage.manages_schema(self.db_path))
        except Exception:
            self._postgres = self.db_path.startswith("pg:")
        self._memory_conn = None
        self._memory_lock = threading.RLock()
        if self.db_path == ":memory:":
            self._memory_conn = self._open()
            self._memory_conn.executescript(_SCHEMA_SQL)
        elif not self._postgres:
            try:
                conn = self._open()
                try:
                    conn.executescript(_SCHEMA_SQL)
                finally:
                    conn.close()
            except Exception:
                logger.debug("FirstTouchGuard: schema ensure deferred", exc_info=True)

    # ── connections ────────────────────────────────────────────────────

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0,
                               isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _connection(self):
        if self._memory_conn is not None:
            with self._memory_lock:
                yield self._memory_conn, False
            return
        if self._postgres:
            from rflow import storage
            conn = storage.connect_sync(self.db_path)
            try:
                yield conn, True
            finally:
                conn.close()
        else:
            conn = self._open()
            try:
                yield conn, True
            finally:
                conn.close()

    def _lock(self, conn, email: str) -> None:
        if self._postgres:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))",
                         (f"first-touch:{self.environment}:{email}",))

    # ── core operations ────────────────────────────────────────────────

    def acquire(self, email: str, *, campaign_id: str = "", outbox_id: str = "",
                idempotency_key: str = "", contact_id: str = "") -> AcquireResult:
        norm = normalize_email(email)
        if not EMAIL_RE.match(norm):
            return AcquireResult(False, reason="invalid_identity", state="invalid")
        reservation_id = uuid.uuid4().hex
        now = datetime.now(UTC).isoformat()
        existing: dict[str, Any] | None = None
        for conn, _owns in self._connection():
            try:
                # Ensure table BEFORE BEGIN: sqlite executescript()
                # implicitly commits any open transaction.
                self._ensure_table(conn)
                conn.execute("BEGIN IMMEDIATE")
                self._lock(conn, norm)
                cur = conn.execute(
                    """INSERT OR IGNORE INTO first_touch_reservations
                       (id, environment, normalized_email, contact_id, campaign_id,
                        outbox_id, idempotency_key, state, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?)""",
                    (reservation_id, self.environment, norm, contact_id or "",
                     campaign_id or "", outbox_id or "", idempotency_key or "",
                     now, now))
                if cur.rowcount == 1:
                    conn.execute("COMMIT")
                    return AcquireResult(True, reservation_id=reservation_id,
                                         state="reserved", reason="acquired")
                cur = conn.execute(
                    """SELECT * FROM first_touch_reservations
                       WHERE environment=? AND normalized_email=?""",
                    (self.environment, norm))
                existing = _row_dict(cur, cur.fetchone())
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        if existing is None:
            raise RuntimeError("first-touch acquire: reservation row vanished")
        state = str(existing.get("state") or "")
        if state == "failed_definite":
            # Provider definitively did not accept: no first touch has
            # happened, so exactly one claimant may atomically take the
            # row back to 'reserved'. The conditional UPDATE guarantees
            # a single winner under concurrency.
            for conn, _owns in self._connection():
                try:
                    self._ensure_table(conn)
                    conn.execute("BEGIN IMMEDIATE")
                    self._lock(conn, norm)
                    cur = conn.execute(
                        """UPDATE first_touch_reservations
                           SET id=?, campaign_id=?, outbox_id=?, idempotency_key=?,
                               contact_id=?, state='reserved', provider_message_id='',
                               daily_reservation_id='', error_message='', sent_at='',
                               updated_at=CURRENT_TIMESTAMP
                           WHERE environment=? AND normalized_email=?
                             AND state='failed_definite'""",
                        (reservation_id, campaign_id or "", outbox_id or "",
                         idempotency_key or "", contact_id or "",
                         self.environment, norm))
                    won = cur.rowcount == 1
                    conn.execute("COMMIT")
                    if won:
                        return AcquireResult(True, reservation_id=reservation_id,
                                             state="reserved", reason="acquired")
                    break
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
            # Lost the race: re-read so the caller reports the true blocker.
            fresh = self.get(norm) or existing
            state = str(fresh.get("state") or "")
            existing = fresh
        owned = state in ("reserved", "sending") and (
            (outbox_id and str(existing.get("outbox_id") or "") == outbox_id)
            or (idempotency_key
                and str(existing.get("idempotency_key") or "") == idempotency_key))
        if owned:
            return AcquireResult(True, reservation_id=str(existing["id"]),
                                 state=state, reason="owned_retry",
                                 existing_campaign_id=str(existing.get("campaign_id") or ""),
                                 existing_outbox_id=str(existing.get("outbox_id") or ""))
        reason = "duplicate_terminal" if state in TERMINAL_STATES else "duplicate_inflight"
        return AcquireResult(False, reservation_id=str(existing["id"]), state=state,
                             reason=reason,
                             existing_campaign_id=str(existing.get("campaign_id") or ""),
                             existing_outbox_id=str(existing.get("outbox_id") or ""))

    def _ensure_table(self, conn) -> None:
        if not self._postgres:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS first_touch_reservations ("
                "id TEXT PRIMARY KEY, environment TEXT NOT NULL DEFAULT 'production',"
                " normalized_email TEXT NOT NULL, contact_id TEXT DEFAULT '',"
                " campaign_id TEXT DEFAULT '', outbox_id TEXT DEFAULT '',"
                " idempotency_key TEXT DEFAULT '',"
                " state TEXT NOT NULL DEFAULT 'reserved',"
                " provider_message_id TEXT DEFAULT '',"
                " daily_reservation_id TEXT DEFAULT '', error_message TEXT DEFAULT '',"
                " sent_at TIMESTAMP DEFAULT '',"
                " created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
                " updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
                " UNIQUE(environment, normalized_email));")

    def _transition(self, reservation_id: str, new_state: str, *,
                    provider_message_id: str = "", error: str = "",
                    daily_reservation_id: str = "", sent_at: str = "",
                    from_states: tuple[str, ...] | None = None) -> bool:
        if not reservation_id:
            return False
        sql = ("UPDATE first_touch_reservations SET state=?, updated_at=CURRENT_TIMESTAMP"
               ", provider_message_id=CASE WHEN ? != '' THEN ? ELSE provider_message_id END"
               ", error_message=CASE WHEN ? != '' THEN ? ELSE error_message END"
               ", daily_reservation_id=CASE WHEN ? != '' THEN ? ELSE daily_reservation_id END"
               ", sent_at=CASE WHEN ? != '' THEN ? ELSE sent_at END"
               " WHERE id=?")
        params: list[Any] = [new_state, provider_message_id, provider_message_id,
                             error, error, daily_reservation_id, daily_reservation_id,
                             sent_at, sent_at, reservation_id]
        if from_states:
            sql += f" AND state IN ({','.join('?' * len(from_states))})"
            params.extend(from_states)
        for conn, _owns in self._connection():
            try:
                self._ensure_table(conn)
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(sql, params)
                changed = cur.rowcount > 0
                conn.execute("COMMIT")
                return changed
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        return False

    def mark_sending(self, reservation_id: str) -> bool:
        return self._transition(reservation_id, "sending",
                                from_states=("reserved", "sending"))

    def mark_sent(self, reservation_id: str, provider_message_id: str = "",
                  *, daily_reservation_id: str = "") -> bool:
        return self._transition(
            reservation_id, "sent", provider_message_id=provider_message_id,
            daily_reservation_id=daily_reservation_id,
            sent_at=datetime.now(UTC).isoformat(),
            from_states=("reserved", "sending"))

    def mark_failed_definite(self, reservation_id: str, error: str = "") -> bool:
        return self._transition(reservation_id, "failed_definite", error=error[:500],
                                from_states=("reserved", "sending"))

    def mark_uncertain(self, reservation_id: str, error: str = "") -> bool:
        return self._transition(reservation_id, "uncertain", error=error[:500],
                                from_states=("reserved", "sending"))

    def release(self, reservation_id: str) -> bool:
        """Delete a never-sent reservation. Only from 'reserved': any
        sending/terminal state is evidence the provider may have been
        called, so the row (and its block) must survive."""
        if not reservation_id:
            return False
        for conn, _owns in self._connection():
            try:
                self._ensure_table(conn)
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "DELETE FROM first_touch_reservations WHERE id=? AND state='reserved'",
                    (reservation_id,))
                changed = cur.rowcount > 0
                conn.execute("COMMIT")
                return changed
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        return False

    def get(self, email: str) -> dict[str, Any] | None:
        norm = normalize_email(email)
        for conn, _owns in self._connection():
            try:
                self._ensure_table(conn)
                cur = conn.execute(
                    "SELECT * FROM first_touch_reservations WHERE environment=? AND normalized_email=?",
                    (self.environment, norm))
                return _row_dict(cur, cur.fetchone())
            except Exception:
                return None
        return None

    def stats(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        blocked = 0
        for conn, _owns in self._connection():
            try:
                self._ensure_table(conn)
                cur = conn.execute(
                    "SELECT state, COUNT(*) AS n FROM first_touch_reservations "
                    "WHERE environment=? GROUP BY state", (self.environment,))
                for row in cur.fetchall():
                    d = _row_dict(cur, row) or {}
                    counts[str(d.get("state"))] = int(d.get("n") or 0)
                try:
                    cur = conn.execute(
                        "SELECT COUNT(*) AS n FROM actions WHERE action_type='first_touch_blocked' "
                        "AND created_at >= datetime('now','-30 days')")
                    d = _row_dict(cur, cur.fetchone()) or {}
                    blocked = int(d.get("n") or 0)
                except Exception:
                    blocked = 0
            except Exception:
                return {"state": "error"}
        return {"state": "active", "environment": self.environment,
                "reserved": counts.get("reserved", 0),
                "sending": counts.get("sending", 0),
                "sent": counts.get("sent", 0),
                "failed_definite": counts.get("failed_definite", 0),
                "uncertain": counts.get("uncertain", 0),
                "blocked_duplicates_30d": blocked}

    def backfill_sent(self) -> int:
        """Seed sent reservations from historical successful first sends
        (outbound ledger first, then sent outbox step-1 rows). Earliest
        send wins per (environment, email); later duplicates stay as
        historical events but create no new eligibility. Idempotent."""
        created = 0
        now = datetime.now(UTC).isoformat()
        for conn, _owns in self._connection():
            try:
                self._ensure_table(conn)
                conn.execute("BEGIN IMMEDIATE")
                rows: list[dict[str, Any]] = []
                try:
                    cur = conn.execute(
                        """SELECT normalized_email, campaign_id, outbox_id,
                                  provider_message_id, sent_at, contact_id
                           FROM outbound_email_events
                           WHERE delivery_status='sent' AND sequence_number=1
                             AND email_type IN ('sequence','first_email')
                             AND environment=?
                           ORDER BY sent_at ASC""", (self.environment,))
                    rows.extend(_row_dict(cur, r) or {} for r in cur.fetchall())
                except Exception:
                    pass
                try:
                    cur = conn.execute(
                        """SELECT lower(trim(to_email)) AS normalized_email, campaign_id,
                                  id AS outbox_id, message_id AS provider_message_id,
                                  sent_at, prospect_id AS contact_id, environment
                           FROM outbox
                           WHERE status='sent' AND kind='sequence' AND step=1
                             AND environment=?
                           ORDER BY sent_at ASC""", (self.environment,))
                    rows.extend(_row_dict(cur, r) or {} for r in cur.fetchall())
                except Exception:
                    pass
                # Earliest send wins across BOTH sources.
                rows.sort(key=lambda r: str(r.get("sent_at") or ""))
                for row in rows:
                    norm = normalize_email(str(row.get("normalized_email") or ""))
                    if not EMAIL_RE.match(norm):
                        continue
                    cur = conn.execute(
                        """INSERT OR IGNORE INTO first_touch_reservations
                           (id, environment, normalized_email, contact_id, campaign_id,
                            outbox_id, state, provider_message_id, sent_at,
                            created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, 'sent', ?, ?, ?, ?)""",
                        (uuid.uuid4().hex, self.environment, norm,
                         str(row.get("contact_id") or ""),
                         str(row.get("campaign_id") or ""),
                         str(row.get("outbox_id") or ""),
                         str(row.get("provider_message_id") or ""),
                         str(row.get("sent_at") or ""), now, now))
                    created += 1 if cur.rowcount == 1 else 0
                conn.execute("COMMIT")
                return created
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        return created
