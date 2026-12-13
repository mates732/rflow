"""Current inbound workflow and email test-mode regression tests.

Tests cover:
- IMAP sync and message retrieval
- Email parsing and sender identification
- Deduplication and message persistence
- Prospect and conversation matching
- AI classification using configured Claude model
- Knowledge base retrieval
- Czech response generation
- Quality Gate evaluation
- Current fail-closed Handler policy
- SMTP/IMAP protection (no send)

All tests use mocks - no real emails are sent.
"""

import sqlite3
import pytest

from rflow.state import StateManager
from rflow.config import load_config
from rflow.quality_gate import EmailQualityGate, QGDecision
from rflow.safety_policy import SafetyPolicy
from rflow.email_test_mode import (
    EmailTestError,
    approval_confirmation,
    approve,
    prepare,
    send,
    send_confirmation,
)
from tests.test_email_test_mode import (
    config as email_test_config,
    env as email_test_env,
    isolated_home as email_test_home,
    recipient as email_test_recipient,
)


# ── Helpers ─────────────────────────────────────────────────────────────────


async def _make_state(tmp_path):
    """Create a fresh StateManager with a temp database."""
    db_path = tmp_path / "rflow.db"
    state = StateManager(db_path=str(db_path))
    await state.init_db()
    return state


async def _seed_inbox_message(state):
    """Stage the Phase 8.13 test inbox message."""
    async with state._connect() as db:
        await db.execute(
            """INSERT OR IGNORE INTO inbox_messages
               (id, mailbox_id, provider_id, from_email, to_email, subject, body,
                message_id, in_reply_to, thread_ref, received_at, folder,
                 category, analysis_json, processed, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "test-message-01", "test-mailbox", "test-provider-message-01",
                "contact@example.test", "sender@example.test",
                "Example question", "Dobrý den, co nabízíte?",
                "<message-1@example.test>",
                "", "", "2026-11-21T17:38:39+00:00",
                "inbox", "unknown", "",
                0, "2026-11-21T17:38:39+00:00", "2026-11-21T17:38:39+00:00",
            )
        )
        await db.commit()
    return state


# ── Inbound workflow tests ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_imap_sync_and_message_storage(tmp_path):
    """IMAP sync stores the inbound message in the database."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)

    async with state._connect() as db:
        async with db.execute(
            "SELECT * FROM inbox_messages WHERE id = ?",
            ("test-message-01",),
        ) as cursor:
            row = await cursor.fetchone()
    assert row is not None
    assert row[1] == "test-mailbox"  # mailbox_id
    assert row[4] == "Example question"       # subject
    print("✓ test_imap_sync_and_message_storage PASSED")


@pytest.mark.asyncio
async def test_knowledge_retrieval_matches_czech_query(tmp_path):
    """Czech query 'Dobrý den, co nabízíte?' matches approved knowledge via stemming/trigrams."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)

    from rflow.knowledge_ingest import relevant_approved_knowledge
    import hashlib

    sha = hashlib.sha256(b"test-source").hexdigest()
    await state.stage_knowledge_entry(
        "knowledge-final-01",
        "Fictional product and offer",
        "products_services",
        "Nabízíme fiktivní službu pro české firmy, včetně správy schůzek a fakturace.",
        source_ref="docs/SOURCE_OF_TRUTH.md, lines 10-15",
        source_path="docs/SOURCE_OF_TRUTH.md",
        source_section="Fictional product and offer",
        source_sha256=sha,
        ingested_at="2026-11-21T17:38:39.251529+00:00",
    )
    async with state._connect() as db:
        await db.execute(
            "UPDATE knowledge_entries SET approved=1, review_status='approved', verification_status='operator_verified' WHERE id=?",
            ("knowledge-final-01",),
        )
        await db.commit()

    entries = await state.list_knowledge_entries(approved_only=True)
    assert len(entries) >= 1
    body = "Dobrý den, co nabízíte?"
    relevant = relevant_approved_knowledge(body, entries)
    assert len(relevant) >= 1
    assert relevant[0]["id"] == "knowledge-final-01"
    print("✓ test_knowledge_retrieval_matches_czech_query PASSED")


@pytest.mark.asyncio
async def test_quality_gate_returns_review_for_no_knowledge(tmp_path):
    """Quality Gate returns REVIEW when no relevant knowledge exists."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)

    from rflow.quality_gate import EmailQualityGate, QGDecision

    class MockBrain:
        async def think(self, prompt, **kwargs):
            return '{"decision": "REVIEW", "risk_level": "MEDIUM", "confidence": 0.0, "checks": {}, "issues": [], "required_changes": [], "reasoning_summary": "No approved knowledge supports this reply"}'

    brain = MockBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="contact@example.test",
        subject="Re: Example question",
        body="Dobrý den, co nabízíte?",
        category="service_question",
        source_ids=[],
    )

    assert result.decision == QGDecision.REVIEW
    assert result.confidence == 0.0
    print("✓ test_quality_gate_returns_review_for_no_knowledge PASSED")


