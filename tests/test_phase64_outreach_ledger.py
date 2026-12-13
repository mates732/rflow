"""Tests for the outreach ledger anti-spam and lifecycle engine."""

import pytest
import tempfile
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from rflow.outreach_ledger import (
    OutreachLedger,
    normalize_email,
    is_working_day,
    add_working_days,
    calculate_followup_due,
    CZECH_HOLIDAYS_2026,
)


@pytest.fixture
def ledger(tmp_path):
    db_path = str(tmp_path / "ledger_test.db")
    return OutreachLedger(db_path)


# ── Email normalization tests ────────────────────────────────────────────────

def test_normalize_email():
    assert normalize_email("  Test@Example.COM  ") == "test@example.com"
    assert normalize_email("User+tag@Domain.com") == "user+tag@domain.com"
    assert normalize_email("") == ""
    assert normalize_email(None) == ""


# ── Working day tests ────────────────────────────────────────────────────────

def test_ledger_startup_ignores_unrelated_foreign_key_violations(tmp_path):
    db_path = str(tmp_path / "legacy_fk.db")
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("CREATE TABLE legacy_parent(id TEXT PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE legacy_child(parent_id TEXT REFERENCES legacy_parent(id))"
    )
    conn.execute("INSERT INTO legacy_child(parent_id) VALUES ('missing')")
    conn.commit()
    conn.close()

    ledger = OutreachLedger(db_path)

    assert isinstance(ledger.get_stats(), dict)


