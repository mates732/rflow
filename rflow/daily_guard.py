"""Atomic daily sending guard — hard Europe/Prague daily maximum.

Every automated send (cold, follow-up, reply, warmup) reserves a slot for
the current Prague calendar date *immediately before* the provider call.
The count check and the reservation insert run in a single
``BEGIN IMMEDIATE`` SQLite transaction with a busy timeout, so concurrent
workers/processes cannot race past the ceiling.

Schedule (settings key ``daily_sending_schedule``, alias
``daily_limit_schedule``): ramp [15, 15, 20, 25] anchored 2026-12-12
(Sat 15, Sun 15, Mon 20, Tue 25, Wed 30), then a permanent hard maximum of
30/day. No rollover of unused slots, no auto-increase, and the absolute
ceiling is 30 regardless of configuration.

Reservation lifecycle:
  reserved -> sending -> sent        (slot consumed)
  reserved/sending -> failed         (definite provider failure; slot freed)
  reserved/sending -> sending        (uncertain provider outcome; the slot
                                      stays consumed and is never released)
Pending ``reserved``/``sending`` rows therefore count against the day,
exactly like ``sent`` rows.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger("rflow.daily_guard")

PRAGUE_TZ = ZoneInfo("Europe/Prague")
TIMEZONE_NAME = "Europe/Prague"

DEFAULT_ANCHOR = date(2026, 12, 12)
DEFAULT_RAMP: tuple[int, ...] = (15, 15, 20, 25)
DEFAULT_PERMANENT = 30
HARD_CAP = 30
SETTINGS_KEY = "daily_sending_schedule"
SETTINGS_ALIAS_KEY = "daily_limit_schedule"

DEFAULT_SCHEDULE: dict[str, Any] = {
    "anchor": DEFAULT_ANCHOR.isoformat(),
    "ramp": list(DEFAULT_RAMP),
    "permanent": DEFAULT_PERMANENT,
    "timezone": TIMEZONE_NAME,
}

COUNTING_STATES = ("reserved", "sending", "sent")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_reservations (
    id TEXT PRIMARY KEY,
    prague_date TEXT NOT NULL,
    outbox_id TEXT DEFAULT '',
    idempotency_key TEXT DEFAULT '',
    recipient TEXT NOT NULL DEFAULT '',
    recipient_email TEXT DEFAULT '',
    kind TEXT DEFAULT '',
    step INTEGER DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'reserved' CHECK (state IN ('reserved','sending','sent','failed','cancelled')),
    failure_certainty TEXT DEFAULT '',
    provider_message_id TEXT DEFAULT '',
    environment TEXT NOT NULL DEFAULT 'production',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    sent_at TIMESTAMP DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_daily_reservations_date_state
    ON daily_reservations(prague_date, state, environment);
CREATE INDEX IF NOT EXISTS idx_daily_reservations_idempotency
    ON daily_reservations(idempotency_key, environment) WHERE idempotency_key != '';
CREATE INDEX IF NOT EXISTS idx_daily_reservations_outbox
    ON daily_reservations(outbox_id, environment) WHERE outbox_id != '';
CREATE TABLE IF NOT EXISTS daily_rejections (
    prague_date TEXT NOT NULL,
    environment TEXT NOT NULL DEFAULT 'production',
    rejected_count INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (prague_date, environment)
);
CREATE TABLE IF NOT EXISTS canary_reservations (
    id TEXT PRIMARY KEY,
    authorization_id TEXT NOT NULL DEFAULT '',
    prospect_id TEXT DEFAULT '',
    outbox_id TEXT DEFAULT '',
    daily_reservation_id TEXT DEFAULT '',
    prague_date TEXT DEFAULT '',
    state TEXT NOT NULL DEFAULT 'reserved',
    provider_message_id TEXT DEFAULT '',
    environment TEXT NOT NULL DEFAULT 'production',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    sent_at TIMESTAMP DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_canary_reservations_auth
    ON canary_reservations(environment, authorization_id, prague_date, state);
CREATE INDEX IF NOT EXISTS idx_canary_reservations_daily
    ON canary_reservations(daily_reservation_id, environment);
"""

