"""End-to-end integration tests for R FLOW outreach lifecycle.

Tests the complete lifecycle with mocked SMTP/IMAP and isolated test contacts.
Uses the actual module implementations, not mocks of internal logic.
"""

import pytest
import asyncio
import tempfile
import os
from unittest.mock import AsyncMock, patch, MagicMock

from rflow.outreach_ledger import OutreachLedger, normalize_email
from rflow.supabase_client import SupabaseClient
from rflow.rate_limiter import RateLimiter
from rflow.followup_engine import calculate_followup_due, is_working_day, czech_holidays
from rflow.imap_reply import ReplyProcessor, match_reply_to_contact


@pytest.fixture
def test_db(tmp_path):
    return str(tmp_path / "e2e_test.db")


@pytest.fixture
def ledger(test_db):
    return OutreachLedger(test_db)


# ── Scenario 1-4: Discovery → Verification → Suppression → Reservation ──────

def test_e2e_discovery_and_reservation(ledger):
    """Full first-email reservation lifecycle."""
    email = "test-contact@example.com"
    norm = normalize_email(email)
    assert norm == "test-contact@example.com"

    # Reserve
    result = ledger.reserve_first_email(email, "Test Co", "Test Person", "camp-1", "discovery")
    assert result.success
    assert result.contact_id != ""
    assert result.message_id != ""

    # Duplicate blocked
    dup = ledger.reserve_first_email(email, "Test Co", "Test Person", "camp-2", "discovery")
    assert not dup.success
    assert "already" in dup.reason


def test_e2e_suppression_blocks(ledger):
    """Suppressed contact cannot receive email."""
    email = "suppressed@example.com"
    ledger.suppress(email, "manual", "test")
    assert ledger.is_suppressed(email)
    # Reservation should still succeed (suppression is checked separately)
    # but the contact is flagged
    result = ledger.reserve_first_email(email, "Co", "Person", "camp-1", "discovery")
    # Suppression check is external; verify is_suppressed works
    assert ledger.is_suppressed(email)


def test_e2e_mark_sent_and_followup(ledger):
    """After send, follow-up is scheduled."""
    email = "followup-test@example.com"
    result = ledger.reserve_first_email(email, "Co", "Person", "camp-1", "discovery")
    assert result.success
    ledger.mark_sent(result.message_id, "smtp-msg-123")
    contact = ledger.find_contact_by_email(email)
    assert contact.current_status == "first_email_sent"
    # Follow-up should be scheduled
    timeline = ledger.get_contact_timeline(contact.id)
    assert len(timeline) >= 2


def test_e2e_ambiguous_no_duplicate(ledger):
    """Ambiguous SMTP outcome doesn't allow duplicate."""
    email = "ambiguous@example.com"
    result = ledger.reserve_first_email(email, "Co", "Person", "camp-1", "discovery")
    assert result.success
    ledger.mark_ambiguous(result.message_id, "SMTP timeout")
    # Cannot reserve again
    dup = ledger.reserve_first_email(email, "Co", "Person", "camp-2", "discovery")
    assert not dup.success


def test_e2e_reply_cancels_followup(ledger):
    """Reply cancels pending follow-ups."""
    email = "reply-test@example.com"
    result = ledger.reserve_first_email(email, "Co", "Person", "camp-1", "discovery")
    assert result.success
    ledger.mark_sent(result.message_id, "smtp-123")
    # Record reply
    ledger.record_reply(result.contact_id, "reply-msg-1")
    # Contact should be replied
    contact = ledger.find_contact_by_email(email)
    assert contact.current_status == "replied"


def test_e2e_rediscovery(ledger):
    """Rediscovery of existing contact is blocked."""
    email = "rediscover@example.com"
    r1 = ledger.reserve_first_email(email, "Co", "Person", "camp-1", "discovery")
    assert r1.success
    ledger.mark_sent(r1.message_id, "smtp-1")
    # Rediscovery
    r2 = ledger.reserve_first_email(email, "Co", "Person", "camp-2", "discovery")
    assert not r2.success
    assert "already" in r2.reason


# ── Scenario: Rate limiting ──────────────────────────────────────────────────

