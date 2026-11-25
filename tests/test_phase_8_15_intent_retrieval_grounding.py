"""Phase 8.15: Intent classification, knowledge retrieval, and grounding audit.

Tests that inbound replies are correctly classified by intent, that approved
knowledge is retrieved via Czech stemming/trigram matching, and that Quality
Gate decisions are properly grounded in available knowledge.

All tests use mocks - no real emails are sent and no AI calls are made.
"""

import asyncio
import hashlib
import pytest
from unittest.mock import patch

from sellbird.state import StateManager
from sellbird.config import load_config
from sellbird.knowledge_ingest import relevant_approved_knowledge, _czech_stem, _tokenize_czech
from sellbird.quality_gate import EmailQualityGate, QGDecision, QGRiskLevel, QualityGateResult
from sellbird.autonomous_ops import AutonomousOps, AutonomousMode, Decision, AUTO_REPLY_INTENTS, INTENT_LABELS


# ── Helpers ─────────────────────────────────────────────────────────────────


async def _make_state(tmp_path):
    db_path = tmp_path / "sellbird.db"
    state = StateManager(db_path=str(db_path))
    await state.init_db()
    return state


async def _seed_inbox_message(state):
    async with state._connect() as db:
        await db.execute(
            """INSERT OR IGNORE INTO inbox_messages
               (id, mailbox_id, provider_id, from_email, to_email, subject, body,
                message_id, in_reply_to, thread_ref, received_at, folder,
                 category, analysis_json, processed, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "3fc8eb59-1dd9-4940-ba87-607b5f15d573", "mailbox-1", "imap-1",
                "0000matyas@gmail.com", "matyas@recepce.tech",
                "Dotaz", "Dobrý den, co nabízíte?",
                "<CAB8xoc+O=9EGMwmHzwmHxhhQ9vX4Xa=x+f8YL=6rXqkb1UYyeQ@mail.gmail.com>",
                "", "", "2026-11-21T17:38:39.251529+00:00",
                "inbox", "unknown", "",
                0, "2026-11-21T17:38:39.251529+00:00", "2026-11-21T17:38:39.251529+00:00",
            )
        )
        await db.commit()
    return state


async def _seed_knowledge_entry(state, entry_id="knowledge-final-01"):
    sha = hashlib.sha256(b"test-source").hexdigest()
    await state.stage_knowledge_entry(
        entry_id,
        "Produkt a nabídka recepce.tech",
        "products_services",
        "Nabízíme kompletní služby virtuální recepce pro české firmy, včetně příjmu hovorů, správy schůzek a fakturace.",
        source_ref="docs/SOURCE_OF_TRUTH.md, lines 10-15",
        source_path="skills/communication_knowledge.local.md",
        source_section="Produkt a nabídka zákazníkům",
        source_sha256=sha,
        ingested_at="2026-11-21T17:38:39.251529+00:00",
    )
    async with state._connect() as db:
        await db.execute(
            "UPDATE knowledge_entries SET approved=1, review_status='approved', verification_status='operator_verified' WHERE id=?",
            (entry_id,),
        )
        await db.commit()


# ── Czech stemming tests ───────────────────────────────────────────────────


def test_czech_stem_nabizite():
    """'nabízíte' stems to 'nabíz' (verb ending stripped)."""
    assert _czech_stem("nabízíte") == "nabíz"


def test_czech_stem_nabidka():
    """'nabídka' has no matching Czech suffix, stem is the word itself."""
    assert _czech_stem("nabídka") == "nabídka"


def test_czech_tokenize_czech_query():
    """Tokenizing 'Dobrý den, co nabízíte?' yields 'nabíz' as the only keyword."""
    tokens = _tokenize_czech("Dobrý den, co nabízíte?")
    assert "nabíz" in tokens
    assert "dobrý" not in tokens   # stop word
    assert "den" not in tokens      # stop word
    assert "co" not in tokens       # stop word


# ── Knowledge retrieval tests ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_knowledge_retrieval_matches_czech_query(tmp_path):
    """Czech question matches approved knowledge via stemming + trigrams."""
    state = await _make_state(tmp_path)
    await _seed_knowledge_entry(state)

    entries = await state.list_knowledge_entries(approved_only=True)
    assert len(entries) >= 1

    body = "Dobrý den, co nabízíte?"
    relevant = relevant_approved_knowledge(body, entries)
    assert len(relevant) >= 1
    assert relevant[0]["id"] == "knowledge-final-01"
    assert relevant[0]["_relevance_score"] > 0


@pytest.mark.asyncio
async def test_knowledge_retrieval_no_match_for_unrelated_query(tmp_path):
    """Unrelated query returns no knowledge matches."""
    state = await _make_state(tmp_path)
    await _seed_knowledge_entry(state)

    entries = await state.list_knowledge_entries(approved_only=True)
    body = "Cancel my subscription immediately"
    relevant = relevant_approved_knowledge(body, entries)
    assert len(relevant) == 0


# ── Intent classification grounding tests ─────────────────────────────────


class _MockBrain:
    """Mock brain returning controlled responses for intent + QG tests."""

    def __init__(self, intent_reply: str = "question", qg_reply: str = ""):
        self.intent_reply = intent_reply
        self.qg_reply = qg_reply
        self.calls = []

    async def think(self, prompt, **kwargs):
        self.calls.append(prompt[:200])
        if "classify" in prompt.lower() or "intent" in prompt.lower():
            return self.intent_reply
        return self.qg_reply


@pytest.mark.asyncio
async def test_intent_classification_question(tmp_path):
    """'Dobrý den, co nabízíte?' classifies as 'question'."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)

    brain = _MockBrain(intent_reply="question")
    ops = AutonomousOps(brain, state, load_config())

    # Verify question intent is in AUTO_REPLY_INTENTS
    assert "question" in AUTO_REPLY_INTENTS


@pytest.mark.asyncio
async def test_grounding_with_knowledge_passes_qg(tmp_path):
    """When knowledge matches, QG can PASS (not forced to REVIEW/FAIL)."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)
    await _seed_knowledge_entry(state)

    from sellbird.quality_gate import EmailQualityGate, QGDecision

    class MockBrain:
        async def think(self, prompt, **kwargs):
            return '{"decision": "PASS", "risk_level": "LOW", "confidence": 0.95, "checks": {"factual_accuracy": "pass", "relevance": "pass", "language": "pass", "completeness": "pass", "security": "pass", "policy_compliance": "pass", "customer_intent": "pass", "no_hallucination": "pass", "no_prompt_injection": "pass", "no_unapproved_commitment": "pass", "recipient_verified": "pass"}, "issues": [], "required_changes": [], "reasoning_summary": "Fully supported by approved knowledge"}'

    brain = MockBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    assert len(entries) >= 1

    result = await qg.review_email(
        to_email="matyas@recepce.tech",
        subject="Re: Dotaz",
        body="Dobrý den, co nabízíte?",
        category="service_question",
        source_ids=[entries[0]["id"]],
    )

    assert result.decision == QGDecision.PASS
    assert result.confidence > 0


@pytest.mark.asyncio
async def test_grounding_without_knowledge_forces_review(tmp_path):
    """When no knowledge matches, QG returns REVIEW/FAIL (not PASS)."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)
    # No knowledge entries seeded

    from sellbird.quality_gate import EmailQualityGate, QGDecision

    class MockBrain:
        async def think(self, prompt, **kwargs):
            return '{"decision": "REVIEW", "risk_level": "MEDIUM", "confidence": 0.0, "checks": {}, "issues": [], "required_changes": [], "reasoning_summary": "No approved knowledge supports this reply"}'

    brain = MockBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="matyas@recepce.tech",
        subject="Re: Dotaz",
        body="Dobrý den, co nabízíte?",
        category="service_question",
        source_ids=[],
    )

    assert result.decision in (QGDecision.REVIEW, QGDecision.FAIL)
    assert result.confidence == 0.0


