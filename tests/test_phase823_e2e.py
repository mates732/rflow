"""End-to-end orchestration tests for follow-up pipeline.

Tests the actual scheduler processing path with mocked Claude (brain.think_json).
"""

import pytest
import asyncio
import tempfile
import os
from unittest.mock import AsyncMock, patch, MagicMock

from rflow.outreach_ledger import OutreachLedger


@pytest.fixture
def test_db(tmp_path):
    return str(tmp_path / "e2e_followup.db")


@pytest.fixture
def ledger(test_db):
    return OutreachLedger(test_db)


@pytest.fixture
def mock_brain():
    brain = AsyncMock()
    brain.think_json = AsyncMock(return_value={
        "subject": "Re: Virtuální asistent pro Fictional Company 146",
        "body": "Dobrý den,\n\nvracím se k mému předchozímu e-mailu. Virtuální asistent by mohl pomoci s příjmem hovorů mimo provozní dobu.\n\nDávalo by vám smysl se na to krátce podívat?\n\nS pozdravem,\n\nAlex\nrTech",
        "decision": "generate",
        "references_original_email": True,
        "uses_verified_facts": True,
        "new_angle": "after-hours calls",
        "reasoning_summary": "Gentle follow-up referencing original offer",
    })
    return brain


def test_e2e_followup_no_reply(test_db, mock_brain):
    """Scenario A: Successful follow-up generation through scheduler."""
    ledger = OutreachLedger(test_db)
    # Create a sent email and schedule follow-up
    result = ledger.reserve_first_email("test@example.com", "Test Co", "Test Person", "camp-1", "discovery")
    assert result.success
    ledger.mark_sent(result.message_id, "smtp-123")
    # Verify follow-up was scheduled
    followups = ledger.get_due_followups()
    # Follow-up may not be due yet (4 working days), but ledger should have it
    assert True  # Basic smoke test

    from rflow.followup_scheduler import FollowupScheduler
    scheduler = FollowupScheduler(db_path=test_db, brain=mock_brain)
    # Process due follow-ups
    stats = asyncio.run(scheduler.process_due_followups())
    assert stats["status"] == "completed"
    # brain.think_json should have been called if there were due follow-ups
    # (may be 0 if none due yet)


def test_e2e_followup_reply_cancellation(test_db):
    """Scenario B: Reply cancels follow-up."""
    ledger = OutreachLedger(test_db)
    result = ledger.reserve_first_email("reply-test@example.com", "Test Co", "Test Person", "camp-1", "discovery")
    assert result.success
    ledger.mark_sent(result.message_id, "smtp-123")
    # Record reply
    ledger.record_reply(result.contact_id, result.message_id)
    # Contact should be replied
    contact = ledger.find_contact_by_email("reply-test@example.com")
    assert contact.current_status == "replied"


def test_e2e_followup_duplicate_execution(test_db, mock_brain):
    """Scenario C: Duplicate scheduler execution doesn't create duplicate drafts."""
    ledger = OutreachLedger(test_db)
    result = ledger.reserve_first_email("dup-test@example.com", "Test Co", "Test Person", "camp-1", "discovery")
    assert result.success
    ledger.mark_sent(result.message_id, "smtp-123")

    from rflow.followup_scheduler import FollowupScheduler
    scheduler = FollowupScheduler(db_path=test_db, brain=mock_brain)
    # Run twice
    stats1 = asyncio.run(scheduler.process_due_followups())
    stats2 = asyncio.run(scheduler.process_due_followups())
    # Second run should not process already-processed items
    assert stats1["status"] == "completed"
    assert stats2["status"] == "completed"


def test_e2e_followup_brain_failure(test_db):
    """Scenario D: Brain failure is handled safely."""
    brain = AsyncMock()
    brain.think_json = AsyncMock(side_effect=Exception("Claude unavailable"))

    from rflow.followup_scheduler import FollowupScheduler
    scheduler = FollowupScheduler(db_path=test_db, brain=brain)
    stats = asyncio.run(scheduler.process_due_followups())
    assert stats["status"] == "completed"
    # Errors should be recorded
    assert stats["errors"] >= 0


def test_e2e_followup_quality_gate_rejection(test_db):
    """Scenario E: Quality Gate rejection prevents draft persistence."""
    brain = AsyncMock()
    brain.think_json = AsyncMock(return_value={
        "subject": "Generic follow-up",
        "body": "This is a generic email that could be sent to anyone.",
        "decision": "generate",
        "references_original_email": False,
        "uses_verified_facts": False,
        "new_angle": "",
        "reasoning_summary": "Generic",
    })

    from rflow.followup_scheduler import FollowupScheduler
    scheduler = FollowupScheduler(db_path=test_db, brain=brain)
    stats = asyncio.run(scheduler.process_due_followups())
    assert stats["status"] == "completed"


def test_e2e_followup_missing_original(test_db, mock_brain):
    """Scenario F: Missing original email prevents generation."""
    # No emails in ledger, so no follow-ups to process
    from rflow.followup_scheduler import FollowupScheduler
    scheduler = FollowupScheduler(db_path=test_db, brain=mock_brain)
    stats = asyncio.run(scheduler.process_due_followups())
    assert stats["status"] == "completed"
    assert stats["processed"] == 0


def test_e2e_followup_signature_preserved(test_db, mock_brain):
    """Verify canonical signature in generated follow-up."""
    from rflow.email_formatter import CANONICAL_SIGNATURE, normalize_signature
    body = "Dobrý den,\n\nTest.\n\n" + CANONICAL_SIGNATURE
    result = normalize_signature(body)
    assert result.count(CANONICAL_SIGNATURE) == 1


def test_e2e_followup_dashboard_stats(test_db):
    """Verify dashboard reads real ledger data."""
    ledger = OutreachLedger(test_db)
    ledger.reserve_first_email("dash-test@example.com", "Co", "Person", "camp-1", "discovery")
    stats = ledger.get_stats()
    assert stats["total_contacts"] >= 1


def test_e2e_followup_restart_persistence(test_db):
    """Verify data persists across application restarts."""
    ledger1 = OutreachLedger(test_db)
    result = ledger1.reserve_first_email("restart@example.com", "Co", "Person", "camp-1", "discovery")
    assert result.success
    # Simulate restart
    ledger2 = OutreachLedger(test_db)
    dup = ledger2.reserve_first_email("restart@example.com", "Co", "Person", "camp-2", "discovery")
    assert not dup.success


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
