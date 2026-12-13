"""Outreach ledger: durable central record of outreach history and recipient-level sending state.

This module provides the anti-spam and outreach lifecycle engine for R FLOW.
It implements:

- Atomic first-email reservation (database-level uniqueness on normalized_email)
- Follow-up scheduling (4 working days, Europe/Prague, excluding weekends + holidays)
- Reply detection and follow-up cancellation
- Rate limiting and suppression checks

SQLite owns local schema initialization. PostgreSQL schema changes are
provisioned through the checksummed PostgreSQL migration chain.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from rflow.database_config import validate_sqlite_path

logger = logging.getLogger("rflow.outreach_ledger")

PRAGUE_TZ = ZoneInfo("Europe/Prague")
MAX_CLAIM_LIFETIME_SECONDS = 1200
_LEDGER_FOREIGN_KEY_TABLES = (
    "outreach_contacts",
    "outreach_messages",
    "outreach_events",
    "outreach_suppressions",
    "outreach_followups",
    "outreach_followup_draft_queue",
    "anti_template_fingerprints",
)

# ── Czech public holidays ────────────────────────────────────────────────
# Central calendar (rflow/czech_calendar.py): statutory fixed dates plus
# computed Easter holidays for every verified year. The 2026 frozenset is
# kept for backwards compatibility with callers/tests that import it.
from rflow.czech_calendar import (  # noqa: E402
    HolidayCalendarUnavailable,
    calculate_eligibility,
    czech_public_holidays,
    is_business_day as _central_is_business_day,
)

CZECH_HOLIDAYS_2026 = frozenset(
    day.isoformat() for day in czech_public_holidays(2026))


def normalize_email(email: str) -> str:
    """Normalize an email address: trim whitespace and lowercase.

    Does NOT remove plus-addressing or modify the local part beyond case.
    """
    return (email or "").strip().lower()


def is_working_day(dt: datetime, holidays: frozenset[str] | None = None) -> bool:
    """Check if a datetime falls on a working day (Mon-Fri, not a holiday).

    With no explicit holiday set this uses the central Czech calendar;
    an explicit ``holidays`` set (legacy/test overrides) is honoured.
    """
    if dt.weekday() >= 5:
        return False
    if holidays is not None:
        return dt.strftime("%Y-%m-%d") not in holidays
    return _central_is_business_day(dt.date())


def add_working_days(start: datetime, days: int, holidays: frozenset[str] | None = None) -> datetime:
    """Add `days` working days to `start`, skipping weekends and holidays.

    The start date itself is NOT counted (first working day after start).
    """
    current = start
    added = 0
    while added < days:
        current = current + timedelta(days=1)
        if is_working_day(current, holidays):
            added += 1
    return current


def calculate_followup_due(first_sent_at: datetime, holidays: frozenset[str] | None = None) -> datetime:
    """Calculate follow-up due date: 4 working days after first_sent_at.

    Uses Europe/Prague timezone. Excludes weekends and Czech public holidays.
    The due moment is 09:00 Prague on the 4th business day after the send
    date (central calendar), or the legacy override computation when an
    explicit holiday set is supplied.
    """
    if first_sent_at.tzinfo is None:
        first_sent_at = first_sent_at.replace(tzinfo=timezone.utc)
    if holidays is not None:
        prague_dt = first_sent_at.astimezone(PRAGUE_TZ)
        due = add_working_days(prague_dt, 4, holidays)
        due = due.replace(hour=9, minute=0, second=0, microsecond=0)
        return due.astimezone(timezone.utc)
    eligibility = calculate_eligibility(first_sent_at, business_days_required=4)
    return eligibility.eligible_at_utc


def _window_from_config(config=None) -> tuple[str, str]:
    window = getattr(getattr(getattr(config, "channels", None), "email", None),
                     "send_window", None)
    start = getattr(window, "start", None) or "09:00"
    end = getattr(window, "end", None) or "20:00"
    return str(start), str(end)


# v62 followup_schedules DDL (kept in sync with state.py migration v62 and
# rflow/outbound_ledger.py). Created defensively so ledger-only databases
# (no StateManager init) can still persist scheduling decisions.
_FOLLOWUP_SCHEDULES_DDL = """CREATE TABLE IF NOT EXISTS followup_schedules (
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
)"""


def _persist_followup_schedule(conn, *, contact_id, normalized_email, campaign_id,
                                 first_message_id, provider_message_id, sent_at_dt,
                                 followup_id, window_start="09:00", window_end="20:00",
                                 environment="production") -> dict:
    """Insert the v62 schedule row in the caller's transaction.

    Returns {"due_at": iso, "eligibility": dict|None, "deferred": str}.
    On HolidayCalendarUnavailable the follow-up is deferred far in the
    future and the schedule row records why (fail-safe, never guessed).
    """
    import uuid as _uuid
    from rflow.czech_calendar import business_days_elapsed as _elapsed

    conn.execute(_FOLLOWUP_SCHEDULES_DDL)
    email = (normalized_email or "").strip().lower()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        eligibility = calculate_eligibility(
            sent_at_dt, business_days_required=4,
            window_start=window_start, window_end=window_end)
    except HolidayCalendarUnavailable as exc:
        deferred_due = (sent_at_dt + timedelta(days=366)).isoformat() \
            if isinstance(sent_at_dt, datetime) else ""
        schedule_id = str(_uuid.uuid4())
        conn.execute(
            """INSERT INTO followup_schedules
               (id, contact_id, normalized_email, campaign_id, first_message_id,
                provider_message_id, first_outreach_sent_at, business_days_required,
                next_followup_at, followup_status, followup_id, delay_reason,
                last_schedule_recalculated_at, environment, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 4, ?, 'deferred', ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (schedule_id, contact_id or "", email, campaign_id or "",
             first_message_id or "", provider_message_id or "",
             sent_at_dt.isoformat() if isinstance(sent_at_dt, datetime) else "",
             deferred_due, followup_id or "", str(exc)[:300], now_iso, environment),
        )
        return {"due_at": deferred_due, "eligibility": None, "deferred": str(exc)}
    expl = eligibility.as_dict()
    existing = None
    if provider_message_id:
        existing = conn.execute(
            "SELECT id FROM followup_schedules WHERE provider_message_id=? AND environment=? LIMIT 1",
            (provider_message_id, environment)).fetchone()
    if existing is None:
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
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 4, ?, ?, ?, ?, 'pending', 1, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (str(_uuid.uuid4()), contact_id or "", email, campaign_id or "",
             first_message_id or "", provider_message_id or "",
             expl["first_outreach_sent_at"], expl["first_outreach_sent_at_local"],
             expl["first_outreach_sending_date"],
             _elapsed(eligibility.first_sending_date,
                      datetime.now(PRAGUE_TZ).date()),
             expl["calculated_followup_eligible_at"],
             expl["calculated_followup_eligible_date"],
             expl["calculated_followup_eligible_at"], followup_id or "",
             json.dumps(expl["excluded_weekends"]),
             json.dumps(expl["excluded_holidays"]),
             now_iso, environment),
        )
    else:
        conn.execute(
            """UPDATE followup_schedules
               SET followup_id=CASE WHEN ? != '' THEN ? ELSE followup_id END,
                   last_schedule_recalculated_at=?, updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (followup_id or "", followup_id or "", now_iso, existing[0]),
        )
    return {"due_at": expl["calculated_followup_eligible_at"],
            "eligibility": expl, "deferred": ""}


# ── Supabase schema SQL ──────────────────────────────────────────────

OUTREACH_LEDGER_SCHEMA_SQL = """
-- outreach_contacts: one row per normalized email (global uniqueness)
CREATE TABLE IF NOT EXISTS outreach_contacts (
    id TEXT PRIMARY KEY,
    normalized_email TEXT NOT NULL UNIQUE,
    original_email TEXT NOT NULL,
    company_name TEXT DEFAULT '',
    contact_name TEXT DEFAULT '',
    first_discovered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    source TEXT DEFAULT '',
    current_status TEXT DEFAULT 'discovered',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_outreach_contacts_status ON outreach_contacts(current_status);
CREATE INDEX IF NOT EXISTS idx_outreach_contacts_company ON outreach_contacts(company_name);

-- outreach_messages: one row per email sent
CREATE TABLE IF NOT EXISTS outreach_messages (
    id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL REFERENCES outreach_contacts(id),
    campaign_id TEXT DEFAULT '',
    message_type TEXT NOT NULL CHECK (message_type IN ('first_email', 'followup')),
    subject TEXT DEFAULT '',
    body TEXT DEFAULT '',
    provider_message_id TEXT DEFAULT '',
    in_reply_to TEXT DEFAULT '',
    references_header TEXT DEFAULT '',
    status TEXT DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'sending', 'sent', 'failed', 'cancelled', 'reserved')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    approved_at TIMESTAMP,
    send_started_at TIMESTAMP,
    sent_at TIMESTAMP,
    delivered_at TIMESTAMP,
    failed_at TIMESTAMP,
    error_message TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_outreach_messages_contact ON outreach_messages(contact_id);
CREATE INDEX IF NOT EXISTS idx_outreach_messages_campaign ON outreach_messages(campaign_id);
CREATE INDEX IF NOT EXISTS idx_outreach_messages_status ON outreach_messages(status);

-- outreach_events: append-only event history
CREATE TABLE IF NOT EXISTS outreach_events (
    id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL REFERENCES outreach_contacts(id),
    message_id TEXT,
    event_type TEXT NOT NULL,
    event_data JSONB DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_outreach_events_contact ON outreach_events(contact_id);
CREATE INDEX IF NOT EXISTS idx_outreach_events_type ON outreach_events(event_type);

-- outreach_suppressions: global suppression list
CREATE TABLE IF NOT EXISTS outreach_suppressions (
    id TEXT PRIMARY KEY,
    normalized_email TEXT NOT NULL UNIQUE,
    reason TEXT DEFAULT 'manual',
    source TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    active INTEGER DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_outreach_suppressions_email ON outreach_suppressions(normalized_email);

-- outreach_followups: scheduled follow-ups
CREATE TABLE IF NOT EXISTS outreach_followups (
    id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL REFERENCES outreach_contacts(id),
    message_id TEXT REFERENCES outreach_messages(id),
    due_at TIMESTAMP NOT NULL,
    status TEXT DEFAULT 'scheduled' CHECK (status IN ('scheduled', 'claimed', 'processed', 'rejected', 'generated', 'sent', 'cancelled', 'failed')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    cancelled_at TIMESTAMP,
    cancelled_reason TEXT DEFAULT '',
    draft_id TEXT DEFAULT '',
    rejection_reason TEXT DEFAULT '',
    claimed_at TIMESTAMP,
    claimed_by TEXT DEFAULT '',
    claim_expires_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_outreach_followups_due ON outreach_followups(due_at);
CREATE INDEX IF NOT EXISTS idx_outreach_followups_status ON outreach_followups(status);

-- anti_template_fingerprints: tracks unique fingerprints of all sent emails
CREATE TABLE IF NOT EXISTS anti_template_fingerprints (
    id TEXT PRIMARY KEY,
    fingerprint_type TEXT NOT NULL CHECK (fingerprint_type IN ('subject', 'body', 'structure')),
    fingerprint_hash TEXT NOT NULL,
    original_text TEXT NOT NULL,
    normalized_text TEXT NOT NULL,
    message_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_anti_template_subject_hash 
    ON anti_template_fingerprints(fingerprint_hash) 
    WHERE fingerprint_type = 'subject';
CREATE UNIQUE INDEX IF NOT EXISTS idx_anti_template_body_hash 
    ON anti_template_fingerprints(fingerprint_hash) 
    WHERE fingerprint_type = 'body';
CREATE INDEX IF NOT EXISTS idx_anti_template_message ON anti_template_fingerprints(message_id);
CREATE INDEX IF NOT EXISTS idx_anti_template_contact ON anti_template_fingerprints(contact_id);
CREATE INDEX IF NOT EXISTS idx_anti_template_type ON anti_template_fingerprints(fingerprint_type);
"""


# ── SQLite outreach ledger ────────────────────────────────────────────

@dataclass
class ContactRecord:
    id: str
    normalized_email: str
    original_email: str
    company_name: str = ""
    contact_name: str = ""
    first_discovered_at: str = ""
    source: str = ""
    current_status: str = "discovered"


@dataclass
class MessageRecord:
    id: str
    contact_id: str
    campaign_id: str = ""
    message_type: str = "first_email"
    subject: str = ""
    body: str = ""
    provider_message_id: str = ""
    in_reply_to: str = ""
    references_header: str = ""
    status: str = "draft"
    created_at: str = ""
    approved_at: str = ""
    send_started_at: str = ""
    sent_at: str = ""
    delivered_at: str = ""
    failed_at: str = ""
    error_message: str = ""


@dataclass
class ReservationResult:
    success: bool
    contact_id: str = ""
    message_id: str = ""
    reason: str = ""
    existing_message_id: str = ""


_GET_DUE_FOLLOWUPS_SQL = """SELECT f.id, f.contact_id, f.message_id, f.due_at, f.status,
                                  c.normalized_email, c.company_name, c.current_status,
                                  m.subject, m.body
                           FROM outreach_followups f
                           JOIN outreach_contacts c ON f.contact_id = c.id
                           LEFT JOIN outreach_messages m ON f.message_id = m.id
                           WHERE f.due_at <= ? AND (
                               f.status = 'scheduled'
                               OR (f.status = 'claimed' AND
                                   julianday(f.claim_expires_at) <= julianday(?))
                           )
                           AND NOT EXISTS (
                               SELECT 1 FROM contact_suppressions cs
                               WHERE cs.normalized_email = c.normalized_email
                                 AND cs.state <> 'ACTIVE'
                           )
                           ORDER BY f.due_at"""
_CLAIM_FOLLOWUP_SQL = """UPDATE outreach_followups
                         SET status='claimed', claimed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                             claimed_by=?, claim_expires_at=strftime('%Y-%m-%dT%H:%M:%fZ','now',?)
                         WHERE id=? AND status='scheduled'"""
_RECLAIM_EXPIRED_CLAIM_SQL = """UPDATE outreach_followups
                                SET claimed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                                    claimed_by=?,
                                    claim_expires_at=strftime('%Y-%m-%dT%H:%M:%fZ','now',?)
                                WHERE id=? AND status='claimed'
                                  AND julianday(claim_expires_at) <= julianday('now')"""
_RENEW_FOLLOWUP_CLAIM_SQL = """UPDATE outreach_followups SET claim_expires_at=strftime(
                                   '%Y-%m-%dT%H:%M:%fZ',
                                   min(julianday('now', ?), julianday(claimed_at, ?)))
                               WHERE id=? AND status='claimed' AND claimed_by=?
                                 AND julianday(claim_expires_at) > julianday('now')
                                 AND julianday(claimed_at, ?) > julianday('now')"""
_FINALIZE_FOLLOWUP_SQL = """UPDATE outreach_followups SET status='processed', draft_id=?,
                                   claimed_at=NULL, claimed_by='', claim_expires_at=NULL
                            WHERE id=? AND status='claimed' AND claimed_by=?
                              AND julianday(claim_expires_at) > julianday('now')"""
_REJECT_FOLLOWUP_SQL = """UPDATE outreach_followups SET status='rejected', rejection_reason=?,
                                 claimed_at=NULL, claimed_by='', claim_expires_at=NULL
                          WHERE id=? AND status='claimed' AND claimed_by=?
                            AND julianday(claim_expires_at) > julianday('now')"""


def schedule_followups(state, config) -> int:
    """Schedule follow-ups for all sent first-emails that don't have one yet.

    The countdown starts ONLY from the actual persisted first-email
    ``sent_at``. A missing/unparseable send timestamp degrades to a
    recorded deferral (never to "now"), and unverifiable holiday years
    defer as well. Decisions are persisted in ``followup_schedules``
    (v62) with the full exclusion explanation.

    Also backstops first sends that exist only as outbound ledger events
    / sent outbox rows (their Sender-side ledger reservation failed):
    a minimal sent outreach message is synthesized so the normal
    follow-up draft pipeline can pick the follow-up up.

    Returns the number of follow-ups scheduled.
    """
    import uuid
    from rflow.database_config import validate_sqlite_path

    db_path = state.db_path if hasattr(state, "db_path") else "/opt/rflow/data/rflow.db"
    if isinstance(db_path, str) and db_path.startswith("pg:"):
        logger.warning("schedule_followups: PostgreSQL ledger path is handled by OutreachLedger")
        return 0
    db_path = validate_sqlite_path(db_path)
    window_start, window_end = _window_from_config(config)
    environment = getattr(state, "environment", "production") or "production"

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_FOLLOWUP_SCHEDULES_DDL)
        for _name, _definition in (
            ("first_outreach_sent_at", "TIMESTAMP DEFAULT ''"),
            ("eligible_date", "TEXT DEFAULT ''"),
            ("excluded_weekends_json", "TEXT DEFAULT '[]'"),
            ("excluded_holidays_json", "TEXT DEFAULT '[]'"),
            ("delay_reason", "TEXT DEFAULT ''"),
            ("business_days_required", "INTEGER DEFAULT 4"),
        ):
            _cols = {r[1] for r in conn.execute("PRAGMA table_info(outreach_followups)")}
            if _name not in _cols:
                conn.execute(f'ALTER TABLE outreach_followups ADD COLUMN "{_name}" {_definition}')

        def _parse_sent(raw):
            if not raw:
                return None
            text = str(raw).strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed

        def _suppressed(email, contact_id):
            row = conn.execute(
                """SELECT 1 FROM contact_suppressions
                   WHERE normalized_email=? AND state<>'ACTIVE' LIMIT 1""",
                (email,)).fetchone()
            if row:
                return True
            row = conn.execute(
                "SELECT 1 FROM outreach_contacts WHERE id=? AND current_status='replied' LIMIT 1",
                (contact_id,)).fetchone()
            return row is not None

        scheduled = 0

        def _schedule_one(message_id, contact_id, contact_email, campaign_id,
                          provider_message_id, sent_at_dt, defer_reason=""):
            nonlocal scheduled
            followup_id = str(uuid.uuid4())
            if sent_at_dt is None:
                # Fail safe: record a deferral, schedule nothing.
                conn.execute(
                    """INSERT INTO followup_schedules
                       (id, contact_id, normalized_email, campaign_id, first_message_id,
                        provider_message_id, followup_status, delay_reason,
                        last_schedule_recalculated_at, environment, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'deferred', ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                    (str(uuid.uuid4()), contact_id or "", contact_email or "",
                     campaign_id or "", message_id or "", provider_message_id or "",
                     (defer_reason or "first_outreach_sent_at missing; cannot calculate four business days")[:300],
                     datetime.now(timezone.utc).isoformat(), environment),
                )
                return 0
            persisted = _persist_followup_schedule(
                conn, contact_id=contact_id, normalized_email=contact_email,
                campaign_id=campaign_id, first_message_id=message_id,
                provider_message_id=provider_message_id, sent_at_dt=sent_at_dt,
                followup_id=followup_id, window_start=window_start,
                window_end=window_end, environment=environment)
            expl = persisted["eligibility"] or {}
            conn.execute(
                """INSERT INTO outreach_followups
                   (id, contact_id, message_id, due_at, status,
                    first_outreach_sent_at, eligible_date,
                    excluded_weekends_json, excluded_holidays_json,
                    delay_reason, business_days_required)
                   VALUES (?, ?, ?, ?, 'scheduled', ?, ?, ?, ?, ?, 4)""",
                (followup_id, contact_id, message_id, persisted["due_at"],
                 sent_at_dt.isoformat(),
                 expl.get("calculated_followup_eligible_date", ""),
                 json.dumps(expl.get("excluded_weekends", [])),
                 json.dumps(expl.get("excluded_holidays", [])),
                 persisted["deferred"]),
            )
            conn.execute(
                """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                   VALUES (?, ?, ?, 'followup_scheduled', ?)""",
                (str(uuid.uuid4()), contact_id, message_id, json.dumps({
                    "due_at": persisted["due_at"],
                    "provider_message_id": provider_message_id, **expl,
                })),
            )
            scheduled += 1
            return 1

        # ── Main path: sent ledger first-emails without a follow-up ──
        rows = conn.execute(
            """SELECT m.id AS message_id, m.contact_id, m.sent_at,
                      m.provider_message_id, m.campaign_id,
                      c.normalized_email AS contact_email
               FROM outreach_messages m
               JOIN outreach_contacts c ON c.id = m.contact_id
               WHERE m.message_type = 'first_email'
                 AND m.status = 'sent'
                 AND NOT EXISTS (
                     SELECT 1 FROM outreach_followups f
                     WHERE f.message_id = m.id
                 )""",
        ).fetchall()
        for row in rows:
            email = (row["contact_email"] or "").strip().lower()
            if _suppressed(email, row["contact_id"]):
                continue
            _schedule_one(
                row["message_id"], row["contact_id"], email, row["campaign_id"] or "",
                row["provider_message_id"] or "", _parse_sent(row["sent_at"]))

        # ── Backstop: first sends recorded only in the outbound ledger ──
        try:
            events = conn.execute(
                """SELECT * FROM outbound_email_events
                   WHERE delivery_status='sent' AND sequence_number=1
                     AND email_type IN ('sequence','first_email')
                     AND NOT EXISTS (
                         SELECT 1 FROM followup_schedules s
                         WHERE s.environment = outbound_email_events.environment
                           AND ((outbound_email_events.provider_message_id != ''
                                 AND s.provider_message_id = outbound_email_events.provider_message_id)
                                OR (s.normalized_email = outbound_email_events.normalized_email
                                    AND s.first_outreach_sending_date = outbound_email_events.sending_date_local))
                     )""",
            ).fetchall()
        except Exception:
            events = []
        for row in events:
            email = (row["normalized_email"] or "").strip().lower()
            if not email:
                continue
            contact_row = conn.execute(
                "SELECT id FROM outreach_contacts WHERE normalized_email=? LIMIT 1",
                (email,)).fetchone()
            if contact_row:
                contact_id = contact_row[0]
            else:
                contact_id = str(uuid.uuid4())
                conn.execute(
                    """INSERT INTO outreach_contacts
                       (id, normalized_email, original_email, company_name,
                        current_status, created_at, updated_at)
                       VALUES (?, ?, ?, '', 'first_email_sent', ?, ?)""",
                    (contact_id, email, email,
                     datetime.now(timezone.utc).isoformat(),
                     datetime.now(timezone.utc).isoformat()),
                )
            if _suppressed(email, contact_id):
                continue
            message_id = str(uuid.uuid4())
            sent_at_dt = _parse_sent(row["sent_at"])
            conn.execute(
                """INSERT INTO outreach_messages
                   (id, contact_id, campaign_id, message_type, subject,
                    provider_message_id, status, sent_at, created_at)
                   VALUES (?, ?, ?, 'first_email', ?, ?, 'sent', ?, ?)""",
                (message_id, contact_id, row["campaign_id"] or "",
                 row["subject"] or "", row["provider_message_id"] or "",
                 row["sent_at"], row["created_at"] or row["sent_at"]),
            )
            _schedule_one(
                message_id, contact_id, email, row["campaign_id"] or "",
                row["provider_message_id"] or "", sent_at_dt)

        conn.commit()
        return scheduled
    except Exception as e:
        conn.rollback()
        logger.error(f"schedule_followups failed: {e}")
        return 0
    finally:
        conn.close()

class OutreachLedger:
    """Outreach ledger with atomic reservation on SQLite or PostgreSQL.

    SQLite creates its local schema on initialization. PostgreSQL schema is
    migration-managed and is never created by the runtime role.
    """

    def __init__(self, db_path: str):
        locator = str(db_path)
        if locator.startswith("pg:"):
            self.db_path = locator
        else:
            self.db_path = validate_sqlite_path(db_path)
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self):
        if str(self.db_path).startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            return backend.connect_sync(str(self.db_path)[3:], timeout=30.0)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self):
        if str(self.db_path).startswith("pg:"):
            return
        conn = self._connect()
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.executescript("BEGIN IMMEDIATE;\n" + OUTREACH_LEDGER_SCHEMA_SQL.replace("JSONB", "TEXT"))
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(outreach_followups)")}
            for name, definition in (
                ("draft_id", "TEXT DEFAULT ''"),
                ("rejection_reason", "TEXT DEFAULT ''"),
                ("claimed_at", "TIMESTAMP"),
                ("claimed_by", "TEXT DEFAULT ''"),
                ("claim_expires_at", "TIMESTAMP"),
                ("first_outreach_sent_at", "TIMESTAMP DEFAULT ''"),
                ("eligible_date", "TEXT DEFAULT ''"),
                ("excluded_weekends_json", "TEXT DEFAULT '[]'"),
                ("excluded_holidays_json", "TEXT DEFAULT '[]'"),
                ("delay_reason", "TEXT DEFAULT ''"),
                ("business_days_required", "INTEGER DEFAULT 4"),
            ):
                if name not in columns:
                    conn.execute(f'ALTER TABLE outreach_followups ADD COLUMN "{name}" {definition}')
            self._upgrade_followup_status_check(conn)
            conn.execute(
                """CREATE TABLE IF NOT EXISTS outreach_followup_draft_queue (
                    followup_id TEXT PRIMARY KEY REFERENCES outreach_followups(id),
                    draft_id TEXT NOT NULL UNIQUE,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL
                )"""
            )
            # Validate this ledger's relationships, not unrelated legacy tables.
            if any(
                conn.execute(f'PRAGMA foreign_key_check("{table}")').fetchone()
                for table in _LEDGER_FOREIGN_KEY_TABLES
            ):
                raise sqlite3.IntegrityError("Outreach ledger contains invalid foreign keys")
            # Central ContactSuppression table (shared with state.py v56 migration).
            # Created here too so OutreachLedger can query it standalone.
            conn.execute(
                """CREATE TABLE IF NOT EXISTS contact_suppressions (
                    id TEXT PRIMARY KEY,
                    normalized_email TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL CHECK (state IN ('ACTIVE','REPLIED','UNSUBSCRIBED','BOUNCED','MANUALLY_SUPPRESSED','COMPLETED','UNCERTAIN')),
                    reason TEXT DEFAULT '',
                    source TEXT DEFAULT '',
                    message_id TEXT DEFAULT '',
                    thread_ref TEXT DEFAULT '',
                    conversation_id TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    environment TEXT NOT NULL DEFAULT 'production'
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_contact_suppressions_email "
                "ON contact_suppressions(normalized_email)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_contact_suppressions_state "
                "ON contact_suppressions(state)"
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _upgrade_followup_status_check(conn: sqlite3.Connection) -> None:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='outreach_followups'"
        ).fetchone()[0]
        pattern = re.compile(r"CHECK\s*\(\s*[\"`\[]?status[\"`\]]?\s+IN\s*\(([^()]*)\)\s*\)", re.I)
        matches = list(pattern.finditer(sql))
        if not matches:
            if re.search(r"CHECK\s*\([^)]*\bstatus\b", sql, re.I):
                raise RuntimeError("Unsupported outreach follow-up status constraint")
            return
        if len(matches) != 1:
            raise RuntimeError("Unsupported outreach follow-up status constraints")
        match = matches[0]
        values = [value.strip() for value in match.group(1).split(",")]
        if any(not re.fullmatch(r"'[^']*'", value) for value in values):
            raise RuntimeError("Unsupported outreach follow-up status constraint")
        missing = [f"'{status}'" for status in ("claimed", "processed", "rejected")
                   if f"'{status}'" not in values]
        if not missing:
            return
        rewritten = sql[:match.start(1)] + ", ".join(values + missing) + sql[match.end(1):]
        rewritten, count = re.subn(
            r'^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?'
            r'(?:"outreach_followups"|`outreach_followups`|\[outreach_followups\]|outreach_followups)',
            'CREATE TABLE "outreach_followups_v831"', rewritten, count=1, flags=re.I,
        )
        if count != 1:
            raise RuntimeError("Unsupported outreach follow-up table definition")
        objects = [row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='outreach_followups' "
            "AND type IN ('index','trigger') AND sql IS NOT NULL"
        )]
        columns = [row["name"] for row in conn.execute("PRAGMA table_xinfo(outreach_followups)")
                   if row["hidden"] == 0]
        quoted = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
        conn.execute(rewritten)
        conn.execute(f"INSERT INTO outreach_followups_v831 ({quoted}) SELECT {quoted} FROM outreach_followups")
        conn.execute("DROP TABLE outreach_followups")
        conn.execute("ALTER TABLE outreach_followups_v831 RENAME TO outreach_followups")
        for statement in objects:
            conn.execute(statement)

    def normalize_email(self, email: str) -> str:
        return normalize_email(email)

    def _enqueue_sync_event(self, conn, event_type: str, entity_type: str, entity_id: str, payload: dict) -> None:
        if str(self.db_path).startswith("pg:"):
            from rflow.outreach_sync import OutreachSyncQueue
            OutreachSyncQueue.enqueue_in_transaction(
                conn, event_type, entity_type, entity_id, payload, postgres=True,
            )

    def reserve_first_email(
        self,
        email: str,
        company_name: str = "",
        contact_name: str = "",
        campaign_id: str = "",
        source: str = "",
        message_type: str = "first_email",
    ) -> ReservationResult:
        """Atomically reserve the right to send a first email to this address.

        Returns ReservationResult with success=True only if this caller won
        the reservation. If the address was already reserved/sent, returns
        success=False with the existing message_id.

        This uses BEGIN IMMEDIATE to acquire a write lock before checking.
        """
        norm = normalize_email(email)
        if not norm:
            return ReservationResult(success=False, reason="empty_email")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._lock_email(conn, norm)
            suppressed = conn.execute(
                "SELECT active FROM outreach_suppressions WHERE normalized_email = ?",
                (norm,),
            ).fetchone()
            if suppressed and suppressed["active"]:
                conn.commit()
                return ReservationResult(success=False, reason="suppressed")
            # Check if contact already exists
            contact_query = (
                "SELECT id, current_status FROM outreach_contacts WHERE normalized_email = ?"
            )
            if str(self.db_path).startswith("pg:"):
                contact_query += " FOR UPDATE"
            row = conn.execute(
                contact_query,
                (norm,),
            ).fetchone()

            if row:
                contact_id = row["id"]
                # Check if a first_email message already exists
                msg_row = conn.execute(
                    "SELECT id, status FROM outreach_messages WHERE contact_id = ? AND message_type = 'first_email'",
                    (contact_id,),
                ).fetchone()
                if msg_row:
                    # Already reserved or sent — block
                    conn.commit()
                    return ReservationResult(
                        success=False,
                        contact_id=contact_id,
                        existing_message_id=msg_row["id"],
                        reason=f"first_email_already_{msg_row['status']}",
                    )
                # Contact exists but no first_email message yet — create one
                import uuid
                msg_id = str(uuid.uuid4())
                conn.execute(
                    """INSERT INTO outreach_messages (id, contact_id, campaign_id, message_type, status)
                       VALUES (?, ?, ?, 'first_email', 'reserved')""",
                    (msg_id, contact_id, campaign_id),
                )
                conn.execute(
                    """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                       VALUES (?, ?, ?, 'first_email_reserved', ?)""",
                    (str(uuid.uuid4()), contact_id, msg_id, json.dumps({"campaign_id": campaign_id, "source": source})),
                )
                self._enqueue_sync_event(conn, "first_email_reserved", "message", msg_id, {
                    "contact_id": contact_id, "campaign_id": campaign_id, "source": source,
                })
                conn.commit()
                return ReservationResult(success=True, contact_id=contact_id, message_id=msg_id)
            else:
                # New contact — create contact + message atomically
                import uuid
                contact_id = str(uuid.uuid4())
                msg_id = str(uuid.uuid4())
                conn.execute(
                    """INSERT INTO outreach_contacts (id, normalized_email, original_email, company_name, contact_name, source, current_status)
                       VALUES (?, ?, ?, ?, ?, ?, 'reserved')""",
                    (contact_id, norm, email, company_name, contact_name, source),
                )
                conn.execute(
                    """INSERT INTO outreach_messages (id, contact_id, campaign_id, message_type, status)
                       VALUES (?, ?, ?, 'first_email', 'reserved')""",
                    (msg_id, contact_id, campaign_id),
                )
                conn.execute(
                    """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                       VALUES (?, ?, ?, 'contact_discovered', ?)""",
                    (str(uuid.uuid4()), contact_id, msg_id, json.dumps({"source": source, "campaign_id": campaign_id})),
                )
                conn.execute(
                    """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                       VALUES (?, ?, ?, 'first_email_reserved', ?)""",
                    (str(uuid.uuid4()), contact_id, msg_id, json.dumps({"campaign_id": campaign_id})),
                )
                self._enqueue_sync_event(conn, "contact_discovered", "contact", contact_id, {
                    "normalized_email": norm, "company_name": company_name,
                    "contact_name": contact_name, "source": source,
                })
                self._enqueue_sync_event(conn, "first_email_reserved", "message", msg_id, {
                    "contact_id": contact_id, "campaign_id": campaign_id, "source": source,
                })
                conn.commit()
                return ReservationResult(success=True, contact_id=contact_id, message_id=msg_id)
        except sqlite3.IntegrityError as e:
            conn.rollback()
            # Unique constraint violation — someone else got there first
            return ReservationResult(success=False, reason=f"integrity_error: {e}")
        except Exception as e:
            conn.rollback()
            logger.error(f"Reservation failed: {e}")
            return ReservationResult(success=False, reason=f"error: {e}")
        finally:
            conn.close()

    def mark_sent(
        self,
        message_id: str,
        provider_message_id: str = "",
        sent_at: datetime | None = None,
    ) -> bool:
        """Mark a reserved first email as sent (after SMTP confirms acceptance).

        Also schedules a follow-up 4 working days later.
        Returns True if successful.
        """
        if sent_at is None:
            sent_at = datetime.now(timezone.utc)
        if str(self.db_path).startswith("pg:"):
            sent_at = (
                sent_at.replace(tzinfo=timezone.utc) if sent_at.tzinfo is None
                else sent_at.astimezone(timezone.utc)
            )
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Update message status
            updated = conn.execute(
                """UPDATE outreach_messages
                   SET status = 'sent', sent_at = ?, provider_message_id = ?
                   WHERE id = ? AND status = 'reserved'""",
                (sent_at.isoformat(), provider_message_id, message_id),
            )
            if updated.rowcount != 1:
                conn.rollback()
                return False
            # Keep a reply that arrived while the provider result was in flight.
            row = conn.execute(
                """UPDATE outreach_contacts
                   SET current_status = CASE WHEN current_status = 'replied'
                                             THEN current_status ELSE 'first_email_sent' END,
                       updated_at = CURRENT_TIMESTAMP
                   WHERE id = (SELECT contact_id FROM outreach_messages WHERE id = ?)
                   RETURNING id, current_status""",
                (message_id,),
            ).fetchone()
            if row:
                contact_id = row["id"]
                import uuid
                conn.execute(
                    """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                       VALUES (?, ?, ?, 'first_email_sent', ?)""",
                    (str(uuid.uuid4()), contact_id, message_id, json.dumps({"provider_message_id": provider_message_id})),
                )
                self._enqueue_sync_event(conn, "first_email_sent", "message", message_id, {
                    "contact_id": contact_id, "sent_at": sent_at.isoformat(),
                    "provider_message_id": provider_message_id,
                })
                if row["current_status"] != "replied":
                    # Four-business-day scheduling from the ACTUAL send time.
                    contact_email = ""
                    campaign_id = ""
                    crow = conn.execute(
                        "SELECT normalized_email FROM outreach_contacts WHERE id=?",
                        (contact_id,)).fetchone()
                    if crow:
                        contact_email = crow[0] or ""
                    mrow = conn.execute(
                        "SELECT campaign_id FROM outreach_messages WHERE id=?",
                        (message_id,)).fetchone()
                    if mrow:
                        campaign_id = mrow[0] or ""
                    followup_id = str(uuid.uuid4())
                    persisted = _persist_followup_schedule(
                        conn, contact_id=contact_id, normalized_email=contact_email,
                        campaign_id=campaign_id, first_message_id=message_id,
                        provider_message_id=provider_message_id, sent_at_dt=sent_at,
                        followup_id=followup_id)
                    followup_due_str = persisted["due_at"]
                    expl = persisted["eligibility"] or {}
                    conn.execute(
                        """INSERT INTO outreach_followups
                           (id, contact_id, message_id, due_at, status,
                            first_outreach_sent_at, eligible_date,
                            excluded_weekends_json, excluded_holidays_json,
                            delay_reason, business_days_required)
                           VALUES (?, ?, ?, ?, 'scheduled', ?, ?, ?, ?, ?, 4)""",
                        (followup_id, contact_id, message_id, followup_due_str,
                         sent_at.isoformat(),
                         expl.get("calculated_followup_eligible_date", ""),
                         json.dumps(expl.get("excluded_weekends", [])),
                         json.dumps(expl.get("excluded_holidays", [])),
                         persisted["deferred"]),
                    )
                    conn.execute(
                        """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                           VALUES (?, ?, ?, 'followup_scheduled', ?)""",
                        (str(uuid.uuid4()), contact_id, message_id, json.dumps({
                            "due_at": followup_due_str,
                            "provider_message_id": provider_message_id,
                            **expl,
                        })),
                    )
                    self._enqueue_sync_event(conn, "followup_scheduled", "followup", followup_id, {
                        "contact_id": contact_id, "message_id": message_id,
                        "due_at": followup_due_str,
                    })
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            logger.error(f"mark_sent failed: {e}")
            return False
        finally:
            conn.close()

    def mark_failed(self, message_id: str, error: str = "") -> bool:
        """Mark a reserved first email as failed (SMTP conclusively rejected).

        This allows a controlled retry later.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                """UPDATE outreach_messages
                   SET status = 'failed', failed_at = CURRENT_TIMESTAMP, error_message = ?
                   WHERE id = ? AND status = 'reserved'""",
                (error, message_id),
            )
            if updated.rowcount != 1:
                conn.rollback()
                return False
            conn.execute(
                """UPDATE outreach_contacts
                   SET current_status = CASE WHEN current_status = 'replied'
                                             THEN current_status ELSE 'first_email_failed' END,
                       updated_at = CURRENT_TIMESTAMP
                   WHERE id = (SELECT contact_id FROM outreach_messages WHERE id = ?)""",
                (message_id,),
            )
            row = conn.execute(
                "SELECT contact_id FROM outreach_messages WHERE id = ?", (message_id,)
            ).fetchone()
            if row:
                import uuid
                conn.execute(
                    """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                       VALUES (?, ?, ?, 'first_email_failed', ?)""",
                    (str(uuid.uuid4()), row["contact_id"], message_id, json.dumps({"error": error})),
                )
                self._enqueue_sync_event(conn, "first_email_failed", "message", message_id, {
                    "contact_id": row["contact_id"], "error": error,
                })
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            logger.error(f"mark_failed failed: {e}")
            return False
        finally:
            conn.close()

    def mark_ambiguous(self, message_id: str, error: str = "") -> bool:
        """Mark a first email as ambiguous (SMTP timeout after submission).

        Does NOT allow retry — treated as potentially sent.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                """UPDATE outreach_messages
                   SET status = 'sent', error_message = ?, sent_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND status = 'reserved'""",
                (f"AMBIGUOUS: {error}", message_id),
            )
            if updated.rowcount != 1:
                conn.rollback()
                return False
            conn.execute(
                """UPDATE outreach_contacts
                   SET current_status = CASE WHEN current_status = 'replied'
                                             THEN current_status ELSE 'first_email_sent' END,
                       updated_at = CURRENT_TIMESTAMP
                   WHERE id = (SELECT contact_id FROM outreach_messages WHERE id = ?)""",
                (message_id,),
            )
            row = conn.execute(
                "SELECT contact_id FROM outreach_messages WHERE id = ?", (message_id,)
            ).fetchone()
            if row:
                import uuid
                conn.execute(
                    """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                       VALUES (?, ?, ?, 'first_email_sent', ?)""",
                    (str(uuid.uuid4()), row["contact_id"], message_id, json.dumps({"ambiguous": True, "error": error})),
                )
                self._enqueue_sync_event(conn, "first_email_sent", "message", message_id, {
                    "contact_id": row["contact_id"], "ambiguous": True, "error": error,
                })
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            logger.error(f"mark_ambiguous failed: {e}")
            return False
        finally:
            conn.close()

    def is_suppressed(self, email: str) -> bool:
        """Check if an email is suppressed."""
        norm = normalize_email(email)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT active FROM outreach_suppressions WHERE normalized_email = ?",
                (norm,),
            ).fetchone()
            if row and row["active"]:
                return True
            return False
        finally:
            conn.close()

    def _lock_email(self, conn, normalized_email: str) -> None:
        if str(self.db_path).startswith("pg:"):
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(?, 7281))",
                (normalized_email,),
            )

    def suppress(self, email: str, reason: str = "manual", source: str = "") -> bool:
        """Add an email to the suppression list."""
        norm = normalize_email(email)
        import uuid
        suppression_id = str(uuid.uuid4())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._lock_email(conn, norm)
            inserted = conn.execute(
                """INSERT OR IGNORE INTO outreach_suppressions (id, normalized_email, reason, source, active)
                   VALUES (?, ?, ?, ?, 1)""",
                (suppression_id, norm, reason, source),
            )
            if inserted.rowcount == 1:
                self._enqueue_sync_event(conn, "suppressed", "suppression", suppression_id, {
                    "normalized_email": norm, "reason": reason, "source": source,
                })
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            logger.error(f"suppress failed: {e}")
            return False
        finally:
            conn.close()

    def record_reply(self, contact_id: str, message_id: str = "", in_reply_to: str = "") -> bool:
        """Record a reply from a contact. Cancels pending follow-ups."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                """UPDATE outreach_contacts SET current_status = 'replied', updated_at = CURRENT_TIMESTAMP
                   WHERE id = ?""",
                (contact_id,),
            )
            if updated.rowcount != 1:
                conn.rollback()
                logger.warning("Cannot record reply for an unknown outreach contact")
                return False
            conn.execute(
                """UPDATE outreach_followups SET status = 'cancelled', cancelled_at = CURRENT_TIMESTAMP,
                   cancelled_reason = 'reply_received', claimed_at=NULL, claimed_by='',
                   claim_expires_at=NULL
                   WHERE contact_id = ? AND status IN ('scheduled', 'claimed')""",
                (contact_id,),
            )
            if message_id and conn.execute(
                """SELECT 1 FROM outreach_events
                   WHERE contact_id=? AND message_id=? AND event_type='reply_received'
                   LIMIT 1""",
                (contact_id, message_id),
            ).fetchone():
                conn.commit()
                return True
            import uuid
            event_id = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
                   VALUES (?, ?, ?, 'reply_received', ?)""",
                (event_id, contact_id, message_id, json.dumps({"in_reply_to": in_reply_to})),
            )
            self._enqueue_sync_event(conn, "reply_received", "ledger_event", event_id, {
                "contact_id": contact_id, "message_id": message_id, "in_reply_to": in_reply_to,
            })
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            logger.error(f"record_reply failed: {e}")
            return False
        finally:
            conn.close()

    def find_contact_by_email(self, email: str) -> Optional[ContactRecord]:
        """Look up a contact by normalized email."""
        norm = normalize_email(email)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM outreach_contacts WHERE normalized_email = ?", (norm,)
            ).fetchone()
            if row:
                return ContactRecord(
                    id=row["id"],
                    normalized_email=row["normalized_email"],
                    original_email=row["original_email"],
                    company_name=row["company_name"],
                    contact_name=row["contact_name"],
                    first_discovered_at=row["first_discovered_at"],
                    source=row["source"],
                    current_status=row["current_status"],
                )
            return None
        finally:
            conn.close()

    def find_contacts_by_message_ids(self, message_ids: list[str]) -> dict[str, str]:
        """Resolve outgoing provider message IDs without assuming angle brackets."""
        normalized = list(dict.fromkeys(
            key for value in message_ids if (key := value.strip().strip("<>"))
        ))
        if len(normalized) > 100:
            raise ValueError("Too many message references to resolve safely")
        if not normalized:
            return {}
        variants = [variant for value in normalized for variant in (value, f"<{value}>")]
        placeholders = ", ".join("?" for _ in variants)
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""SELECT provider_message_id, contact_id FROM outreach_messages
                    WHERE provider_message_id IN ({placeholders})""",
                tuple(variants),
            ).fetchall()
            result = {}
            for row in rows:
                key = row["provider_message_id"].strip().strip("<>")
                if key in result and result[key] != row["contact_id"]:
                    raise ValueError("Message reference maps to multiple contacts")
                result[key] = row["contact_id"]
            return result
        finally:
            conn.close()

    def get_due_followups(self, now: datetime | None = None) -> list[dict]:
        """Get follow-ups that are due and not yet processed."""
        if now is None:
            now = datetime.now(timezone.utc)
        elif str(self.db_path).startswith("pg:") and now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        conn = self._connect()
        try:
            rows = conn.execute(
                _GET_DUE_FOLLOWUPS_SQL,
                (now.isoformat(), now.isoformat()),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def claim_followup(self, followup_id: str, worker_id: str, lease_seconds: int = 300) -> bool:
        """Atomically claim a due follow-up with a lease. Returns True if claimed."""
        self._validate_lease(worker_id, lease_seconds)
        conn = self._connect()
        try:
            cur = conn.execute(
                _CLAIM_FOLLOWUP_SQL,
                (worker_id, f"+{lease_seconds} seconds", followup_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def reclaim_expired_claim(self, followup_id: str, worker_id: str, lease_seconds: int = 300) -> bool:
        """Reclaim an expired claim. Returns True if reclaimed."""
        self._validate_lease(worker_id, lease_seconds)
        conn = self._connect()
        try:
            cur = conn.execute(
                _RECLAIM_EXPIRED_CLAIM_SQL,
                (worker_id, f"+{lease_seconds} seconds", followup_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    @staticmethod
    def _validate_lease(worker_id: str, lease_seconds: int) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("A unique worker identity is required")
        if not isinstance(lease_seconds, int) or not 0 < lease_seconds <= MAX_CLAIM_LIFETIME_SECONDS:
            raise ValueError("Invalid follow-up lease duration")

    def renew_followup_claim(self, followup_id: str, worker_id: str, lease_seconds: int = 300) -> bool:
        """Renew an unexpired claim, bounded by its original claim time."""
        self._validate_lease(worker_id, lease_seconds)
        conn = self._connect()
        try:
            cur = conn.execute(
                _RENEW_FOLLOWUP_CLAIM_SQL,
                (f"+{lease_seconds} seconds", f"+{MAX_CLAIM_LIFETIME_SECONDS} seconds",
                 followup_id, worker_id, f"+{MAX_CLAIM_LIFETIME_SECONDS} seconds"),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def mark_followup_processed(
        self, followup_id: str, draft_id: str, worker_id: str,
        pending_draft: tuple[str, str] | None = None,
    ) -> bool:
        """Finalize only the live owner; optionally queue the draft atomically."""
        self._validate_lease(worker_id, 1)
        if not draft_id:
            raise ValueError("A draft ID is required")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if str(self.db_path).startswith("pg:"):
                conn.execute("SELECT pg_advisory_xact_lock(7282, hashtext(?))", (draft_id,))
                if conn.execute(
                    "SELECT 1 FROM outreach_followups WHERE draft_id=? AND id<>?",
                    (draft_id, followup_id),
                ).fetchone():
                    raise ValueError("Follow-up draft ID already belongs to another follow-up")
            cur = conn.execute(
                _FINALIZE_FOLLOWUP_SQL,
                (draft_id, followup_id, worker_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False
            if pending_draft is not None:
                conn.execute(
                    "INSERT INTO outreach_followup_draft_queue (followup_id,draft_id,subject,body) "
                    "VALUES (?,?,?,?)", (followup_id, draft_id, *pending_draft),
                )
            self._enqueue_sync_event(conn, "followup_processed", "followup", followup_id, {
                "draft_id": draft_id,
            })
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def reconcile_postgres_followup_sends(
        self, main_locator: str, environment: str, *, limit: int = 100,
    ) -> int:
        """Record confirmed PostgreSQL outbox sends in the ledger, idempotently."""
        if not str(self.db_path).startswith("pg:") or self.db_path != main_locator:
            raise ValueError("Follow-up reconciliation requires the same PostgreSQL locator")
        if environment not in ("production", "demo", "test"):
            raise ValueError("Invalid follow-up reconciliation environment")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("Invalid follow-up reconciliation limit")
        conn = self._connect()
        try:
            candidates = conn.execute(
                """SELECT DISTINCT o.id FROM outbox o
                   JOIN outreach_followups f ON f.draft_id=o.id
                   WHERE o.environment=? AND o.kind='followup' AND o.status='sent'
                     AND f.status='processed'
                   ORDER BY o.id LIMIT ?""",
                (environment, limit),
            ).fetchall()
            conn.commit()
            reconciled = 0
            for candidate in candidates:
                draft_id = candidate["id"]
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("SELECT pg_advisory_xact_lock(7282, hashtext(?))", (draft_id,))
                outbox = conn.execute(
                    """SELECT prospect_id,to_email,subject,body,provider,mailbox_id,
                              message_id,in_reply_to,references_header,sent_at,status,kind,environment
                       FROM outbox WHERE id=? FOR UPDATE""",
                    (draft_id,),
                ).fetchone()
                followups = conn.execute(
                    """SELECT id,contact_id,message_id,status FROM outreach_followups
                       WHERE draft_id=? FOR UPDATE""",
                    (draft_id,),
                ).fetchall()
                if len(followups) != 1:
                    raise ValueError("Follow-up draft has ambiguous ledger identity")
                followup = followups[0]
                if followup["status"] == "sent":
                    conn.rollback()
                    continue
                attempt = conn.execute(
                    """SELECT status,idempotency_key,provider_message_id FROM outbox_attempts
                       WHERE outbox_id=? FOR UPDATE""",
                    (draft_id,),
                ).fetchone()
                if (not outbox or outbox["environment"] != environment
                        or outbox["kind"] != "followup" or outbox["status"] != "sent"
                        or followup["status"] != "processed" or not attempt
                        or attempt["status"] != "sent"
                        or attempt["idempotency_key"] != f"outbox:{draft_id}"
                        or (attempt["provider_message_id"] or "") != (outbox["message_id"] or "")):
                    raise ValueError("Follow-up delivery evidence changed or conflicts")
                contact = conn.execute(
                    "SELECT normalized_email FROM outreach_contacts WHERE id=? FOR SHARE",
                    (followup["contact_id"],),
                ).fetchone()
                prospect = conn.execute(
                    "SELECT email,environment FROM prospects WHERE id=? FOR SHARE",
                    (outbox["prospect_id"],),
                ).fetchone()
                origin = conn.execute(
                    """SELECT contact_id,status,provider_message_id FROM outreach_messages
                       WHERE id=? FOR SHARE""",
                    (followup["message_id"],),
                ).fetchone()
                email = normalize_email(outbox["to_email"])
                original_ref = str(origin["provider_message_id"] or "").strip().strip("<>") if origin else ""
                reply_ref = str(outbox["in_reply_to"] or "").strip().strip("<>")
                if (not contact or not prospect or not origin or not email
                        or contact["normalized_email"] != email
                        or normalize_email(prospect["email"]) != email
                        or prospect["environment"] != environment
                        or origin["contact_id"] != followup["contact_id"]
                        or origin["status"] != "sent" or not original_ref
                        or original_ref != reply_ref or not outbox["provider"]
                        or not outbox["sent_at"]):
                    raise ValueError("Follow-up delivery provenance is incomplete or inconsistent")
                origins = conn.execute(
                    """SELECT message_id,provider,mailbox_id FROM outbox
                       WHERE environment=? AND status='sent' AND prospect_id=? AND to_email=?
                         AND message_id IN (?,?) FOR SHARE""",
                    (environment, outbox["prospect_id"], email, original_ref, f"<{original_ref}>"),
                ).fetchall()
                if (len(origins) != 1
                        or origins[0]["message_id"] != outbox["in_reply_to"]
                        or origins[0]["provider"] != outbox["provider"]
                        or (origins[0]["mailbox_id"] or "") != (outbox["mailbox_id"] or "")):
                    raise ValueError("Follow-up originating mailbox or provider is ambiguous or changed")
                sent_at = outbox["sent_at"]
                if isinstance(sent_at, str):
                    sent_at = datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
                if not isinstance(sent_at, datetime):
                    raise ValueError("Follow-up send time is invalid")
                sent_at = (sent_at.replace(tzinfo=timezone.utc) if sent_at.tzinfo is None
                           else sent_at.astimezone(timezone.utc))
                message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rflow-followup-message:{draft_id}"))
                conn.execute(
                    """INSERT INTO outreach_messages
                       (id,contact_id,message_type,subject,body,provider_message_id,
                        in_reply_to,references_header,status,sent_at)
                       VALUES (?,?,'followup',?,?,?,?,?,'sent',?)""",
                    (message_id, followup["contact_id"], outbox["subject"], outbox["body"],
                     outbox["message_id"] or "", outbox["in_reply_to"] or "",
                     outbox["references_header"] or "", sent_at.isoformat()),
                )
                conn.execute(
                    """INSERT INTO outreach_events (id,contact_id,message_id,event_type,event_data)
                       VALUES (?,?,?,'followup_sent',?)""",
                    (str(uuid.uuid4()), followup["contact_id"], message_id,
                     json.dumps({"draft_id": draft_id, "provider_message_id": outbox["message_id"] or ""})),
                )
                updated = conn.execute(
                    "UPDATE outreach_followups SET status='sent' WHERE id=? AND status='processed'",
                    (followup["id"],),
                )
                if updated.rowcount != 1:
                    raise RuntimeError("Follow-up changed during delivery reconciliation")
                conn.execute(
                    "DELETE FROM outreach_followup_draft_queue WHERE followup_id=? AND draft_id=?",
                    (followup["id"], draft_id),
                )
                self._enqueue_sync_event(conn, "followup_sent", "followup", followup["id"], {
                    "contact_id": followup["contact_id"], "message_id": message_id,
                    "draft_id": draft_id, "sent_at": sent_at.isoformat(),
                    "provider_message_id": outbox["message_id"] or "",
                })
                conn.commit()
                reconciled += 1
            return reconciled
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def mark_followup_rejected(self, followup_id: str, reason: str, worker_id: str) -> bool:
        self._validate_lease(worker_id, 1)
        conn = self._connect()
        try:
            cur = conn.execute(
                _REJECT_FOLLOWUP_SQL,
                (reason, followup_id, worker_id),
            )
            if cur.rowcount == 1:
                self._enqueue_sync_event(conn, "followup_rejected", "followup", followup_id, {
                    "reason": reason,
                })
            conn.commit()
            return cur.rowcount == 1
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def pending_followup_drafts(self) -> list[dict]:
        conn = self._connect()
        try:
            return [dict(row) for row in conn.execute(
                """SELECT q.followup_id, q.draft_id, q.subject, q.body,
                          f.contact_id, c.normalized_email, m.provider_message_id
                   FROM outreach_followup_draft_queue q
                   JOIN outreach_followups f ON f.id=q.followup_id
                   JOIN outreach_contacts c ON c.id=f.contact_id
                   LEFT JOIN outreach_messages m ON m.id=f.message_id
                   WHERE f.status='processed' AND f.draft_id=q.draft_id
                         AND c.current_status != 'replied'
                   ORDER BY q.followup_id"""
            )]
        finally:
            conn.close()

    def replied_followup_draft_ids(self, contact_id: str | None = None) -> list[str]:
        conn = self._connect()
        try:
            sql = """SELECT f.draft_id FROM outreach_followups f
                     JOIN outreach_contacts c ON c.id=f.contact_id
                     WHERE f.status='processed' AND f.draft_id != ''
                           AND c.current_status='replied'"""
            params = ()
            if contact_id is not None:
                sql += " AND f.contact_id=?"
                params = (contact_id,)
            return [row["draft_id"] for row in conn.execute(sql, params)]
        finally:
            conn.close()

    def matches_active_followup_draft(self, draft_id: str, contact_id: str, email: str) -> bool:
        conn = self._connect()
        try:
            return bool(conn.execute(
                """SELECT 1 FROM outreach_followups f
                   JOIN outreach_contacts c ON c.id=f.contact_id
                   WHERE f.draft_id=? AND f.contact_id=? AND f.status='processed'
                     AND c.normalized_email=? AND c.current_status='first_email_sent'""",
                (draft_id, contact_id, normalize_email(email)),
            ).fetchone())
        finally:
            conn.close()

    def processed_followup_draft_ids(self) -> set[str]:
        conn = self._connect()
        try:
            return {
                row["draft_id"] for row in conn.execute(
                    "SELECT draft_id FROM outreach_followups "
                    "WHERE status='processed' AND draft_id != ''"
                )
            }
        finally:
            conn.close()

    def mark_followup_draft_published(self, followup_id: str, draft_id: str) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM outreach_followup_draft_queue WHERE followup_id=? AND draft_id=?",
                (followup_id, draft_id),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def get_stats(self) -> dict:
        """Get dashboard statistics."""
        conn = self._connect()
        try:
            stats = {}
            stats["total_contacts"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_contacts"
            ).fetchone()[0]
            stats["contacts_discovered"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_contacts WHERE current_status = 'discovered'"
            ).fetchone()[0]
            stats["initial_emails_sent"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_messages WHERE message_type = 'first_email' AND status = 'sent'"
            ).fetchone()[0]
            stats["initial_emails_pending"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_messages WHERE message_type = 'first_email' AND status IN ('reserved', 'draft', 'approved')"
            ).fetchone()[0]
            stats["initial_emails_failed"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_messages WHERE message_type = 'first_email' AND status = 'failed'"
            ).fetchone()[0]
            stats["duplicate_blocked"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_events WHERE event_type = 'duplicate_blocked'"
            ).fetchone()[0]
            stats["followups_due"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_followups WHERE status = 'scheduled' AND due_at <= datetime('now')"
            ).fetchone()[0]
            stats["followups_generated"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_followups WHERE status = 'generated'"
            ).fetchone()[0]
            stats["followups_sent"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_followups WHERE status = 'sent'"
            ).fetchone()[0]
            stats["replies_received"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_contacts WHERE current_status = 'replied'"
            ).fetchone()[0]
            stats["suppressed"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_suppressions WHERE active = 1"
            ).fetchone()[0]
            stats["bounced"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_contacts WHERE current_status = 'bounced'"
            ).fetchone()[0]
            stats["failed_deliveries"] = conn.execute(
                "SELECT COUNT(*) FROM outreach_messages WHERE status = 'failed'"
            ).fetchone()[0]
            return stats
        finally:
            conn.close()

    def get_contact_timeline(self, contact_id: str) -> list[dict]:
        """Get the complete event timeline for a contact."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """SELECT event_type, event_data, created_at
                   FROM outreach_events
                   WHERE contact_id = ?
                   ORDER BY created_at""",
                (contact_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
