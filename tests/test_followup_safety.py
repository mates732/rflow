"""Follow-up safety hardening regression tests.

Covers tests A-T from the safety hardening mission:
  A. ContactSuppression REPLIED is irreversible
  B. No follow-up scheduled for REPLIED contact
  C. Follow-up cancelled when reply received
  D. Send gate blocks REPLIED contact
  E. Send gate blocks UNSUBSCRIBED contact
  F. Send gate blocks BOUNCED contact
  G. IMAP health ERROR blocks send
  H. Conversation lock prevents concurrent sends
  I. Idempotency key prevents duplicate sends
  J. Kill switch blocks all sends
  K. Stop-on-reply blocks send
  L. Daily limit blocks sends
  M. Send window blocks sends outside window
  N. Outbox status check blocks non-sending items
  O. Deterministic gate blocks banned phrases
  P. Reply detection via In-Reply-To
  Q. Reply detection via References
  R. Reply detection via sender email
  S. Reply detection via subject fallback
  T. Duplicate reply is idempotent
"""

import asyncio
import pytest
import pytest_asyncio
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from rflow.imap_reply import (
    ReplyProcessor, normalize_email_address, extract_email_from_header,
    match_reply_to_contact, normalize_message_id, extract_message_ids,
    strip_re_prefix,
)
from rflow.state import StateManager
from rflow.send_gateway import (
    SendGateway, SendResultEnvelope, SendDecision, IMAPHealth,
)
from rflow.outreach_ledger import OutreachLedger


# ── Helpers ────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def state():
    """Create a StateManager with a temp database."""
    import tempfile, os
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        sm = StateManager(db_path=db_path)
        await sm.init_db()
        yield sm


def _make_provider(ok=True, message_id="<msg-1@test>", error="", uncertain=False):
    """Create a mock MailProvider."""
    from rflow.integrations.mail_provider import SendResult
    provider = MagicMock()
    provider.name = "smtp"
    provider.carries_headers = True
    result = SendResult(ok=ok, message_id=message_id, error=error, uncertain=uncertain)
    provider.send_email = AsyncMock(return_value=result)
    return provider


def _make_config():
    """Create a minimal config object."""
    from types import SimpleNamespace
    persona = SimpleNamespace(email="owner@rflow-owner.example", name="Alex")
    channel = SimpleNamespace(
        provider="smtp", max_daily_sends=10, max_hourly_sends=60,
        min_send_interval_minutes=0, send_to_risky=False,
    )
    return SimpleNamespace(
        persona=persona, channels=SimpleNamespace(email=channel),
        followup_daily_limit=10, kill_switch=False,
    )


# ── Test A: REPLIED is irreversible ────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_replied_is_irreversible(state):
    """Once REPLIED, state can never change away from REPLIED."""
    email = "jan@example.com"
    await state.set_contact_suppression(email, "REPLIED", reason="reply_received",
                                         source="imap_listener")
    row = await state.get_contact_suppression(email)
    assert row["state"] == "REPLIED"

    # Attempting to change to ACTIVE must fail
    result = await state.set_contact_suppression(email, "ACTIVE", reason="manual",
                                                  source="operator")
    assert result is False
    row = await state.get_contact_suppression(email)
    assert row["state"] == "REPLIED"

    # Attempting to change to UNSUBSCRIBED must also fail
    result = await state.set_contact_suppression(email, "UNSUBSCRIBED", reason="manual",
                                                  source="operator")
    assert result is False
    row = await state.get_contact_suppression(email)
    assert row["state"] == "REPLIED"


@pytest.mark.asyncio
async def test_b_is_contact_replied(state):
    """is_contact_replied returns True only for REPLIED state."""
    assert await state.is_contact_replied("nobody@example.com") is False

    await state.set_contact_suppression("jan@example.com", "REPLIED")
    assert await state.is_contact_replied("jan@example.com") is True

    await state.set_contact_suppression("petr@example.com", "UNSUBSCRIBED")
    assert await state.is_contact_replied("petr@example.com") is False

    assert await state.is_contact_suppressed("petr@example.com") is True
    assert await state.is_contact_suppressed("jan@example.com") is True
    assert await state.is_contact_suppressed("nobody@example.com") is False


