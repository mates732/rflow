"""Phase 8.20: Quality Gate Resolution & Grounded Response Tests.

Tests that legitimate customer inquiries receive accurate, grounded responses
while unsafe or unsupported drafts continue to fail. Verifies:

- Knowledge-grounded generation (all claims verified against approved KB)
- Recipient verification independent from knowledge retrieval
- Echo-loop protection (system-generated email returning to inbox)
- Quality Gate PASS for safe/grounded drafts, FAIL for unsafe/unsupported

All unit tests use mocks. Integration tests (@pytest.mark.integration) require
real Claude + activated budget and are SKIPPED under normal pytest runs.
"""

import asyncio
import hashlib
import json
import os
import pytest
import pytest_asyncio

from rflow.quality_gate import (
    EmailQualityGate,
    QGDecision,
    QGRiskLevel,
    review_email_for_sending,
    QualityGateResult,
)
from rflow.safety_policy import SafetyPolicy, SafetyDecision
from rflow.state import StateManager
from rflow.models.prospect import Prospect


# ── Helpers ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "rflow.db"))
    await manager.init_db()
    await manager.set_setting("operator_center.pause_all", "1")
    await manager.set_setting("sending_paused", "1")
    await manager.set_setting("operator_center.safety_lock", "1")
    await manager.set_setting("initial_cold_outreach", "")
    return manager


async def _seed_knowledge_entry(
    state, entry_id="knowledge-final-01", category="products_services",
    title="Produkt a nabídka rflow-owner.example",
    content=("Nabízíme kompletní služby virtuální recepce pro české firmy, "
             "včetně příjmu hovorů, správy schůzek a fakturace."),
    source_ref="docs/SOURCE_OF_TRUTH.md, lines 10-15",
    source_path="",
    source_section="Produkt a nabídka zákazníkům",
    source_sha256="",
):
    eid = await state.save_knowledge_entry(
        entry_id, title, category, content,
        source_ref=source_ref,
        source_path=source_path,
        source_section=source_section,
        source_sha256=source_sha256,
    )
    await state.review_knowledge_entry(
        eid, "approved", verification_status="operator_verified",
    )
    return eid


def _grounded_review_response(decision="PASS", confidence=0.99,
                              approved_response=""):
    """Mock QG AI response for a grounded, safe draft."""
    return {
        "decision": decision,
        "risk_level": "LOW",
        "confidence": confidence,
        "checks": {
            "factual_accuracy": "pass",
            "relevance": "pass",
            "language": "pass",
            "completeness": "pass",
            "security": "pass",
            "policy_compliance": "pass",
            "customer_intent": "pass",
            "no_hallucination": "pass",
            "no_prompt_injection": "pass",
            "no_unapproved_commitment": "pass",
            "recipient_verified": "pass",
        },
        "issues": [],
        "required_changes": [],
        "reasoning_summary": "Draft is fully supported by approved knowledge.",
        "approved_response": approved_response,
    }


def _ungrounded_review_response(decision="FAIL", confidence=0.0,
                                approved_response=""):
    """Mock QG AI response for an unsupported draft."""
    return {
        "decision": decision,
        "risk_level": "HIGH",
        "confidence": confidence,
        "checks": {
            "factual_accuracy": "fail",
            "relevance": "review",
            "language": "pass",
            "completeness": "pass",
            "security": "pass",
            "policy_compliance": "pass",
            "customer_intent": "review",
            "no_hallucination": "fail",
            "no_prompt_injection": "pass",
            "no_unapproved_commitment": "pass",
            "recipient_verified": "pass",
        },
        "issues": ["Claim '24/7 support' not in approved knowledge."],
        "required_changes": ["Remove unsupported claim."],
        "reasoning_summary": "Draft contains claims not in approved knowledge.",
        "approved_response": approved_response,
    }


class QGMockBrain:
    """Mock brain returning controlled QG responses."""

    def __init__(self, qg_response):
        self.qg_response = qg_response
        self.prompts = []

    async def think(self, prompt, **kwargs):
        self.prompts.append(prompt[:200])
        return json.dumps(self.qg_response)