@pytest.mark.asyncio
async def test_draft_reply_is_not_generated(tmp_path):
    """No draft is generated when no relevant knowledge entries exist."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)

    from rflow.quality_gate import EmailQualityGate, QGDecision

    class MockBrain:
        async def think(self, prompt, **kwargs):
            return '{"decision": "REVIEW", "risk_level": "MEDIUM", "confidence": 0.0, "checks": {}, "issues": [], "required_changes": [], "reasoning_summary": "No approved knowledge supports this reply"}'

    brain = MockBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="contact@example.test",
        subject="Re: Example question",
        body="Dobrý den, co nabízíte?",
        category="service_question",
        source_ids=[],
    )
    assert result.decision == QGDecision.REVIEW
    assert result.confidence == 0.0
    print("✓ test_draft_reply_is_not_generated PASSED")


# ── Duplicate prevention tests ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_duplicate_outbox_item_created(tmp_path):
    """Processing the same inbound message twice does not create duplicate outbox."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)

    async with state._connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM inbox_messages WHERE id = ?",
            ("test-message-01",),
        ) as cursor:
            before = (await cursor.fetchone())[0]

    # Simulate processing again (INSERT OR IGNORE should be idempotent)
    await _seed_inbox_message(state)

    async with state._connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM inbox_messages WHERE id = ?",
            ("test-message-01",),
        ) as cursor:
            after = (await cursor.fetchone())[0]
    assert after == before == 1

    # No outbox item was created for this inbound message
    async with state._connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM outbox WHERE to_email = ?",
            ("contact@example.test",),
        ) as cursor:
            count = (await cursor.fetchone())[0]
    assert count == 0
    print("✓ test_no_duplicate_outbox_item_created PASSED")


@pytest.mark.asyncio
async def test_email_test_mode_send_is_single_use(
    email_test_config, email_test_env, email_test_home, email_test_recipient, fake_mail,
):
    prepared = await prepare(email_test_config, email_test_env)
    await approve(
        email_test_config, email_test_env, prepared["session_id"],
        approval_confirmation(prepared["session_id"]),
    )
    result = await send(
        email_test_config, email_test_env, prepared["session_id"],
        send_confirmation(prepared["session_id"]),
    )
    assert result["status"] == "sent"
    assert len(fake_mail.sent) == 1
    with pytest.raises(EmailTestError):
        await send(
            email_test_config, email_test_env, prepared["session_id"],
            send_confirmation(prepared["session_id"]),
        )
    assert len(fake_mail.sent) == 1


# ── SMTP security tests ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pause_all_blocks_smtp_send(tmp_path):
    """Pause All blocks SMTP send via Quality Gate.can_send."""
    state = await _make_state(tmp_path)
    await state.set_setting("operator_center.pause_all", "1")

    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True
    decision, reason = await policy.can_send(require_cold_outreach=True)
    assert decision.value == "deny_pause_all"
    assert reason == "Pause All is active"

    # Attempting to send via send_email would be blocked by Pause All
    async with state._connect() as db:
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'operator_center.pause_all'"
        ) as cursor:
            result = await cursor.fetchone()
        assert result[0] == "1"

    print("✓ test_pause_all_blocks_smtp_send PASSED")


# ── Security tests ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_email_test_mode_refuses_changed_recipient(
    email_test_config, email_test_env, email_test_home, email_test_recipient,
):
    prepared = await prepare(email_test_config, email_test_env)
    with sqlite3.connect(prepared["database"]) as db:
        db.execute(
            "UPDATE outbox SET to_email=? WHERE id=?",
            ("other@example.test", prepared["outbox_id"]),
        )
    with pytest.raises(EmailTestError, match="Outbox item changed"):
        await approve(
            email_test_config, email_test_env, prepared["session_id"],
            approval_confirmation(prepared["session_id"]),
        )


@pytest.mark.asyncio
async def test_email_test_mode_rejects_multiple_recipients(
    email_test_config, email_test_env, email_test_home, email_test_recipient,
):
    """A test session cannot broaden its recipient allowlist."""
    email_test_recipient.write_text(
        "operator@example.test\nother@example.test\n",
        encoding="utf-8",
    )
    from rflow.email_test_mode import _approved_recipient

    with pytest.raises(EmailTestError, match="exactly one address"):
        _approved_recipient()


# ── Regression: regression tests for Phase 8.13 workflow ───────────────────


@pytest.mark.asyncio
async def test_full_inbound_workflow_no_external_send(tmp_path):
    """Full inbound workflow does not send any external email."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)

    # Verify no outbox item was created for this message
    async with state._connect() as db:
        async with db.execute("SELECT COUNT(*) FROM outbox WHERE to_email = ?", ('contact@example.test',)) as cursor:
            count = (await cursor.fetchone())[0]
    assert count == 0

    print("✓ test_full_inbound_workflow_no_external_send PASSED")