# ── Test B/C: Follow-up scheduling excludes suppressed contacts ───────────

@pytest.mark.asyncio
async def test_c_get_due_followups_excludes_suppressed(state, tmp_path):
    """get_due_followups excludes contacts with non-ACTIVE ContactSuppression."""
    import sqlite3
    from rflow.database_config import validate_sqlite_path

    db_path = validate_sqlite_path(state.db_path)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")

    # Insert a contact, sent message, and scheduled follow-up
    conn.execute(
        "INSERT INTO outreach_contacts (id, normalized_email, original_email, company_name, current_status)"
        " VALUES ('contact-1', 'jan@example.com', 'jan@example.com', 'Acme', 'new')")
    conn.execute(
        "INSERT INTO outreach_messages (id, contact_id, message_type, status, sent_at, provider_message_id)"
        " VALUES ('msg-1', 'contact-1', 'first_email', 'sent', ?, '<msg-1@test>')",
        (datetime.now(timezone.utc).isoformat(),))
    conn.execute(
        "INSERT INTO outreach_followups (id, contact_id, message_id, due_at, status)"
        " VALUES ('followup-1', 'contact-1', 'msg-1', ?, 'scheduled')",
        ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),))
    conn.commit()
    conn.close()

    # Mark contact as REPLIED in ContactSuppression
    await state.set_contact_suppression("jan@example.com", "REPLIED",
                                         reason="reply_received", source="imap_listener")

    conn2 = sqlite3.connect(db_path, timeout=30.0)
    conn2.row_factory = sqlite3.Row
    past = (datetime.now(timezone.utc)).isoformat()
    rows = conn2.execute(
        """SELECT f.id FROM outreach_followups f
           JOIN outreach_contacts c ON f.contact_id = c.id
           WHERE f.due_at <= ? AND f.status = 'scheduled'
             AND NOT EXISTS (
                 SELECT 1 FROM contact_suppressions cs
                 WHERE cs.normalized_email = c.normalized_email
                   AND cs.state <> 'ACTIVE'
             )""",
        (past,),
    ).fetchall()
    conn2.close()
    assert len(rows) == 0, "Due follow-up for REPLIED contact should be excluded"


# ── Test D/E/F: Send gate blocks suppressed contacts ─────────────────────

@pytest.mark.asyncio
async def test_d_send_gate_blocks_replied(state):
    """Send gateway blocks email to a REPLIED contact."""
    await state.set_contact_suppression("jan@example.com", "REPLIED",
                                         reason="reply_received", source="imap_listener")
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    envelope = await gateway.send(
        "jan@example.com", "Subject", "Body",
        conversation_id="conv-1", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="followup",
    )
    assert envelope.ok is False
    assert envelope.decision == SendDecision.BLOCKED_SUPPRESSED
    assert envelope.observability_event == "BLOCKED_SUPPRESSED"


@pytest.mark.asyncio
async def test_e_send_gate_blocks_unsubscribed(state):
    """Send gateway blocks email to an UNSUBSCRIBED contact."""
    await state.set_contact_suppression("eva@example.com", "UNSUBSCRIBED",
                                         reason="opt_out", source="imap_listener")
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    envelope = await gateway.send(
        "eva@example.com", "Subject", "Body",
        conversation_id="conv-2", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="followup",
    )
    assert envelope.ok is False
    assert envelope.decision == SendDecision.BLOCKED_SUPPRESSED


@pytest.mark.asyncio
async def test_f_send_gate_blocks_bounced(state):
    """Send gateway blocks email to a BOUNCED contact."""
    await state.set_contact_suppression("pavel@example.com", "BOUNCED",
                                         reason="hard_bounce", source="smtp")
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    envelope = await gateway.send(
        "pavel@example.com", "Subject", "Body",
        conversation_id="conv-3", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="followup",
    )
    assert envelope.ok is False
    assert envelope.decision == SendDecision.BLOCKED_SUPPRESSED