# Canary hard caps (Controlled Recovery Protocol): the guard clamps any
# caller-supplied budget to these maxima inside the reservation txn.
CANARY_HARD_TOTAL_CAP = 3
CANARY_HARD_DAILY_CAP = 1
CANARY_CONSUMING_STATES = ("reserved", "sending", "sent", "uncertain")


def _utcnow_iso(now: datetime | None = None) -> str:
    value = now or datetime.now(UTC)
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value.isoformat()


def _row_value(row: Any, key: str | None, index: int) -> Any:
    """Cell access across sqlite3.Row and PostgreSQL dict rows."""
    if row is None:
        return None
    if key:
        try:
            return row[key]
        except Exception:
            pass
    try:
        return row[index]
    except Exception:
        return None


def _row_dict(row: Any) -> dict:
    if row is None:
        return {}
    try:
        return dict(row)
    except Exception:
        return {}


def prague_date_for(now: datetime | date | None = None) -> date:
    """The Europe/Prague calendar date for `now` (default: current time)."""
    if now is None:
        return datetime.now(UTC).astimezone(PRAGUE_TZ).date()
    if isinstance(now, date) and not isinstance(now, datetime):
        return now
    value = now
    if value.tzinfo is None:  # naive values are UTC, as stored in rFlow DBs
        value = value.replace(tzinfo=UTC)
    return value.astimezone(PRAGUE_TZ).date()


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return prague_date_for(value)
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def parse_schedule(raw: Any) -> dict[str, Any]:
    """Normalise a schedule (dict / list / JSON string) to the canonical dict.

    Falls back to the default ramp anchored 2026-12-12 on anything invalid.
    """
    data: Any = raw
    if isinstance(data, str) and data.strip():
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            data = None
    if isinstance(data, (list, tuple)):
        data = {"ramp": list(data)}
    if not isinstance(data, dict):
        return dict(DEFAULT_SCHEDULE)
    ramp_raw = data.get("ramp") or data.get("daily_limits") or data.get("limits") \
        or data.get("schedule") or []
    ramp: list[int] = []
    try:
        for item in ramp_raw:
            ramp.append(max(0, int(item)))
    except (TypeError, ValueError):
        ramp = []
    if not ramp:
        ramp = list(DEFAULT_RAMP)
    permanent_raw = data.get("permanent")
    if permanent_raw is None:
        permanent_raw = data.get("permanent_limit") or data.get("max_daily") \
            or data.get("daily_limit") or DEFAULT_PERMANENT
    try:
        permanent = max(0, int(permanent_raw))
    except (TypeError, ValueError):
        permanent = DEFAULT_PERMANENT
    anchor_raw = data.get("anchor") or data.get("start_date") or data.get("date") \
        or DEFAULT_ANCHOR.isoformat()
    try:
        anchor = _coerce_date(anchor_raw)
    except (TypeError, ValueError):
        anchor = DEFAULT_ANCHOR
    return {
        "anchor": anchor.isoformat(),
        "ramp": ramp,
        "permanent": permanent,
        "timezone": TIMEZONE_NAME,
    }


def limit_for_date(day: date | str | datetime, schedule: Any = None) -> int:
    """Hard daily limit for a Prague calendar date under `schedule`.

    Pure function: ramp offsets are calendar days from the anchor (no
    rollover); dates on/after the ramp end use the permanent ceiling.
    The absolute result never exceeds HARD_CAP (30).
    """
    sched = parse_schedule(schedule) if schedule is not None else dict(DEFAULT_SCHEDULE)
    target = _coerce_date(day)
    anchor = _coerce_date(sched["anchor"])
    ramp: list[int] = sched["ramp"]
    if target < anchor:
        limit = ramp[0]
    else:
        offset = (target - anchor).days
        limit = ramp[offset] if offset < len(ramp) else int(sched["permanent"])
    return max(0, min(int(limit), HARD_CAP))


