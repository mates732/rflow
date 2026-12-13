"""Permanent outbound email ledger (v61) + follow-up schedule persistence (v62).

``outbound_email_events`` is the single source of truth for every outbound
message: one row per individual email, written by SendGateway around the
provider call (reserved → sending → sent/failed/uncertain) with the actual
provider-acceptance timestamp in UTC and Europe/Prague local forms.

Rows are created *before* the provider call, so a crash or a failed later
write can never make a successful send disappear: ``reconcile()`` rebuilds
or repairs events from ``daily_reservations`` and sent ``outbox`` rows.

SQLite and PostgreSQL are both supported. On PostgreSQL the tables come
from the checksummed migration chain; on SQLite they are created by the
v61/v62 migrations (and defensively here for bare databases).
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger("rflow.outbound_ledger")

PRAGUE_TZ = ZoneInfo("Europe/Prague")
TIMEZONE_NAME = "Europe/Prague"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS outbound_email_events (
    id TEXT PRIMARY KEY,
    message_id TEXT DEFAULT '',
    provider_message_id TEXT DEFAULT '',
    contact_id TEXT DEFAULT '',
    normalized_email TEXT NOT NULL DEFAULT '',
    recipient_email TEXT DEFAULT '',
    campaign_id TEXT DEFAULT '',
    campaign_name TEXT DEFAULT '',
    sequence_number INTEGER DEFAULT 1,
    email_type TEXT DEFAULT '',
    subject TEXT DEFAULT '',
    body_hash TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    reserved_at TIMESTAMP DEFAULT '',
    sending_started_at TIMESTAMP DEFAULT '',
    sent_at TIMESTAMP DEFAULT '',
    sent_at_local TIMESTAMP DEFAULT '',
    sending_date_local TEXT DEFAULT '',
    timezone TEXT NOT NULL DEFAULT 'Europe/Prague',
    delivery_status TEXT NOT NULL DEFAULT 'created' CHECK (delivery_status IN ('created','reserved','sending','sent','failed','uncertain','cancelled')),
    provider_response TEXT DEFAULT '',
    idempotency_key TEXT DEFAULT '',
    daily_reservation_id TEXT DEFAULT '',
    outbox_id TEXT DEFAULT '',
    environment TEXT NOT NULL DEFAULT 'production',
    error_message TEXT DEFAULT '',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_outbound_events_email_sent
    ON outbound_email_events(normalized_email, sent_at);
CREATE INDEX IF NOT EXISTS idx_outbound_events_date_status
    ON outbound_email_events(sending_date_local, delivery_status);
CREATE INDEX IF NOT EXISTS idx_outbound_events_campaign
    ON outbound_email_events(campaign_id, sent_at);
CREATE INDEX IF NOT EXISTS idx_outbound_events_idempotency
    ON outbound_email_events(idempotency_key, environment) WHERE idempotency_key != '';
CREATE INDEX IF NOT EXISTS idx_outbound_events_reservation
    ON outbound_email_events(daily_reservation_id, environment) WHERE daily_reservation_id != '';
CREATE INDEX IF NOT EXISTS idx_outbound_events_provider_msg
    ON outbound_email_events(provider_message_id, environment) WHERE provider_message_id != '';
CREATE TABLE IF NOT EXISTS followup_schedules (
    id TEXT PRIMARY KEY,
    contact_id TEXT DEFAULT '',
    normalized_email TEXT NOT NULL DEFAULT '',
    campaign_id TEXT DEFAULT '',
    first_message_id TEXT DEFAULT '',
    provider_message_id TEXT DEFAULT '',
    first_outreach_sent_at TIMESTAMP DEFAULT '',
    first_outreach_sent_at_local TIMESTAMP DEFAULT '',
    first_outreach_sending_date TEXT DEFAULT '',
    business_days_required INTEGER DEFAULT 4,
    business_days_elapsed INTEGER DEFAULT 0,
    calculated_followup_eligible_at TIMESTAMP DEFAULT '',
    calculated_followup_eligible_date TEXT DEFAULT '',
    next_followup_at TIMESTAMP DEFAULT '',
    followup_status TEXT DEFAULT 'pending',
    followup_sequence_number INTEGER DEFAULT 1,
    followup_id TEXT DEFAULT '',
    excluded_weekends_json TEXT DEFAULT '[]',
    excluded_holidays_json TEXT DEFAULT '[]',
    delay_reason TEXT DEFAULT '',
    cancellation_reason TEXT DEFAULT '',
    last_schedule_recalculated_at TIMESTAMP DEFAULT '',
    environment TEXT NOT NULL DEFAULT 'production',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_followup_schedules_email
    ON followup_schedules(normalized_email, environment);
CREATE INDEX IF NOT EXISTS idx_followup_schedules_status_due
    ON followup_schedules(followup_status, next_followup_at);
CREATE INDEX IF NOT EXISTS idx_followup_schedules_provider_msg
    ON followup_schedules(provider_message_id, environment) WHERE provider_message_id != '';
"""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso_utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def _iso_local(moment: datetime) -> str:
    return _parse_dt(moment).astimezone(PRAGUE_TZ).isoformat()


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or "").strip()
        if not text:
            return _utcnow()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            try:
                moment = datetime.fromisoformat(text.replace(" ", "T"))
            except ValueError:
                return _utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def _rowdict(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    try:
        return dict(row)
    except Exception:
        return {str(k): row[k] for k in row.keys()} if hasattr(row, "keys") else {}


def body_hash(body: str) -> str:
    return hashlib.sha256((body or "").encode("utf-8", "replace")).hexdigest()


class OutboundLedger:
    """Synchronous ledger writer. Construct from a StateManager or a path."""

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
            from rflow.state import DB_PATH
            resolved = DB_PATH
        self.db_path = str(resolved)
        self._postgres = False
        try:
            from rflow import storage
            self._postgres = bool(storage.manages_schema(self.db_path))
        except Exception:
            self._postgres = str(self.db_path).startswith("pg:")
        if not self._postgres and self.db_path != ":memory:":
            try:
                conn = self._open_sqlite()
                try:
                    conn.executescript(_SCHEMA_SQL)
                finally:
                    conn.close()
            except Exception:
                logger.debug("OutboundLedger: schema ensure deferred", exc_info=True)

    # ── connections ──

    def _open_sqlite(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _connect(self):
        if self._postgres:
            from rflow import storage
            return storage.connect_sync(self.db_path)
        return self._open_sqlite()

    def _ensure_schema(self, conn) -> None:
        if self._postgres:
            return
        conn.executescript(_SCHEMA_SQL)

    # ── event lifecycle ──

    def create_event(
        self,
        *,
        normalized_email: str,
        email_type: str = "",
        sequence_number: int = 1,
        subject: str = "",
        body: str = "",
        contact_id: str = "",
        campaign_id: str = "",
        campaign_name: str = "",
        message_id: str = "",
        outbox_id: str = "",
        idempotency_key: str = "",
        daily_reservation_id: str = "",
        status: str = "reserved",
    ) -> str:
        """Insert the ledger row before the provider call. Returns event id."""
        event_id = uuid.uuid4().hex
        norm = (normalized_email or "").strip().lower()
        stamp = _iso_utc(_utcnow())
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """INSERT INTO outbound_email_events
                       (id, message_id, contact_id, normalized_email, recipient_email,
                        campaign_id, campaign_name, sequence_number, email_type,
                        subject, body_hash, created_at, reserved_at, delivery_status,
                        idempotency_key, daily_reservation_id, outbox_id, environment, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (event_id, message_id or outbox_id or event_id, contact_id or "",
                     norm, norm, campaign_id or "", campaign_name or campaign_id or "",
                     int(sequence_number or 1), email_type or "", subject or "",
                     body_hash(body), stamp, stamp, status, idempotency_key or "",
                     daily_reservation_id or "", outbox_id or "", self.environment, stamp),
                )
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            return event_id
        finally:
            conn.close()

    def _update_event(self, event_id: str, sql: str, params: tuple) -> bool:
        if not event_id:
            return False
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(sql, params)
                changed = getattr(cursor, "rowcount", 0) == 1
                conn.execute("COMMIT")
                return changed
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            conn.close()

    def mark_sending(self, event_id: str, started_at: datetime | None = None) -> bool:
        stamp = _iso_utc(started_at or _utcnow())
        return self._update_event(
            event_id,
            """UPDATE outbound_email_events
               SET delivery_status='sending', sending_started_at=?,
                   updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND environment=? AND delivery_status IN ('created','reserved','sending')""",
            (stamp, event_id, self.environment))

    def mark_sent(self, event_id: str, provider_message_id: str = "",
                  provider_response: str = "", sent_at: datetime | None = None) -> bool:
        """Record confirmed provider acceptance. `sent_at` must be the moment
        the provider accepted the message (gateway captures it on return)."""
        moment = _parse_dt(sent_at) if sent_at is not None else _utcnow()
        return self._update_event(
            event_id,
            """UPDATE outbound_email_events
               SET delivery_status='sent', provider_message_id=?,
                   provider_response=?, sent_at=?, sent_at_local=?,
                   sending_date_local=?, error_message='',
                   updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND environment=? AND delivery_status<>'sent'""",
            (provider_message_id or "", (provider_response or "")[:500],
             _iso_utc(moment), _iso_local(moment),
             moment.astimezone(PRAGUE_TZ).date().isoformat(),
             event_id, self.environment))

    def mark_failed(self, event_id: str, error: str = "", *,
                    uncertain: bool = False, provider_response: str = "") -> bool:
        status = "uncertain" if uncertain else "failed"
        return self._update_event(
            event_id,
            """UPDATE outbound_email_events
               SET delivery_status=?, error_message=?, provider_response=?,
                   updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND environment=? AND delivery_status<>'sent'""",
            (status, (error or "")[:500], (provider_response or "")[:500],
             event_id, self.environment))

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        if not event_id:
            return None
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM outbound_email_events WHERE id=? AND environment=?",
                (event_id, self.environment)).fetchone()
            return _rowdict(row) or None
        finally:
            conn.close()

    def list_events(self, *, date_from: str = "", date_to: str = "",
                    campaign_id: str = "", contact: str = "",
                    email_type: str = "", status: str = "",
                    limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        clauses = ["environment = ?"]
        params: list[Any] = [self.environment]
        if date_from:
            clauses.append("sending_date_local >= ?"); params.append(date_from)
        if date_to:
            clauses.append("sending_date_local <= ?"); params.append(date_to)
        if campaign_id:
            clauses.append("campaign_id = ?"); params.append(campaign_id)
        if contact:
            clauses.append("normalized_email = ?")
            params.append(contact.strip().lower())
        if email_type:
            clauses.append("email_type = ?"); params.append(email_type)
        if status:
            clauses.append("delivery_status = ?"); params.append(status)
        sql = ("SELECT * FROM outbound_email_events WHERE " + " AND ".join(clauses)
               + " ORDER BY COALESCE(NULLIF(sent_at,''), created_at) DESC LIMIT ? OFFSET ?")
        params.extend([int(limit), int(offset)])
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            return [_rowdict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
        finally:
            conn.close()

    def count_by_status(self) -> dict[str, int]:
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            rows = conn.execute(
                """SELECT delivery_status, COUNT(*) FROM outbound_email_events
                   WHERE environment=? GROUP BY delivery_status""",
                (self.environment,)).fetchall()
            return {str(_rowdict(r).get("delivery_status") or list(_rowdict(r).values())[0]):
                    int(list(_rowdict(r).values())[1]) for r in rows}
        finally:
            conn.close()

    # ── follow-up schedule persistence ──

    def upsert_followup_schedule(
        self,
        *,
        normalized_email: str,
        first_sent_at: datetime,
        contact_id: str = "",
        campaign_id: str = "",
        first_message_id: str = "",
        provider_message_id: str = "",
        followup_id: str = "",
        status: str = "pending",
        business_days_required: int = 4,
        window_start: str = "09:00",
        window_end: str = "20:00",
    ) -> dict[str, Any]:
        """Persist the 4-business-day decision for a first outreach.

        The first-outreach timestamps of an existing row are immutable;
        re-runs (restarts, rescheduling) only refresh elapsed/status.
        """
        from rflow.czech_calendar import calculate_eligibility, business_days_elapsed

        norm = (normalized_email or "").strip().lower()
        eligibility = calculate_eligibility(
            _parse_dt(first_sent_at), business_days_required=business_days_required,
            window_start=window_start, window_end=window_end)
        expl = eligibility.as_dict()
        stamp = _iso_utc(_utcnow())
        elapsed = business_days_elapsed(
            eligibility.first_sending_date, _utcnow().astimezone(PRAGUE_TZ).date())
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = None
                if provider_message_id:
                    existing = conn.execute(
                        """SELECT * FROM followup_schedules
                           WHERE provider_message_id=? AND environment=?
                           ORDER BY created_at DESC LIMIT 1""",
                        (provider_message_id, self.environment)).fetchone()
                if existing is None:
                    existing = conn.execute(
                        """SELECT * FROM followup_schedules
                           WHERE normalized_email=? AND environment=?
                             AND first_outreach_sending_date=?
                             AND followup_sequence_number=?
                           ORDER BY created_at DESC LIMIT 1""",
                        (norm, self.environment, expl["first_outreach_sending_date"],
                         int(business_days_required and 1 or 1))).fetchone()
                if existing is not None:
                    row = _rowdict(existing)
                    # First outreach identity/timestamps never change.
                    conn.execute(
                        """UPDATE followup_schedules
                           SET business_days_elapsed=?,
                               followup_status=CASE WHEN followup_status IN ('sent','cancelled','suppressed')
                                                    THEN followup_status ELSE ? END,
                               followup_id=CASE WHEN ? != '' THEN ? ELSE followup_id END,
                               contact_id=CASE WHEN ? != '' THEN ? ELSE contact_id END,
                               campaign_id=CASE WHEN ? != '' THEN ? ELSE campaign_id END,
                               first_message_id=CASE WHEN ? != '' THEN ? ELSE first_message_id END,
                               last_schedule_recalculated_at=?,
                               updated_at=CURRENT_TIMESTAMP
                           WHERE id=? AND environment=?""",
                        (elapsed, status, followup_id, followup_id,
                         contact_id, contact_id, campaign_id, campaign_id,
                         first_message_id, first_message_id, stamp,
                         row["id"], self.environment))
                    conn.execute("COMMIT")
                    return self.get_followup_schedule_row(row["id"]) or row
                schedule_id = uuid.uuid4().hex
                conn.execute(
                    """INSERT INTO followup_schedules
                       (id, contact_id, normalized_email, campaign_id, first_message_id,
                        provider_message_id, first_outreach_sent_at,
                        first_outreach_sent_at_local, first_outreach_sending_date,
                        business_days_required, business_days_elapsed,
                        calculated_followup_eligible_at, calculated_followup_eligible_date,
                        next_followup_at, followup_status, followup_sequence_number,
                        followup_id, excluded_weekends_json, excluded_holidays_json,
                        last_schedule_recalculated_at, environment, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (schedule_id, contact_id or "", norm, campaign_id or "",
                     first_message_id or "", provider_message_id or "",
                     expl["first_outreach_sent_at"], expl["first_outreach_sent_at_local"],
                     expl["first_outreach_sending_date"], business_days_required,
                     elapsed, expl["calculated_followup_eligible_at"],
                     expl["calculated_followup_eligible_date"],
                     expl["calculated_followup_eligible_at"], status, 1,
                     followup_id or "",
                     json.dumps(expl["excluded_weekends"]),
                     json.dumps(expl["excluded_holidays"]),
                     stamp, self.environment, stamp, stamp),
                )
                conn.execute("COMMIT")
                return self.get_followup_schedule_row(schedule_id) or {}
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            conn.close()

    def get_followup_schedule_row(self, schedule_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM followup_schedules WHERE id=? AND environment=?",
                (schedule_id, self.environment)).fetchone()
            return _rowdict(row) or None
        finally:
            conn.close()

    def latest_followup_schedule(self, normalized_email: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            row = conn.execute(
                """SELECT * FROM followup_schedules
                   WHERE normalized_email=? AND environment=?
                   ORDER BY COALESCE(NULLIF(calculated_followup_eligible_at,''), created_at) DESC
                   LIMIT 1""",
                ((normalized_email or "").strip().lower(), self.environment)).fetchone()
            return _rowdict(row) or None
        finally:
            conn.close()

    def list_followup_schedules(self, *, status: str = "", email: str = "",
                                limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        clauses = ["environment = ?"]; params: list[Any] = [self.environment]
        if status:
            clauses.append("followup_status = ?"); params.append(status)
        if email:
            clauses.append("normalized_email = ?"); params.append(email.strip().lower())
        sql = ("SELECT * FROM followup_schedules WHERE " + " AND ".join(clauses)
               + " ORDER BY COALESCE(NULLIF(next_followup_at,''), created_at) DESC LIMIT ? OFFSET ?")
        params.extend([int(limit), int(offset)])
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            return [_rowdict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
        finally:
            conn.close()

    def mark_followup_schedule_sent(self, normalized_email: str) -> bool:
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """UPDATE followup_schedules
                       SET followup_status='sent', next_followup_at='',
                           last_schedule_recalculated_at=?, updated_at=CURRENT_TIMESTAMP
                       WHERE id=(SELECT id FROM followup_schedules
                                 WHERE normalized_email=? AND environment=?
                                   AND followup_status IN ('pending','scheduled','eligible','deferred')
                                 ORDER BY calculated_followup_eligible_at DESC LIMIT 1)""",
                    (_iso_utc(_utcnow()), (normalized_email or "").strip().lower(),
                     self.environment))
                changed = getattr(cursor, "rowcount", 0) == 1
                conn.execute("COMMIT")
                return changed
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            conn.close()

    def mark_followup_schedule_cancelled(self, normalized_email: str, reason: str) -> bool:
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """UPDATE followup_schedules
                       SET followup_status='cancelled', cancellation_reason=?,
                           next_followup_at='', updated_at=CURRENT_TIMESTAMP
                       WHERE normalized_email=? AND environment=?
                         AND followup_status IN ('pending','scheduled','eligible','deferred')""",
                    ((reason or "")[:500], (normalized_email or "").strip().lower(),
                     self.environment))
                changed = (getattr(cursor, "rowcount", 0) or 0) > 0
                conn.execute("COMMIT")
                return changed
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            conn.close()

    # ── reconciliation ──

    def reconcile(self) -> dict[str, int]:
        """Repair ledger gaps from daily reservations and sent outbox rows.

        Idempotent: running it any number of times creates no duplicates
        (events are keyed by daily_reservation_id / outbox_id / provider id).
        """
        counts = {"events_from_reservations": 0, "events_from_outbox": 0,
                  "schedules_created": 0, "events_updated": 0}
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 1) Reservations with a terminal outcome but no event.
                try:
                    reservations = conn.execute(
                        """SELECT * FROM daily_reservations
                           WHERE environment=? AND state IN ('sent','failed','sending')""",
                        (self.environment,)).fetchall()
                except Exception:
                    reservations = []
                for raw in reservations:
                    res = _rowdict(raw)
                    existing = conn.execute(
                        """SELECT id, delivery_status FROM outbound_email_events
                           WHERE daily_reservation_id=? AND environment=? LIMIT 1""",
                        (res.get("id", ""), self.environment)).fetchone()
                    if existing is None and res.get("state") == "sending" \
                            and res.get("failure_certainty") != "uncertain":
                        continue  # genuinely in flight; not a gap yet
                    sent_moment = _parse_dt(res.get("sent_at") or res.get("updated_at")
                                            or res.get("created_at"))
                    status_map = {"sent": "sent", "failed": "failed", "sending": "uncertain"}
                    delivery = status_map.get(res.get("state", ""), "sent")
                    if existing is not None:
                        ev = _rowdict(existing)
                        if ev.get("delivery_status") not in ("reserved", "sending", "created"):
                            continue
                        if delivery == "sent" and ev.get("delivery_status") != "sent":
                            conn.execute(
                                """UPDATE outbound_email_events
                                   SET delivery_status='sent', provider_message_id=?,
                                       sent_at=?, sent_at_local=?, sending_date_local=?,
                                       updated_at=CURRENT_TIMESTAMP
                                   WHERE id=?""",
                                (res.get("provider_message_id", ""), _iso_utc(sent_moment),
                                 _iso_local(sent_moment),
                                 sent_moment.astimezone(PRAGUE_TZ).date().isoformat(),
                                 ev["id"]))
                            counts["events_updated"] += 1
                        elif delivery in ("failed", "uncertain") \
                                and ev.get("delivery_status") != delivery:
                            conn.execute(
                                "UPDATE outbound_email_events SET delivery_status=?, "
                                "error_message=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                (delivery, res.get("failure_certainty", ""), ev["id"]))
                            counts["events_updated"] += 1
                        continue
                    event_id = uuid.uuid4().hex
                    conn.execute(
                        """INSERT INTO outbound_email_events
                           (id, message_id, provider_message_id, normalized_email,
                            recipient_email, sequence_number, email_type, created_at,
                            reserved_at, sending_started_at, sent_at, sent_at_local,
                            sending_date_local, delivery_status, daily_reservation_id,
                            outbox_id, environment, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (event_id, res.get("outbox_id") or event_id,
                         res.get("provider_message_id", ""),
                         res.get("recipient", ""), res.get("recipient", ""),
                         int(res.get("step") or 1), res.get("kind", ""),
                         res.get("created_at", ""), res.get("created_at", ""),
                         res.get("created_at", ""),
                         _iso_utc(sent_moment) if delivery == "sent" else "",
                         _iso_local(sent_moment) if delivery == "sent" else "",
                         sent_moment.astimezone(PRAGUE_TZ).date().isoformat()
                         if delivery == "sent" else "",
                         delivery, res.get("id", ""), res.get("outbox_id", ""),
                         self.environment, _iso_utc(_utcnow())))
                    counts["events_from_reservations"] += 1

                # 2) Sent outbox rows with no ledger event (historical sends).
                try:
                    outbox_rows = conn.execute(
                        """SELECT * FROM outbox
                           WHERE status='sent' AND sent_at IS NOT NULL AND sent_at != ''
                             AND NOT EXISTS (SELECT 1 FROM outbound_email_events e
                                             WHERE e.outbox_id = outbox.id
                                               AND e.environment = ?)""",
                        (self.environment,)).fetchall()
                except Exception:
                    outbox_rows = []
                for raw in outbox_rows:
                    item = _rowdict(raw)
                    moment = _parse_dt(item.get("sent_at"))
                    event_id = uuid.uuid4().hex
                    conn.execute(
                        """INSERT INTO outbound_email_events
                           (id, message_id, provider_message_id, contact_id,
                            normalized_email, recipient_email, campaign_id,
                            sequence_number, email_type, subject, created_at,
                            reserved_at, sending_started_at, sent_at, sent_at_local,
                            sending_date_local, delivery_status, outbox_id,
                            environment, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (event_id, item.get("id", ""), item.get("message_id", ""),
                         item.get("prospect_id", ""),
                         (item.get("to_email") or "").strip().lower(),
                         (item.get("to_email") or "").strip().lower(),
                         item.get("campaign_id", ""), int(item.get("step") or 1),
                         item.get("kind", ""), item.get("subject", ""),
                         item.get("created_at", ""), item.get("created_at", ""),
                         item.get("created_at", ""), _iso_utc(moment),
                         _iso_local(moment),
                         moment.astimezone(PRAGUE_TZ).date().isoformat(),
                         "sent", item.get("id", ""), self.environment,
                         _iso_utc(_utcnow())))
                    counts["events_from_outbox"] += 1
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            conn.close()

        # 3) Follow-up schedules for first sends lacking one (outside the
        # event transaction so calendar errors defer instead of rolling back).
        try:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                firsts = conn.execute(
                    """SELECT * FROM outbound_email_events
                       WHERE environment=? AND delivery_status='sent'
                         AND sequence_number=1
                         AND email_type IN ('sequence','first_email','')
                       ORDER BY sent_at ASC LIMIT 500""",
                    (self.environment,)).fetchall()
            finally:
                conn.close()
            for raw in firsts:
                ev = _rowdict(raw)
                email = ev.get("normalized_email", "")
                if not email or not ev.get("sent_at"):
                    continue
                ev_provider = ev.get("provider_message_id") or ""
                ev_date = ev.get("sending_date_local") or ""
                existing_rows = self.list_followup_schedules(email=email)
                if any(
                    (ev_provider and r.get("provider_message_id") == ev_provider)
                    or (ev_date and r.get("first_outreach_sending_date") == ev_date)
                    for r in existing_rows
                ):
                    continue
                try:
                    self.upsert_followup_schedule(
                        normalized_email=email,
                        first_sent_at=_parse_dt(ev["sent_at"]),
                        contact_id=ev.get("contact_id", ""),
                        campaign_id=ev.get("campaign_id", ""),
                        first_message_id=ev.get("message_id", ""),
                        provider_message_id=ev.get("provider_message_id", ""),
                    )
                    counts["schedules_created"] += 1
                except Exception as exc:
                    logger.warning("reconcile: schedule for %s deferred: %s", email, exc)
        except Exception as exc:
            logger.warning("reconcile: schedule backfill skipped: %s", exc)
        return counts


def reconcile_outbound_ledger(source: Any = None, **kwargs: Any) -> dict[str, int]:
    return OutboundLedger(source, **kwargs).reconcile()