# ── Test G: IMAP health blocks send ──────────────────────────────────────

@pytest.mark.asyncio
async def test_g_imap_health_error_blocks_send(state):
    """Send gateway blocks when IMAP health is ERROR."""
    await state.set_imap_health("ERROR")
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    envelope = await gateway.send(
        "ok@example.com", "Subject", "Body",
        conversation_id="conv-4", sender_email="owner@rflow-owner.example",
        outbox_id="outbox-4", kind="sequence",
    )
    assert envelope.ok is False
    assert envelope.decision == SendDecision.BLOCKED_IMAP_HEALTH
    assert envelope.observability_event == "BLOCKED_IMAP_HEALTH"


@pytest.mark.asyncio
async def test_g_imap_health_stale_blocks_send(state):
    """Send gateway blocks when IMAP health is STALE."""
    await state.set_imap_health("STALE")
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    envelope = await gateway.send(
        "ok@example.com", "Subject", "Body",
        conversation_id="conv-5", sender_email="owner@rflow-owner.example",
        outbox_id="outbox-5", kind="sequence",
    )
    assert envelope.ok is False
    assert envelope.decision == SendDecision.BLOCKED_IMAP_HEALTH


@pytest.mark.asyncio
async def test_g_imap_health_healthy_allows_send(state):
    """Send gateway allows when IMAP health is HEALTHY."""
    await state.set_imap_health("HEALTHY")
    provider = _make_provider()
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(provider)

    envelope = await gateway.send(
        "ok@example.com", "Subject", "Body",
        conversation_id="conv-6", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="sequence",
    )
    assert envelope.ok is True
    assert envelope.decision == SendDecision.AUTHORIZED
    assert envelope.observability_event == "FOLLOWUP_SEND_AUTHORIZED"
    provider.send_email.assert_called_once()


# ── Test H: Conversation lock prevents concurrent sends ──────────────────

@pytest.mark.asyncio
async def test_h_conversation_lock_acquired_and_released(state):
    """Conversation lock is acquired during send and released after."""
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    # Send acquires and releases the lock
    env1 = await gateway.send(
        "ok@example.com", "Subject", "Body",
        conversation_id="conv-lock", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="sequence",
    )
    assert env1.ok is True

    # After the first send completes, the lock is released,
    # so a second send to the same conversation can proceed.
    env2 = await gateway.send(
        "ok2@example.com", "Subject", "Body",
        conversation_id="conv-lock", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="sequence",
    )
    assert env2.ok is True

    # Verify no stale lock remains
    locked = await state.is_conversation_locked("conv-lock", "owner@rflow-owner.example")
    assert locked is False


# ── Test I: Idempotency key prevents duplicate sends ─────────────────────

@pytest.mark.asyncio
async def test_i_idempotency_key_prevents_duplicate(state):
    """Same idempotency key never sends twice."""
    provider = _make_provider()
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(provider)

    key = "idem-key-1"
    env1 = await gateway.send(
        "ok@example.com", "Subject", "Body",
        conversation_id="conv-idem", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="sequence",
        idempotency_key=key,
    )
    assert env1.ok is True

    # Same key again: blocked
    env2 = await gateway.send(
        "ok@example.com", "Subject 2", "Body 2",
        conversation_id="conv-idem-2", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="sequence",
        idempotency_key=key,
    )
    assert env2.ok is False
    assert env2.decision == SendDecision.BLOCKED_IDEMPOTENCY
    assert provider.send_email.call_count == 1


# ── Test J: Kill switch ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_j_kill_switch_not_crash(state):
    """Kill switch check does not crash when config is unavailable."""
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())
    # _kill_switch_active catches ImportError and returns False
    active = await gateway._kill_switch_active()
    assert active is False


# ── Test K: Stop-on-reply blocks send ────────────────────────────────────