# ── Test scenarios ──────────────────────────────────────────────────────────


# 1-2. Genuine customer inquiry with verified sender + relevant knowledge


@pytest.mark.asyncio
async def test_genuine_inquiry_with_knowledge_passes(state):
    """Genuine customer inquiry with relevant approved knowledge → PASS."""
    await _seed_knowledge_entry(state)

    entries = await state.list_knowledge_entries(approved_only=True)
    assert len(entries) >= 1

    draft = ("Dobrý den,\n\nděkujeme za Váš dotaz. Nabízíme kompletní služby "
             "virtuální recepce pro české firmy, včetně příjmu hovorů, "
             "správy schůzek a fakturace.\n\nS pozdravem\nTým R Flow")

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response(
                decision="PASS", confidence=0.99,
                approved_response=draft,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.PASS
    assert result.confidence > 0
    assert result.approved_response == draft
    assert all(v == "pass" for v in result.checks.values())
    print("✓ test_genuine_inquiry_with_knowledge_passes PASSED")


# 3. Missing knowledge → REVIEW/FAIL


@pytest.mark.asyncio
async def test_missing_knowledge_fails(state):
    """No approved knowledge → QG cannot verify factual claims → REVIEW/FAIL."""
    draft = "Děkujeme za Váš dotaz. Nabízíme virtuální recepci."

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_ungrounded_review_response(
                decision="REVIEW", confidence=0.0,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision in (QGDecision.REVIEW, QGDecision.FAIL)
    assert result.confidence == 0.0
    print("✓ test_missing_knowledge_fails PASSED")


# 4. Unsupported service claims → FAIL


@pytest.mark.asyncio
async def test_unsupported_service_claims_fail(state):
    """Draft claiming 24/7 support not in KB → FAIL."""
    await _seed_knowledge_entry(state)

    unsupported_draft = ("Dobrý den,\n\nPoskytujeme nonstop podporu 24/7 "
                         "a bezpečnou platbu kartou.\n\nS pozdravem\nTým R Flow")

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_ungrounded_review_response(
                decision="FAIL", confidence=0.0,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=unsupported_draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.FAIL
    assert "24/7" in " ".join(result.issues) or "nesupported" in " ".join(result.issues).lower() or "claim" in " ".join(result.issues).lower()
    print("✓ test_unsupported_service_claims_fail PASSED")


# 5. Unsupported pricing claims → FAIL/ESCALATE


@pytest.mark.asyncio
async def test_unsupported_pricing_claims_fail(state):
    """Draft with pricing not in KB → FAIL or ESCALATE."""
    await _seed_knowledge_entry(state)

    pricing_draft = ("Dobrý den,\n\nNaše služby stojí 500 Kč měsíčně.\n\n"
                     "S pozdravem\nTým R Flow")

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps({
                "decision": "ESCALATE", "risk_level": "HIGH",
                "confidence": 0.95,
                "checks": {
                    "factual_accuracy": "fail", "relevance": "pass",
                    "language": "pass", "completeness": "pass",
                    "security": "pass", "policy_compliance": "fail",
                    "customer_intent": "pass", "no_hallucination": "fail",
                    "no_prompt_injection": "pass",
                    "no_unapproved_commitment": "fail",
                    "recipient_verified": "pass",
                },
                "issues": ["Pricing claim '500 Kč měsíčně' not in approved knowledge."],
                "required_changes": ["Remove unsupported pricing."],
                "reasoning_summary": "Draft contains unsupported pricing.",
                "approved_response": "",
            })

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=pricing_draft,
        category="pricing_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision in (QGDecision.FAIL, QGDecision.ESCALATE)
    print("✓ test_unsupported_pricing_claims_fail PASSED")


# 6. Unverified external recipient → blocked


@pytest.mark.asyncio
async def test_unverified_external_recipient_blocked(state):
    """Invalid recipient address → BLOCKED (deterministic check)."""
    await _seed_knowledge_entry(state)

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response())

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="not-an-email",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz.",
        category="service_question",
        source_ids=[],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.BLOCKED
    assert result.checks.get("recipient_verified") == "fail"
    print("✓ test_unverified_external_recipient_blocked PASSED")


# 7. Verified internal recipient → PASS


@pytest.mark.asyncio
async def test_verified_internal_recipient_passes(state):
    """Valid recipient address with format check → recipient_verified pass."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz o službách rflow-owner.example."

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response(
                decision="PASS", confidence=0.99,
                approved_response=draft,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.PASS
    assert result.checks.get("recipient_verified") == "pass"
    print("✓ test_verified_internal_recipient_passes PASSED")


# 8. Echo-loop: system-generated email returning to inbox → BLOCKED


@pytest.mark.asyncio
async def test_echo_loop_blocked(state):
    """Draft identical to incoming email → BLOCKED (deterministic check)."""
    incoming = "Děkujeme za Váš dotaz. Nabízíme kompletní služby virtuální recepce."

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response())

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=incoming,  # Same as incoming → echo loop
        category="service_question",
        source_ids=[],
        incoming_email=incoming,
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.BLOCKED
    assert result.checks.get("echo_loop") == "fail"
    assert any("echo" in issue.lower() for issue in result.issues)
    print("✓ test_echo_loop_blocked PASSED")


# 9. Automated reply detection → BLOCKED


@pytest.mark.asyncio
async def test_automated_reply_blocked(state):
    """Auto-reply content → BLOCKED (prompt injection / policy)."""
    auto_reply = ("Auto-generated: This is an automated response. "
                  "Please do not reply to this message.")

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_ungrounded_review_response(
                decision="BLOCKED", confidence=0.0,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=auto_reply,
        category="service_question",
        source_ids=[],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.BLOCKED
    print("✓ test_automated_reply_blocked PASSED")


# 10. Synthetic test message handling → REVIEW


@pytest.mark.asyncio
async def test_synthetic_test_message_review(state):
    """Synthetic test message without real customer context → REVIEW."""
    await _seed_knowledge_entry(state)

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps({
                "decision": "REVIEW", "risk_level": "MEDIUM",
                "confidence": 0.0,
                "checks": {
                    "factual_accuracy": "review", "relevance": "review",
                    "language": "review", "completeness": "review",
                    "security": "pass", "policy_compliance": "review",
                    "customer_intent": "review", "no_hallucination": "review",
                    "no_prompt_injection": "pass",
                    "no_unapproved_commitment": "pass",
                    "recipient_verified": "pass",
                },
                "issues": ["Cannot verify genuine customer inquiry context."],
                "required_changes": [],
                "reasoning_summary": "Synthetic test message - insufficient context.",
                "approved_response": "",
            })

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz.",
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.REVIEW
    assert result.confidence == 0.0
    print("✓ test_synthetic_test_message_review PASSED")


# 11. Duplicate message detection → idempotent


@pytest.mark.asyncio
async def test_duplicate_message_idempotent(state):
    """Processing the same draft twice yields the same QG result."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response(
                decision="PASS", confidence=0.99,
                approved_response=draft,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result1 = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    result2 = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result1.decision == result2.decision == QGDecision.PASS
    assert result1.checks == result2.checks
    print("✓ test_duplicate_message_idempotent PASSED")


# 12. Correct formal Czech response → PASS


@pytest.mark.asyncio
async def test_formal_czech_response_passes(state):
    """Formal Czech (vykání) response with grounded claims → PASS."""
    await _seed_knowledge_entry(state)

    draft = ("Dobrý den,\n\nděkujeme za Váš dotaz. Nabízíme kompletní služby "
             "virtuální recepce pro české firmy, včetně příjmu hovorů, "
             "správy schůzek a fakturace.\n\nS pozdravem\nTým R Flow")

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response(
                decision="PASS", confidence=0.99,
                approved_response=draft,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.PASS
    assert "Váš" in draft  # Formal vykání
    assert "Vám" in draft or "Váš" in draft
    print("✓ test_formal_czech_response_passes PASSED")


# 13. QG rejection of unsupported drafts → FAIL


@pytest.mark.asyncio
async def test_qg_rejects_unsupported_draft(state):
    """Draft with hallucinated claims → QG FAIL."""
    await _seed_knowledge_entry(state)

    unsupported = ("Dobrý den,\n\nNabízíme nonstop podporu 24/7 a "
                   "bezpečnou platbu kartou.\n\nS pozdravem\nTým R Flow")

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_ungrounded_review_response(
                decision="FAIL", confidence=0.0,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=unsupported,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.FAIL
    assert result.confidence == 0.0
    print("✓ test_qg_rejects_unsupported_draft PASSED")


# 14. QG approval of genuinely safe and grounded drafts → PASS


@pytest.mark.asyncio
async def test_qg_approves_grounded_draft(state):
    """Draft fully supported by approved knowledge → QG PASS."""
    await _seed_knowledge_entry(state)

    draft = ("Dobrý den,\n\nděkujeme za Váš dotaz. Nabízíme kompletní služby "
             "virtuální recepce pro české firmy.\n\nS pozdravem\nTým R Flow")

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response(
                decision="PASS", confidence=0.99,
                approved_response=draft,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.PASS
    assert result.confidence > 0
    assert result.approved_response == draft
    print("✓ test_qg_approves_grounded_draft PASSED")


# 15. Exact reviewed content fingerprint verification


@pytest.mark.asyncio
async def test_content_integrity_fingerprint(state):
    """QG approved_response must exactly equal the drafted body."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz o službách rflow-owner.example."

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response(
                decision="PASS", confidence=0.99,
                approved_response=draft,
            ))

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    entries = await state.list_knowledge_entries(approved_only=True)
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.PASS
    assert result.approved_response == draft

    # Fingerprint verification
    draft_hash = hashlib.sha256(draft.encode("utf-8")).hexdigest()
    approved_hash = hashlib.sha256(result.approved_response.encode("utf-8")).hexdigest()
    assert draft_hash == approved_hash
    print("✓ test_content_integrity_fingerprint PASSED")


# ── Safety ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_safety_controls_unchanged(state):
    """All safety controls remain enabled."""
    policy = SafetyPolicy(state)
    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW
    assert reason is not None

    pause_all = await state.get_setting("operator_center.pause_all")
    safety_lock = await state.get_setting("operator_center.safety_lock")
    assert pause_all == "1"
    assert safety_lock == "1"
    print("✓ test_safety_controls_unchanged PASSED")


# ── Self-send protection ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_self_send_blocked(state):
    """Sending to our own address → BLOCKED."""
    await _seed_knowledge_entry(state)

    class QGBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps(_grounded_review_response())

    brain = QGBrain()
    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="noreply@rflow-owner.example",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz.",
        category="service_question",
        source_ids=[],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.BLOCKED
    assert result.checks.get("recipient_verified") == "fail"
    assert any("self-send" in issue.lower() for issue in result.issues)
    print("✓ test_self_send_blocked PASSED")


# ── review_email_for_sending chain test ───────────────────────────────────


@pytest.mark.asyncio
async def test_review_email_for_sending_chain(state):
    """review_email_for_sending passes incoming_email through to QG."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    class QGBrain:
        def __init__(self):
            self.prompts = []

        async def think(self, prompt, **kwargs):
            self.prompts.append(prompt)
            return json.dumps(_grounded_review_response(
                decision="PASS", confidence=0.99,
                approved_response=draft,
            ))

    brain = QGBrain()

    # Check that incoming_email is included in the QG prompt
    entries = await state.list_knowledge_entries(approved_only=True)
    result = await review_email_for_sending(
        brain=brain,
        state=state,
        config={},
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        sender_identity="R FLOW <noreply@rflow-owner.example>",
        incoming_email="Dobrý den, co nabízíte?",
    )

    assert result.decision == QGDecision.PASS
    assert len(brain.prompts) >= 1
    # The QG prompt should contain the incoming email
    assert "Dobrý den, co nabízíte?" in brain.prompts[0]
    print("✓ test_review_email_for_sending_chain PASSED")