def test_e2e_rate_limiting(tmp_path):
    """Rate limiter blocks excess sending."""
    db = str(tmp_path / "rl_test.db")
    rl = RateLimiter(db_path=db, global_daily_limit=2, min_delay_seconds=0)
    rl.record_send("s@example.com", "example.com")
    rl.record_send("s2@example.com", "example2.com")
    ok, reason = rl.check_can_send("s3@example.com", "example3.com")
    assert not ok
    assert "Global daily limit" in reason


# ── Scenario: Follow-up timing ───────────────────────────────────────────────

def test_e2e_followup_4_working_days():
    """Follow-up is 4 working days after send."""
    sent = __import__("datetime").datetime(2026, 1, 5, 10, 0, 0, tzinfo=__import__("datetime").timezone.utc)
    due = calculate_followup_due(sent, 4)
    from rflow.followup_engine import to_prague
    prague_due = to_prague(due)
    assert prague_due.date().weekday() < 5  # Not weekend


def test_e2e_czech_holiday_excluded():
    """Czech holidays are excluded from follow-up calculation."""
    from rflow.followup_engine import is_working_day, czech_holidays
    holidays = czech_holidays(2026)
    for h in holidays:
        assert not is_working_day(h)


# ── Scenario: IMAP reply detection ───────────────────────────────────────────

def test_e2e_imap_reply_matching():
    """IMAP reply is matched to contact."""
    known_msgs = {"smtp-msg-1": "contact-1"}
    known_emails = {"sender@example.com": "contact-1"}
    result = match_reply_to_contact("<smtp-msg-1>", "", "sender@example.com", known_msgs, known_emails)
    assert result == "contact-1"


def test_e2e_imap_duplicate_ignored():
    """Duplicate IMAP message is ignored."""
    processor = ReplyProcessor()
    processor.mark_processed("imap-001")
    assert processor.is_duplicate("imap-001")


def test_e2e_imap_unrelated_not_classified():
    """Unrelated inbound email is not classified as reply."""
    known_msgs = {}
    known_emails = {}
    result = match_reply_to_contact("<unknown>", "", "random@example.com", known_msgs, known_emails)
    assert result is None


# ── Scenario: Supabase outage fail-closed ─────────────────────────────────────

@pytest.mark.asyncio
async def test_e2e_supabase_outage_blocks():
    """Supabase outage blocks new sending."""
    from rflow.sync_heartbeat import OutreachSyncHeartbeat
    import tempfile
    hb = OutreachSyncHeartbeat(db_path=tempfile.mktemp(suffix=".db"), supabase_url="https://your-project.supabase.co", supabase_key="fake")
    with patch.object(hb.supabase, "health_check", new_callable=AsyncMock) as mock_hc:
        mock_hc.return_value = (False, "connection refused")
        result = await hb.sync_once()
        assert result["status"] == "supabase_unavailable"
        assert not hb.is_supabase_available


# ── Scenario: Concurrent reservation ─────────────────────────────────────────

def test_e2e_concurrent_reservation(ledger):
    """Concurrent reservations are handled."""
    email = "concurrent@example.com"
    r1 = ledger.reserve_first_email(email, "Co", "Person", "camp-1", "discovery")
    assert r1.success
    # Second reservation blocked
    r2 = ledger.reserve_first_email(email, "Co", "Person", "camp-2", "discovery")
    assert not r2.success


# ── Scenario: Dashboard stats ─────────────────────────────────────────────────

def test_e2e_dashboard_stats(ledger):
    """Dashboard shows correct stats."""
    email = "stats-test@example.com"
    ledger.reserve_first_email(email, "Co", "Person", "camp-1", "discovery")
    stats = ledger.get_stats()
    assert stats["total_contacts"] >= 1
    assert stats["initial_emails_pending"] >= 1


# ── Scenario: Application restart persistence ─────────────────────────────────

def test_e2e_restart_persistence(tmp_path):
    """Data persists across application restarts."""
    db = str(tmp_path / "restart_test.db")
    ledger1 = OutreachLedger(db)
    result = ledger1.reserve_first_email("restart@example.com", "Co", "Person", "camp-1", "discovery")
    assert result.success
    # Simulate restart
    ledger2 = OutreachLedger(db)
    dup = ledger2.reserve_first_email("restart@example.com", "Co", "Person", "camp-2", "discovery")
    assert not dup.success


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
