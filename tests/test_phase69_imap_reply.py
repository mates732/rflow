"""Tests for IMAP reply detection."""

import pytest
from datetime import datetime, timezone
from rflow.imap_reply import (
    normalize_email_address,
    extract_email_from_header,
    match_reply_to_contact,
    ReplyProcessor,
)
from rflow.outreach_ledger import OutreachLedger


def test_normalize_email():
    assert normalize_email_address("  Test@Example.COM  ") == "test@example.com"


def test_extract_email_from_header_with_angle_brackets():
    assert extract_email_from_header("John Doe <john@example.com>") == "john@example.com"


def test_extract_email_from_header_plain():
    assert extract_email_from_header("john@example.com") == "john@example.com"


def test_match_by_in_reply_to():
    known_msgs = {"msg-123": "contact-1"}
    known_emails = {}
    result = match_reply_to_contact("<msg-123>", "", "sender@example.com", known_msgs, known_emails)
    assert result == "contact-1"


def test_match_by_references():
    known_msgs = {"msg-456": "contact-2"}
    known_emails = {}
    result = match_reply_to_contact("", "<msg-456> <msg-789>", "sender@example.com", known_msgs, known_emails)
    assert result == "contact-2"


def test_match_by_sender_email():
    known_msgs = {}
    known_emails = {"sender@example.com": "contact-3"}
    result = match_reply_to_contact("", "", "sender@example.com", known_msgs, known_emails)
    assert result == "contact-3"


def test_no_match():
    known_msgs = {}
    known_emails = {}
    result = match_reply_to_contact("<msg-999>", "", "unknown@example.com", known_msgs, known_emails)
    assert result is None


def test_reply_processor_duplicate():
    processor = ReplyProcessor()
    processor.mark_processed("msg-001")
    assert processor.is_duplicate("msg-001")
    assert not processor.is_duplicate("msg-002")


def test_reply_processor_process_reply():
    processor = ReplyProcessor()
    result = processor.process_reply(
        imap_message_id="imap-001",
        in_reply_to="<msg-123>",
        references="",
        sender_header="John <john@example.com>",
        subject="Re: Hello",
        body="Thanks for reaching out",
        known_message_ids={"msg-123": "contact-1"},
        known_contact_emails={},
    )
    assert result is not None
    assert result["contact_id"] == "contact-1"
    assert processor.is_duplicate("imap-001")


def test_reply_processor_duplicate_ignored():
    processor = ReplyProcessor()
    processor.process_reply(
        imap_message_id="imap-001",
        in_reply_to="<msg-123>",
        references="",
        sender_header="John <john@example.com>",
        subject="Re: Hello",
        body="Thanks",
        known_message_ids={"msg-123": "contact-1"},
        known_contact_emails={},
    )
    # Second call should return None (duplicate)
    result = processor.process_reply(
        imap_message_id="imap-001",
        in_reply_to="<msg-123>",
        references="",
        sender_header="John <john@example.com>",
        subject="Re: Hello",
        body="Thanks",
        known_message_ids={"msg-123": "contact-1"},
        known_contact_emails={},
    )
    assert result is None


def test_reply_processor_no_match():
    processor = ReplyProcessor()
    result = processor.process_reply(
        imap_message_id="imap-002",
        in_reply_to="<msg-999>",
        references="",
        sender_header="Unknown <unknown@example.com>",
        subject="Hello",
        body="Hi there",
        known_message_ids={},
        known_contact_emails={},
    )
    assert result is None
    # Still marked as processed
    assert processor.is_duplicate("imap-002")


def test_real_ledger_reply_lookup_cancels_claim_and_deduplicates_after_restart(tmp_path):
    ledger = OutreachLedger(str(tmp_path / "ledger.sqlite"))
    reservation = ledger.reserve_first_email("contact@example.test")
    assert ledger.mark_sent(
        reservation.message_id, provider_message_id="<outgoing@example.test>",
        sent_at=datetime(2020, 1, 6, tzinfo=timezone.utc),
    )
    [due] = ledger.get_due_followups()
    assert ledger.claim_followup(due["id"], "worker")
    fields = {
        "imap_message_id": "<reply@example.test>",
        "in_reply_to": "outgoing@example.test",
        "references": "",
        "sender_header": "contact@example.test",
        "subject": "Re: Fixture",
        "body": "Fictional reply",
    }
    assert ReplyProcessor(ledger).process_reply(**fields)["contact_id"] == reservation.contact_id
    assert not ledger.mark_followup_processed(due["id"], "draft", "worker")
    assert ReplyProcessor(ledger).process_reply(**fields)["contact_id"] == reservation.contact_id
    with ledger._connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM outreach_events WHERE contact_id=? AND event_type='reply_received'",
            (reservation.contact_id,),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT status FROM outreach_followups WHERE id=?", (due["id"],),
        ).fetchone()[0] == "cancelled"


def test_real_ledger_reply_matching_by_sender_and_empty_reference(tmp_path):
    ledger = OutreachLedger(str(tmp_path / "ledger.sqlite"))
    reservation = ledger.reserve_first_email("contact@example.test")
    processor = ReplyProcessor(ledger)
    result = processor.process_reply(
        imap_message_id="reply", in_reply_to="<>", references="",
        sender_header="contact@example.test", subject="", body="",
    )
    assert result["contact_id"] == reservation.contact_id
    assert ledger.find_contacts_by_message_ids(["<>"]) == {}


def test_ledger_failure_does_not_mark_reply_processed(tmp_path, monkeypatch):
    ledger = OutreachLedger(str(tmp_path / "ledger.sqlite"))
    reservation = ledger.reserve_first_email("contact@example.test")
    processor = ReplyProcessor(ledger)
    fields = {
        "imap_message_id": "reply", "in_reply_to": "", "references": "",
        "sender_header": "contact@example.test", "subject": "", "body": "",
    }
    record = ledger.record_reply
    monkeypatch.setattr(ledger, "record_reply", lambda **kwargs: False)
    with pytest.raises(RuntimeError, match="Could not record reply"):
        processor.process_reply(**fields)
    assert not processor.is_duplicate("reply")
    monkeypatch.setattr(ledger, "record_reply", record)
    assert processor.process_reply(**fields)["contact_id"] == reservation.contact_id


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