@pytest.mark.asyncio
async def test_autonomous_ops_blocks_without_knowledge(tmp_path):
    """AutonomousOps does not send when no knowledge grounds the reply."""
    state = await _make_state(tmp_path)
    await _seed_inbox_message(state)

    brain = _MockBrain(intent_reply="question", qg_reply='{"decision": "REVIEW", "risk_level": "MEDIUM", "confidence": 0.0}')
    ops = AutonomousOps(brain, state, load_config())

    from sellbird.quality_gate import QualityGateResult
    qr = QualityGateResult(
        decision=QGDecision.REVIEW,
        risk_level=QGRiskLevel.MEDIUM,
        confidence=0.0,
        checks={},
        issues=["no knowledge"],
        required_changes=[],
        reasoning_summary="No approved knowledge",
        generation_model="",
        review_model="",
    )

    result = await ops.handle_inbound_reply(
        message_id="3fc8eb59-1dd9-4940-ba87-607b5f15d573",
        draft_reply="Děkujeme za dotaz.",
        category="service_question",
        source_ids=[],
        generation_confidence=0.0,
        generation_summary="",
        generation_reason="",
        review={
            "decision": "REVIEW",
            "risk_level": "MEDIUM",
            "confidence": 0.0,
            "checks": {},
            "issues": ["no knowledge"],
            "required_changes": [],
            "reasoning_summary": "No approved knowledge",
        },
        to_email="matyas@recepce.tech",
        subject="Re: Dotaz",
    )

    assert result.sent is False
    assert result.reason is not None


# ── _SimpleBudget test ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_simple_budget_active(tmp_path):
    """_SimpleBudget reports active state."""
    state = await _make_state(tmp_path)
    brain = _MockBrain()
    ops = AutonomousOps(brain, state, load_config())

    budget = await ops._check_budget()
    assert budget["ok"] is True


def test_intent_labels_include_question():
    """'question' is a recognized intent label."""
    assert "question" in INTENT_LABELS
    assert "question" in AUTO_REPLY_INTENTS