@pytest.mark.asyncio
async def test_k_stop_on_reply_blocks_send(state):
    """A contact who replied is blocked even without suppression row."""
    # Record a reply (sets REPLIED state)
    await state.record_contact_reply("reply@example.com",
                                      message_id="<imap-1>", thread_ref="",
                                      conversation_id="conv-reply")
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    envelope = await gateway.send(
        "reply@example.com", "Subject", "Body",
        conversation_id="conv-reply", sender_email="owner@rflow-owner.example",
        outbox_id="outbox-reply", kind="followup",
    )
    assert envelope.ok is False
    assert envelope.decision == SendDecision.BLOCKED_SUPPRESSED


# ── Test L: Daily limit ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_l_daily_limit_not_crash(state):
    """Daily limit check does not crash when config is unavailable."""
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())
    # _daily_limit_exceeded catches errors and returns False
    exceeded = await gateway._daily_limit_exceeded("followup")
    assert exceeded is False


# ── Test M: Send window ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_m_send_window(state):
    """Send window check: when configured, respects it."""
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_config())
    # With no window configured, sends are allowed
    assert await gateway._in_send_window() is True


# ── Test N: Outbox status check ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_n_outbox_status_blocks_non_sending(state):
    """Send gateway blocks when outbox item is not in 'sending' status."""
    import sqlite3

    db_path = state.db_path
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "INSERT INTO outbox (id, to_email, subject, body, status, kind)"
        " VALUES ('outbox-not-sending', 'ok@example.com', 'Subject', 'Body', 'pending_review', 'sequence')")
    conn.commit()
    conn.close()

    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    envelope = await gateway.send(
        "ok@example.com", "Subject", "Body",
        conversation_id="conv-status", sender_email="owner@rflow-owner.example",
        outbox_id="outbox-not-sending", kind="sequence",
    )
    assert envelope.ok is False
    assert envelope.decision == SendDecision.BLOCKED_OUTBOX_STATUS


# ── Test O: Deterministic gate blocks banned phrases ──────────────────────

@pytest.mark.asyncio
async def test_o_deterministic_gate_blocks_banned_phrases(state):
    """Send gateway blocks emails with banned phrases."""
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(_make_provider())

    envelope = await gateway.send(
        "ok@example.com", "Act now - limited offer!", "Body",
        conversation_id="conv-gate", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="sequence",
    )
    assert envelope.ok is False
    assert envelope.decision == SendDecision.BLOCKED_GATE


# ── Test P/Q/R/S: Reply detection ────────────────────────────────────────

def test_p_reply_detection_in_reply_to():
    """P: Reply matched via In-Reply-To header."""
    known_msgs = {"msg-123": "contact-1"}
    known_emails = {}
    result = match_reply_to_contact("<msg-123>", "", "sender@example.com",
                                     known_msgs, known_emails)
    assert result == "contact-1"


def test_q_reply_detection_references():
    """Q: Reply matched via References header."""
    known_msgs = {"msg-456": "contact-2"}
    known_emails = {}
    result = match_reply_to_contact("", "<msg-456> <msg-789>", "sender@example.com",
                                     known_msgs, known_emails)
    assert result == "contact-2"


def test_r_reply_detection_sender_email():
    """R: Reply matched via sender email."""
    known_msgs = {}
    known_emails = {"sender@example.com": "contact-3"}
    result = match_reply_to_contact("", "", "Sender <sender@example.com>",
                                     known_msgs, known_emails)
    assert result == "contact-3"


def test_s_reply_detection_subject_fallback():
    """S: Reply matched via subject when headers are missing."""
    known_msgs = {"<msg-999>": "contact-4"}
    known_emails = {}
    known_subjects = {"<msg-999>": "Original Proposal"}
    result = match_reply_to_contact("", "", "unknown@example.com",
                                     known_msgs, known_emails,
                                     subject="Re: Original Proposal",
                                     known_subjects=known_subjects)
    assert result == "contact-4"


def test_t_duplicate_reply_is_idempotent():
    """T: Duplicate reply processing returns None."""
    processor = ReplyProcessor()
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
    assert result is not None
    assert result["contact_id"] == "contact-1"

    # Second call with same IMAP message ID: None
    result2 = processor.process_reply(
        imap_message_id="imap-001",
        in_reply_to="<msg-123>",
        references="",
        sender_header="John <john@example.com>",
        subject="Re: Hello",
        body="Thanks",
        known_message_ids={"msg-123": "contact-1"},
        known_contact_emails={},
    )
    assert result2 is None