def test_ledger_startup_rejects_ledger_foreign_key_violations(tmp_path):
    db_path = str(tmp_path / "ledger_fk.db")
    OutreachLedger(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(
        """INSERT INTO outreach_messages
           (id, contact_id, message_type, status)
           VALUES ('orphan-message', 'missing-contact', 'first_email', 'reserved')"""
    )
    conn.commit()
    conn.close()

    with pytest.raises(
        sqlite3.IntegrityError,
        match="Outreach ledger contains invalid foreign keys",
    ):
        OutreachLedger(db_path)


def test_weekend_detection():
    # Saturday
    sat = datetime(2026, 1, 3, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
    assert not is_working_day(sat)
    # Monday
    mon = datetime(2026, 1, 5, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
    assert is_working_day(mon)


def test_holiday_detection():
    holiday = datetime(2026, 1, 1, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
    assert not is_working_day(holiday)


def test_add_working_days_skips_weekend():
    # Friday Jan 2 2026
    friday = datetime(2026, 1, 2, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
    # 1 working day later = Monday Jan 5
    result = add_working_days(friday, 1)
    assert result.weekday() == 0  # Monday
    assert result.day == 5


def test_add_working_days_skips_holiday():
    # Dec 23 2026 (Wed) + 1 working day = Dec 28 (Mon, since Dec 24-26 are holidays)
    wed = datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/Prague"))
    result = add_working_days(wed, 1)
    assert result.day == 28  # Monday Dec 28
    assert result.month == 12


def test_calculate_followup_due():
    # Monday Jan 5 2026 10:00 UTC
    sent = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    due = calculate_followup_due(sent)
    # 4 working days: Tue, Wed, Thu, Fri => Friday Jan 9
    prague = due.astimezone(ZoneInfo("Europe/Prague"))
    assert prague.day == 9  # Friday
    assert prague.hour == 9  # 9 AM


# ── Atomic reservation tests ─────────────────────────────────────────────────

def test_reserve_first_email_success(ledger):
    result = ledger.reserve_first_email("test@example.com", company_name="Test Co")
    assert result.success is True
    assert result.contact_id != ""
    assert result.message_id != ""


def test_reserve_duplicate_blocked(ledger):
    r1 = ledger.reserve_first_email("test@example.com", company_name="Test Co")
    assert r1.success is True
    r2 = ledger.reserve_first_email("test@example.com", company_name="Test Co 2")
    assert r2.success is False
    assert r2.existing_message_id == r1.message_id
    assert "already" in r2.reason


def test_reserve_case_insensitive(ledger):
    r1 = ledger.reserve_first_email("Test@Example.COM")
    assert r1.success is True
    r2 = ledger.reserve_first_email("test@example.com")
    assert r2.success is False


def test_reserve_whitespace_normalized(ledger):
    r1 = ledger.reserve_first_email("  test@example.com  ")
    assert r1.success is True
    r2 = ledger.reserve_first_email("test@example.com")
    assert r2.success is False


def test_reserve_plus_addressing_preserved(ledger):
    r1 = ledger.reserve_first_email("user+tag@example.com")
    assert r1.success is True
    r2 = ledger.reserve_first_email("user@example.com")
    assert r2.success is True  # different address


def test_reserve_empty_email(ledger):
    result = ledger.reserve_first_email("")
    assert result.success is False
    assert result.reason == "empty_email"


# ── Suppression tests ────────────────────────────────────────────────────────

def test_suppression_blocks(ledger):
    ledger.suppress("blocked@example.com", reason="unsubscribed")
    assert ledger.is_suppressed("blocked@example.com") is True
    assert ledger.is_suppressed("other@example.com") is False
    result = ledger.reserve_first_email("  BLOCKED@example.com ")
    assert not result.success and result.reason == "suppressed"
    assert ledger.find_contact_by_email("blocked@example.com") is None


def test_suppression_case_insensitive(ledger):
    ledger.suppress("Blocked@Example.COM")
    assert ledger.is_suppressed("blocked@example.com") is True


# ── mark_sent / mark_failed / mark_ambiguous tests ───────────────────────────

def test_mark_sent_schedules_followup(ledger):
    r = ledger.reserve_first_email("follow@example.com")
    assert r.success is True
    ok = ledger.mark_sent(r.message_id, provider_message_id="msg-123")
    assert ok is True

    # Check follow-up was scheduled
    due = ledger.get_due_followups()
    # Due date is 4 working days away, so not yet due
    # But the follow-up record exists
    conn = ledger._connect()
    rows = conn.execute("SELECT * FROM outreach_followups WHERE contact_id = ?", (r.contact_id,)).fetchall()
    assert len(rows) == 1
    conn.close()


def test_mark_failed_allows_retry_info(ledger):
    r = ledger.reserve_first_email("fail@example.com")
    assert r.success is True
    ok = ledger.mark_failed(r.message_id, error="SMTP rejected")
    assert ok is True

    # Check status
    conn = ledger._connect()
    row = conn.execute("SELECT status FROM outreach_messages WHERE id = ?", (r.message_id,)).fetchone()
    assert row["status"] == "failed"
    conn.close()


def test_mark_ambiguous_treated_as_sent(ledger):
    r = ledger.reserve_first_email("ambiguous@example.com")
    assert r.success is True
    ok = ledger.mark_ambiguous(r.message_id, error="SMTP timeout")
    assert ok is True

    conn = ledger._connect()
    row = conn.execute("SELECT status FROM outreach_messages WHERE id = ?", (r.message_id,)).fetchone()
    assert row["status"] == "sent"
    conn.close()


def test_finalized_message_cannot_be_finalized_again(ledger):
    reservation = ledger.reserve_first_email("finalized@example.test")
    assert ledger.mark_sent(reservation.message_id)
    assert not ledger.mark_sent(reservation.message_id)
    assert not ledger.mark_failed(reservation.message_id, "late failure")
    assert not ledger.mark_ambiguous(reservation.message_id, "late timeout")
    with ledger._connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM outreach_followups WHERE message_id=?",
            (reservation.message_id,),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT status FROM outreach_messages WHERE id=?",
            (reservation.message_id,),
        ).fetchone()["status"] == "sent"


# ── Reply detection tests ─────────────────────────────────────────────────────

def test_record_reply_cancels_followups(ledger):
    r = ledger.reserve_first_email("reply@example.com")
    assert r.success is True
    ledger.mark_sent(r.message_id, provider_message_id="msg-456")

    # Reply received
    ok = ledger.record_reply(r.contact_id, in_reply_to="msg-456")
    assert ok is True

    conn = ledger._connect()
    row = conn.execute("SELECT current_status FROM outreach_contacts WHERE id = ?", (r.contact_id,)).fetchone()
    assert row["current_status"] == "replied"

    # Follow-up should be cancelled
    fu = conn.execute("SELECT status FROM outreach_followups WHERE contact_id = ?", (r.contact_id,)).fetchone()
    assert fu["status"] == "cancelled"
    conn.close()


@pytest.mark.parametrize("outcome", ["sent", "failed", "ambiguous"])
def test_send_outcome_does_not_override_an_earlier_reply(ledger, outcome):
    reservation = ledger.reserve_first_email(f"{outcome}@example.test")
    assert ledger.record_reply(reservation.contact_id)
    if outcome == "sent":
        assert ledger.mark_sent(reservation.message_id)
    elif outcome == "failed":
        assert ledger.mark_failed(reservation.message_id, "fixture")
    else:
        assert ledger.mark_ambiguous(reservation.message_id, "fixture")
    with ledger._connect() as conn:
        assert conn.execute(
            "SELECT current_status FROM outreach_contacts WHERE id=?",
            (reservation.contact_id,),
        ).fetchone()["current_status"] == "replied"
        assert conn.execute(
            "SELECT count(*) FROM outreach_followups WHERE contact_id=?",
            (reservation.contact_id,),
        ).fetchone()[0] == 0


# ── Contact rediscovery tests ────────────────────────────────────────────────

def test_rediscovery_blocked(ledger):
    r1 = ledger.reserve_first_email("rediscover@example.com", source="campaign_1")
    assert r1.success is True
    ledger.mark_sent(r1.message_id, provider_message_id="msg-789")

    # Rediscover months later
    r2 = ledger.reserve_first_email("rediscover@example.com", source="campaign_2")
    assert r2.success is False
    assert r2.existing_message_id == r1.message_id


# ── Stats tests ───────────────────────────────────────────────────────────────

def test_stats(ledger):
    r1 = ledger.reserve_first_email("a@example.com")
    ledger.mark_sent(r1.message_id, provider_message_id="msg-a")
    r2 = ledger.reserve_first_email("b@example.com")
    ledger.mark_failed(r2.message_id, error="rejected")

    stats = ledger.get_stats()
    assert stats["total_contacts"] == 2
    assert stats["initial_emails_sent"] == 1
    assert stats["initial_emails_failed"] == 1


# ── Timeline tests ────────────────────────────────────────────────────────────

def test_contact_timeline(ledger):
    r = ledger.reserve_first_email("timeline@example.com")
    ledger.mark_sent(r.message_id, provider_message_id="msg-tl")

    timeline = ledger.get_contact_timeline(r.contact_id)
    event_types = [e["event_type"] for e in timeline]
    assert "contact_discovered" in event_types
    assert "first_email_reserved" in event_types
    assert "first_email_sent" in event_types
    assert "followup_scheduled" in event_types


# ── Concurrent access test ───────────────────────────────────────────────────

def test_concurrent_reservation(tmp_path):
    """Simulate concurrent workers using separate connections."""
    db_path = str(tmp_path / "concurrent.db")
    ledger1 = OutreachLedger(db_path)
    ledger2 = OutreachLedger(db_path)

    r1 = ledger1.reserve_first_email("concurrent@example.com")
    r2 = ledger2.reserve_first_email("concurrent@example.com")

    assert r1.success is True
    assert r2.success is False
    assert r2.existing_message_id == r1.message_id


# ── Campaign deleted after initial email ──────────────────────────────────────

def test_reservation_persists_after_campaign_deleted(ledger):
    r = ledger.reserve_first_email("persist@example.com", campaign_id="camp-1")
    assert r.success is True
    ledger.mark_sent(r.message_id, provider_message_id="msg-persist")

    # Simulate campaign deletion — reservation should still exist
    r2 = ledger.reserve_first_email("persist@example.com", campaign_id="camp-2")
    assert r2.success is False
    assert r2.existing_message_id == r.message_id


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