@dataclass
class ReservationResult:
    allowed: bool
    reservation_id: str = ""
    prague_date: str = ""
    limit: int = 0
    used: int = 0
    reason: str = ""
    existing: bool = False
    state: str = ""
    canary_reservation_id: str = ""

    @property
    def ok(self) -> bool:
        return self.allowed

    @property
    def id(self) -> str:
        return self.reservation_id

    @property
    def date(self) -> str:
        return self.prague_date

    @property
    def count(self) -> int:
        return self.used

    @property
    def available(self) -> int:
        return max(0, self.limit - self.used)


@dataclass
class DailyStats:
    prague_date: str = ""
    date: str = ""
    limit: int = 0
    used: int = 0
    sent: int = 0
    reserved: int = 0
    sending: int = 0
    available: int = 0
    rejected: int = 0
    uncertain: int = 0
    timezone: str = TIMEZONE_NAME

    def as_dict(self) -> dict[str, Any]:
        return {
            "date": self.prague_date,
            "prague_date": self.prague_date,
            "limit": self.limit,
            "daily_limit": self.limit,
            "used": self.used,
            "sent": self.sent,
            "reserved": self.reserved,
            "sending": self.sending,
            "available": self.available,
            "remaining": self.available,
            "rejected": self.rejected,
            "uncertain": self.uncertain,
            "timezone": self.timezone,
        }