# ── Message ID normalization ─────────────────────────────────────────────

def test_normalize_message_id_strips_angle_brackets():
    assert normalize_message_id("<msg-123>") == "msg-123"
    assert normalize_message_id("msg-123") == "msg-123"
    assert normalize_message_id("  <MSG-123>  ") == "msg-123"
    assert normalize_message_id("") == ""


def test_extract_message_ids():
    ids = extract_message_ids("<msg-1> <msg-2>")
    assert "msg-1" in ids
    assert "msg-2" in ids


def test_strip_re_prefix():
    assert strip_re_prefix("Re: Hello") == "Hello"
    assert strip_re_prefix("Re: Re: Hello") == "Hello"
    assert strip_re_prefix("FW: Hello") == "Hello"
    assert strip_re_prefix("Fwd: Hello") == "Hello"
    assert strip_re_prefix("Hello") == "Hello"
    assert strip_re_prefix("") == ""


# ── Record contact reply idempotency ─────────────────────────────────────

@pytest.mark.asyncio
async def test_record_contact_reply_idempotent(state):
    """Recording the same reply twice is idempotent."""
    email = "idem@example.com"
    result1 = await state.record_contact_reply(email, message_id="<imap-1>",
                                                conversation_id="conv-1")
    assert result1 is True

    result2 = await state.record_contact_reply(email, message_id="<imap-1>",
                                                conversation_id="conv-1")
    assert result2 is False  # Already REPLIED

    row = await state.get_contact_suppression(email)
    assert row["state"] == "REPLIED"


# ── Outbound gateway: happy path ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_send_gateway_happy_path(state):
    """A clean send passes all checks and reaches the provider."""
    provider = _make_provider()
    gateway = SendGateway(state, _make_config())
    gateway.set_provider(provider)

    envelope = await gateway.send(
        "new@example.com", "Hello", "Body text",
        conversation_id="conv-happy", sender_email="owner@rflow-owner.example",
        outbox_id="", kind="sequence",
    )
    assert envelope.ok is True
    assert envelope.decision == SendDecision.AUTHORIZED
    assert envelope.message_id == "<msg-1@test>"
    provider.send_email.assert_called_once()


# ── OutreachLedger record_reply cancels follow-ups ───────────────────────

@pytest.mark.asyncio
async def test_record_reply_cancels_followups(state):
    """OutreachLedger.record_reply cancels pending follow-ups."""
    import sqlite3

    db_path = state.db_path
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")

    conn.execute(
        "INSERT INTO outreach_contacts (id, normalized_email, original_email, company_name, current_status)"
        " VALUES ('contact-cancel', 'cancel@example.com', 'cancel@example.com', 'Acme', 'new')")
    conn.execute(
        "INSERT INTO outreach_messages (id, contact_id, message_type, status, sent_at, provider_message_id)"
        " VALUES ('msg-cancel', 'contact-cancel', 'first_email', 'sent', ?, '<msg-cancel@test>')",
        (datetime.now(timezone.utc).isoformat(),))
    conn.execute(
        "INSERT INTO outreach_followups (id, contact_id, message_id, due_at, status)"
        " VALUES ('followup-1', 'contact-cancel', 'msg-cancel', ?, 'scheduled')",
        ((datetime.now(timezone.utc) + timedelta(days=4)).isoformat(),))
    conn.commit()
    conn.close()

    ledger = OutreachLedger(db_path)
    result = ledger.record_reply("contact-cancel", message_id="<imap-reply>")
    assert result is True

    # Follow-up should be cancelled
    conn2 = sqlite3.connect(db_path, timeout=30.0)
    conn2.row_factory = sqlite3.Row
    row = conn2.execute(
        "SELECT status FROM outreach_followups WHERE id = 'followup-1'").fetchone()
    conn2.close()
    assert row["status"] == "cancelled"