class DailySendingGuard:
    """Atomic daily reservation guard (SQLite and PostgreSQL).

    SQLite: ``BEGIN IMMEDIATE`` + busy timeout. PostgreSQL: transaction +
    ``pg_advisory_xact_lock`` per Prague date. Both count
    reserved+sending+sent rows for the Prague date, so the hard maximum
    holds under concurrency on either backend; failures raise (the
    gateway then fails closed) instead of silently disabling the guard.

    Construct from a StateManager, a database path, or nothing (the rFlow
    default database). On backends that manage their own schema
    (PostgreSQL) the guard is disabled and reservations are allowed
    unfettered — the existing Postgres rate limiter owns that backend.
    """

    def __init__(
        self,
        source: Any = None,
        *,
        db_path: str | Path | None = None,
        environment: str | None = None,
        schedule: Any = None,
        config: Any = None,
    ):
        self.environment = (environment or "").strip().lower() or "production"
        resolved_path: Any = db_path
        if resolved_path is None and source is not None:
            if isinstance(source, (str, Path)):
                resolved_path = source
            elif hasattr(source, "db_path"):
                resolved_path = source.db_path
                env = getattr(source, "environment", "")
                if env:
                    self.environment = str(env).strip().lower() or self.environment
        if resolved_path is None:
            try:
                from rflow.state import DB_PATH
                resolved_path = DB_PATH
            except Exception:
                resolved_path = "data/rflow.db"
        self.db_path = str(resolved_path)
        self._schedule_override = parse_schedule(schedule) if schedule is not None else None
        # Accept (but do not let config raise) the hard maximum: a config
        # value above the schedule/permanent ceiling is capped by HARD_CAP
        # in limit_for_date, and below it we honour the stricter cap.
        self._config_max: int | None = None
        cfg_value = None
        if config is not None:
            email_cfg = getattr(getattr(config, "channels", None), "email", None)
            cfg_value = getattr(email_cfg, "max_daily_sends", None)
            if cfg_value is None:
                cfg_value = getattr(config, "max_daily_sends", None)
        if cfg_value:
            try:
                parsed = int(cfg_value)
                if parsed > 0:
                    self._config_max = parsed
            except (TypeError, ValueError):
                pass
        self._disabled = False  # legacy flag: guard is never silently disabled
        self._postgres = False
        try:
            from rflow import storage
            self._postgres = bool(storage.manages_schema(self.db_path))
        except Exception:
            self._postgres = str(self.db_path).startswith("pg:")
        self._memory_conn: sqlite3.Connection | None = None
        self._memory_lock = threading.RLock()
        if self.db_path == ":memory:":
            self._memory_conn = self._open()
            self._ensure_schema(self._memory_conn)
        elif not self._postgres:
            try:
                conn = self._open()
                try:
                    self._ensure_schema(conn)
                finally:
                    conn.close()
            except Exception:
                logger.debug("DailySendingGuard: schema ensure deferred", exc_info=True)

    # ── connection handling ──

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _ensure_schema(self, conn) -> None:
        if self._postgres:
            return  # PostgreSQL schema is owned by the migration chain.
        conn.executescript(_SCHEMA_SQL)

    def _advisory_lock(self, conn, date_str: str) -> None:
        if self._postgres:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?))",
                (f"daily-guard:{date_str}:{self.environment}",))

    def _connection(self):
        """Return (connection, owns_connection)."""
        if self._memory_conn is not None:
            return self._memory_conn, False
        if self._postgres:
            from rflow import storage
            return storage.connect_sync(self.db_path), True
        return self._open(), True

    # ── schedule ──

    def _load_schedule(self, conn: sqlite3.Connection) -> dict[str, Any]:
        if self._schedule_override is not None:
            return self._schedule_override
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key IN (?, ?) ORDER BY CASE key WHEN ? THEN 0 ELSE 1 END LIMIT 1",
                (SETTINGS_KEY, SETTINGS_ALIAS_KEY, SETTINGS_KEY),
            ).fetchone()
            val = _row_value(row, "value", 0)
            if row and (val or "").strip():
                return parse_schedule(val)
        except Exception:
            pass
        return dict(DEFAULT_SCHEDULE)

    def limit_for_date(self, day: date | str | datetime) -> int:
        target = _coerce_date(day)
        if self._schedule_override is not None:
            schedule = self._schedule_override or dict(DEFAULT_SCHEDULE)
            limit = limit_for_date(target, schedule)
        else:
            try:
                conn, owns = self._connection()
                try:
                    schedule = self._load_schedule(conn)
                finally:
                    if owns:
                        conn.close()
            except Exception:
                schedule = dict(DEFAULT_SCHEDULE)
            limit = limit_for_date(target, schedule)
        if self._config_max is not None:
            limit = min(limit, self._config_max)
        return limit

    # Friendly aliases
    def daily_limit(self, day: date | str | datetime) -> int:
        return self.limit_for_date(day)

    def limit_for(self, day: date | str | datetime) -> int:
        return self.limit_for_date(day)

    def schedule(self) -> dict[str, Any]:
        if self._schedule_override is not None:
            return self._schedule_override or dict(DEFAULT_SCHEDULE)
        try:
            conn, owns = self._connection()
            try:
                return self._load_schedule(conn)
            finally:
                if owns:
                    conn.close()
        except Exception:
            return dict(DEFAULT_SCHEDULE)

    # ── core reservation ──

    def try_reserve(
        self,
        recipient: str = "",
        *,
        to_email: str = "",
        email: str = "",
        outbox_id: str = "",
        idempotency_key: str = "",
        kind: str = "",
        step: int = 1,
        now: datetime | None = None,
        prague_date: str | date | None = None,
        canary_authorization_id: str = "",
        canary_prospect_id: str = "",
        canary_max_total: int = 0,
        canary_max_daily: int = 0,
    ) -> ReservationResult:
        target = _coerce_date(prague_date) if prague_date is not None else prague_date_for(now)
        date_str = target.isoformat()
        recip = (recipient or to_email or email or "").strip().lower()
        explicit_key = (idempotency_key or "").strip()
        stored_key = explicit_key or (f"outbox:{outbox_id}" if outbox_id else "")
        conn, owns = self._connection()
        try:
            self._ensure_schema(conn)
            schedule = self._load_schedule(conn)
            limit = limit_for_date(target, schedule)
            if self._config_max is not None:
                limit = min(limit, self._config_max)
            conn.execute("BEGIN IMMEDIATE")
            self._advisory_lock(conn, date_str)
            try:
                order = "created_at DESC, id DESC" if self._postgres else "created_at DESC, rowid DESC"
                if stored_key:
                    if explicit_key:
                        existing = conn.execute(
                            "SELECT * FROM daily_reservations"
                            + " WHERE idempotency_key = ? AND environment = ?"
                            + "   AND state IN ('reserved','sending','sent')"
                            + f" ORDER BY {order} LIMIT 1",
                            (stored_key, self.environment),
                        ).fetchone()
                    else:
                        existing = conn.execute(
                            "SELECT * FROM daily_reservations"
                            + " WHERE idempotency_key = ? AND environment = ?"
                            + "   AND prague_date = ?"
                            + "   AND state IN ('reserved','sending','sent')"
                            + f" ORDER BY {order} LIMIT 1",
                            (stored_key, self.environment, date_str),
                        ).fetchone()
                    if existing is not None:
                        used = self._count_locked(conn, date_str)
                        daily_id = _row_value(existing, "id", 0)
                        canary_id = ""
                        if canary_authorization_id:
                            crow = conn.execute(
                                "SELECT id FROM canary_reservations "
                                "WHERE daily_reservation_id = ? AND environment = ? "
                                "ORDER BY created_at DESC LIMIT 1",
                                (daily_id, self.environment),
                            ).fetchone()
                            canary_id = str(_row_value(crow, "id", 0) or "") if crow else ""
                        conn.execute("COMMIT")
                        state = _row_value(existing, "state", 8) or ""
                        if state == "reserved":
                            return ReservationResult(
                                allowed=True, reservation_id=daily_id,
                                prague_date=date_str, limit=limit, used=used,
                                reason="existing_reservation", existing=True, state=state,
                                canary_reservation_id=canary_id)
                        return ReservationResult(
                            allowed=False, reservation_id=daily_id,
                            prague_date=date_str, limit=limit, used=used,
                            reason=f"idempotency_{state}", existing=True, state=state,
                            canary_reservation_id=canary_id)
                used = self._count_locked(conn, date_str)
                if used >= limit:
                    conn.execute(
                        """INSERT INTO daily_rejections (prague_date, environment, rejected_count, updated_at)
                           VALUES (?, ?, 1, CURRENT_TIMESTAMP)
                           ON CONFLICT(prague_date, environment) DO UPDATE SET
                               rejected_count = rejected_count + 1,
                               updated_at = CURRENT_TIMESTAMP""",
                        (date_str, self.environment),
                    )
                    conn.execute("COMMIT")
                    return ReservationResult(
                        allowed=False, prague_date=date_str, limit=limit, used=used,
                        reason="daily_limit", state="")
                reservation_id = uuid.uuid4().hex
                stamp = _utcnow_iso(now)
                # ── Canary budget (atomic, same transaction) ──
                # Hard-clamped here: <=3 total, <=1/Prague day for the
                # authorization. Consuming states count; failed_definite
                # and released pre-provider rows free their slot.
                canary_id = ""
                if canary_authorization_id:
                    total_cap = min(int(canary_max_total or 0), CANARY_HARD_TOTAL_CAP)
                    daily_cap = min(int(canary_max_daily or 0), CANARY_HARD_DAILY_CAP)
                    placeholders = ",".join("?" for _ in CANARY_CONSUMING_STATES)
                    crow = conn.execute(
                        "SELECT "
                        "SUM(CASE WHEN state IN (%s) THEN 1 ELSE 0 END), "
                        "SUM(CASE WHEN prague_date = ? AND state IN (%s) THEN 1 ELSE 0 END) "
                        "FROM canary_reservations WHERE authorization_id = ? AND environment = ?"
                        % (placeholders, placeholders),
                        (*CANARY_CONSUMING_STATES, date_str,
                         *CANARY_CONSUMING_STATES,
                         canary_authorization_id, self.environment),
                    ).fetchone()
                    c_total = int(_row_value(crow, None, 0) or 0) if crow else 0
                    c_today = int(_row_value(crow, None, 1) or 0) if crow else 0
                    if total_cap <= 0 or daily_cap <= 0 or c_total >= total_cap or c_today >= daily_cap:
                        conn.execute("ROLLBACK")
                        return ReservationResult(
                            allowed=False, prague_date=date_str, limit=limit, used=used,
                            reason="canary_limit", state="")
                    canary_id = uuid.uuid4().hex
                conn.execute(
                    """INSERT INTO daily_reservations
                       (id, prague_date, outbox_id, idempotency_key, recipient,
                        recipient_email, kind, step, state, environment,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?)""",
                    (reservation_id, date_str, outbox_id or "", stored_key, recip,
                     recip, kind or "", int(step or 1), self.environment, stamp, stamp),
                )
                if canary_id:
                    conn.execute(
                        """INSERT INTO canary_reservations
                           (id, authorization_id, prospect_id, outbox_id,
                            daily_reservation_id, prague_date, state, environment,
                            created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?)""",
                        (canary_id, canary_authorization_id, canary_prospect_id or "",
                         outbox_id or "", reservation_id, date_str,
                         self.environment, stamp, stamp),
                    )
                conn.execute("COMMIT")
                return ReservationResult(
                    allowed=True, reservation_id=reservation_id, prague_date=date_str,
                    limit=limit, used=used + 1, state="reserved",
                    canary_reservation_id=canary_id)
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            if owns:
                conn.close()

    # Alias used by most callers.
    def reserve(self, *args: Any, **kwargs: Any) -> ReservationResult:
        return self.try_reserve(*args, **kwargs)

    def _count_locked(self, conn: sqlite3.Connection, date_str: str) -> int:
        row = conn.execute(
            """SELECT COUNT(*) FROM daily_reservations
               WHERE prague_date = ? AND environment = ?
                 AND state IN ('reserved','sending','sent')""",
            (date_str, self.environment),
        ).fetchone()
        return int(_row_value(row, None, 0) or 0)

    def count_for_date(self, day: date | str | datetime | None = None, *,
                       now: datetime | None = None) -> int:
        target = _coerce_date(day) if day is not None else prague_date_for(now)
        conn, owns = self._connection()
        try:
            self._ensure_schema(conn)
            return self._count_locked(conn, target.isoformat())
        finally:
            if owns:
                conn.close()

    used_count = count_for_date

    # ── lifecycle transitions ──

    def _transition(self, reservation_id: str, *, allowed_from: tuple[str, ...],
                    new_state: str, extra_sql: str = "",
                    params: tuple = ()) -> bool:
        if not reservation_id:
            return True
        conn, owns = self._connection()
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                placeholders = ",".join("?" for _ in allowed_from)
                sql = (f"UPDATE daily_reservations SET state = ?, updated_at = CURRENT_TIMESTAMP{extra_sql} "
                       f"WHERE id = ? AND environment = ? AND state IN ({placeholders})")
                cursor = conn.execute(sql, (new_state, *params, reservation_id,
                                            self.environment, *allowed_from))
                updated = cursor.rowcount == 1
                if not updated:
                    row = conn.execute(
                        "SELECT state FROM daily_reservations WHERE id = ? AND environment = ?",
                        (reservation_id, self.environment)).fetchone()
                    updated = bool(row and _row_value(row, "state", 0) == new_state)
                conn.execute("COMMIT")
                return updated
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            if owns:
                conn.close()

    def mark_sending(self, reservation_id: str) -> bool:
        return self._transition(reservation_id,
                                allowed_from=("reserved", "sending"), new_state="sending")

    begin_sending = mark_sending

    def mark_sent(self, reservation_id: str, provider_message_id: str = "", *,
                  message_id: str = "") -> bool:
        pid = provider_message_id or message_id or ""
        stamp = _utcnow_iso()
        return self._transition(
            reservation_id, allowed_from=("reserved", "sending", "sent"),
            new_state="sent",
            extra_sql=", provider_message_id = CASE WHEN ? != '' THEN ? ELSE provider_message_id END, sent_at = ?",
            params=(pid, pid, stamp))

    record_success = mark_sent
    complete = mark_sent

    def release(self, reservation_id: str, *, failure_certainty: str = "definite",
                uncertain: bool = False, error: str = "") -> bool:
        """Release a reservation after a provider failure.

        Definite failures free the slot (state ``failed``). Uncertain
        outcomes keep the slot consumed (state ``sending``) — the message
        may have been accepted, so it must never be silently re-sent.
        Already-sent reservations are never released.
        """
        if not reservation_id:
            return True
        is_uncertain = uncertain or (failure_certainty or "").strip().lower() in (
            "uncertain", "unknown", "maybe", "ambiguous")
        if is_uncertain:
            return self._transition(
                reservation_id, allowed_from=("reserved", "sending"),
                new_state="sending",
                extra_sql=", failure_certainty = 'uncertain'")
        return self._transition(
            reservation_id, allowed_from=("reserved", "sending"),
            new_state="failed",
            extra_sql=", failure_certainty = 'definite'")

    def mark_failed(self, reservation_id: str, **kwargs: Any) -> bool:
        return self.release(reservation_id, **kwargs)

    fail = mark_failed
    record_failure = mark_failed

    def release_definite(self, reservation_id: str) -> bool:
        return self.release(reservation_id, failure_certainty="definite")

    def retain_uncertain(self, reservation_id: str) -> bool:
        return self.release(reservation_id, failure_certainty="uncertain", uncertain=True)

    def cancel(self, reservation_id: str) -> bool:
        if not reservation_id:
            return True
        return self._transition(reservation_id,
                                allowed_from=("reserved", "sending"), new_state="cancelled")

    def get_reservation(self, reservation_id: str) -> dict[str, Any] | None:
        if not reservation_id:
            return None
        conn, owns = self._connection()
        try:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM daily_reservations WHERE id = ? AND environment = ?",
                (reservation_id, self.environment)).fetchone()
            return _row_dict(row) or None
        finally:
            if owns:
                conn.close()

    # ── canary reservation lifecycle (same connection discipline) ──

    def _canary_transition(self, canary_id: str, *, allowed_from: tuple[str, ...],
                           new_state: str, extra_sql: str = "", params: tuple = ()) -> bool:
        if not canary_id:
            return True
        conn, owns = self._connection()
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                placeholders = ",".join("?" for _ in allowed_from)
                sql = (f"UPDATE canary_reservations SET state = ?, updated_at = CURRENT_TIMESTAMP{extra_sql} "
                       f"WHERE id = ? AND environment = ? AND state IN ({placeholders})")
                cursor = conn.execute(sql, (new_state, *params, canary_id,
                                            self.environment, *allowed_from))
                updated = cursor.rowcount == 1
                if not updated:
                    row = conn.execute(
                        "SELECT state FROM canary_reservations WHERE id = ? AND environment = ?",
                        (canary_id, self.environment)).fetchone()
                    updated = bool(row and _row_value(row, "state", 0) == new_state)
                conn.execute("COMMIT")
                return updated
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            if owns:
                conn.close()

    def canary_mark_sending(self, canary_id: str) -> bool:
        return self._canary_transition(
            canary_id, allowed_from=("reserved", "sending"), new_state="sending")

    def canary_mark_sent(self, canary_id: str, provider_message_id: str = "") -> bool:
        stamp = _utcnow_iso()
        return self._canary_transition(
            canary_id, allowed_from=("reserved", "sending", "sent"), new_state="sent",
            extra_sql=", provider_message_id = CASE WHEN ? != '' THEN ? ELSE provider_message_id END, sent_at = ?",
            params=(provider_message_id or "", provider_message_id or "", stamp))

    def canary_mark_failed_definite(self, canary_id: str) -> bool:
        return self._canary_transition(
            canary_id, allowed_from=("reserved", "sending"), new_state="failed_definite")

    def canary_mark_uncertain(self, canary_id: str) -> bool:
        return self._canary_transition(
            canary_id, allowed_from=("reserved", "sending"), new_state="uncertain")

    def canary_release_pre_provider(self, canary_id: str) -> bool:
        """Release only when the provider was provably never called."""
        return self._canary_transition(
            canary_id, allowed_from=("reserved",), new_state="released")

    def get_canary_reservation(self, canary_id: str) -> dict[str, Any] | None:
        if not canary_id:
            return None
        conn, owns = self._connection()
        try:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM canary_reservations WHERE id = ? AND environment = ?",
                (canary_id, self.environment)).fetchone()
            return _row_dict(row) or None
        finally:
            if owns:
                conn.close()

    def get_canary_reservation_for_daily(self, daily_reservation_id: str) -> dict[str, Any] | None:
        if not daily_reservation_id:
            return None
        conn, owns = self._connection()
        try:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM canary_reservations WHERE daily_reservation_id = ? "
                "AND environment = ? ORDER BY created_at DESC LIMIT 1",
                (daily_reservation_id, self.environment)).fetchone()
            return _row_dict(row) or None
        finally:
            if owns:
                conn.close()

    def canary_counts(self, authorization_id: str, *,
                      prague_date: str | date | None = None) -> dict[str, Any]:
        """Consuming counts (reserved|sending|sent|uncertain) for an authorization."""
        target = _coerce_date(prague_date) if prague_date is not None else prague_date_for(None)
        result = {"total_used": 0, "today_used": 0, "prague_date": target.isoformat(),
                  "by_state": {}}
        if not authorization_id:
            return result
        conn, owns = self._connection()
        try:
            self._ensure_schema(conn)
            placeholders = ",".join("?" for _ in CANARY_CONSUMING_STATES)
            for row in conn.execute(
                    "SELECT state, COUNT(*) FROM canary_reservations "
                    f"WHERE authorization_id = ? AND environment = ? AND state IN ({placeholders}) "
                    "GROUP BY state",
                    (authorization_id, self.environment, *CANARY_CONSUMING_STATES)):
                st = str(_row_value(row, "state", 0) or "")
                result["by_state"][st] = int(_row_value(row, None, 1) or 0)
            result["total_used"] = sum(result["by_state"].values())
            row = conn.execute(
                "SELECT COUNT(*) FROM canary_reservations WHERE authorization_id = ? "
                f"AND environment = ? AND prague_date = ? AND state IN ({placeholders})",
                (authorization_id, self.environment, target.isoformat(),
                 *CANARY_CONSUMING_STATES)).fetchone()
            result["today_used"] = int(_row_value(row, None, 0) or 0) if row else 0
            return result
        finally:
            if owns:
                conn.close()

    # ── stats ──

    def stats(self, now: datetime | None = None, *,
              prague_date: str | date | None = None) -> dict[str, Any]:
        target = _coerce_date(prague_date) if prague_date is not None else prague_date_for(now)
        date_str = target.isoformat()
        limit = self.limit_for_date(target)
        counts = {"reserved": 0, "sending": 0, "sent": 0}
        rejected = 0
        uncertain = 0
        if True:
            conn, owns = self._connection()
            try:
                self._ensure_schema(conn)
                for row in conn.execute(
                        """SELECT state, COUNT(*) FROM daily_reservations
                           WHERE prague_date = ? AND environment = ?
                             AND state IN ('reserved','sending','sent')
                           GROUP BY state""", (date_str, self.environment)):
                    counts[str(_row_value(row, 'state', 0) or '')] = int(_row_value(row, None, 1) or 0)
                row = conn.execute(
                    "SELECT rejected_count FROM daily_rejections WHERE prague_date = ? AND environment = ?",
                    (date_str, self.environment)).fetchone()
                rejected = int(_row_value(row, 'rejected_count', 0) or 0) if row else 0
                urow = conn.execute(
                    "SELECT COUNT(*) FROM daily_reservations"
                    " WHERE prague_date = ? AND environment = ?"
                    " AND state = 'sending' AND failure_certainty = 'uncertain'",
                    (date_str, self.environment)).fetchone()
                uncertain = int(_row_value(urow, None, 0) or 0) if urow else 0
            finally:
                if owns:
                    conn.close()
        used = sum(counts.values())
        return DailyStats(
            prague_date=date_str, date=date_str, limit=limit, used=used,
            sent=counts["sent"], reserved=counts["reserved"], sending=counts["sending"],
            available=max(0, limit - used), rejected=rejected, uncertain=uncertain,
            timezone=TIMEZONE_NAME).as_dict()

    get_stats = stats
    daily_stats = stats


# Backwards-friendly shorter alias.
DailyGuard = DailySendingGuard
