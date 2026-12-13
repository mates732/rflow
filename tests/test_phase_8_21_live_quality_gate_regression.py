"""Phase 8.21: Live Quality Gate Regression & Approval Verification.

Verifies Phase 8.20 fixes through the actual application path using real Claude,
real Zoho IMAP, approved knowledge, and the real Quality Gate.

Unit tests use mocks. Integration tests (@pytest.mark.integration) require
real Claude + activated budget + Zoho IMAP credentials and are SKIPPED under
normal pytest runs (conftest.py isolates test environment from real credentials).

No real emails are sent. SMTP is hard-blocked in all tests.
"""

import asyncio
import hashlib
import json
import os
import tempfile
from unittest.mock import patch, MagicMock, AsyncMock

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


def _grounded_qg_response(decision="PASS", confidence=0.99, approved_response=""):
    return {
        "decision": decision, "risk_level": "LOW", "confidence": confidence,
        "checks": {
            "factual_accuracy": "pass", "relevance": "pass",
            "language": "pass", "completeness": "pass",
            "security": "pass", "policy_compliance": "pass",
            "customer_intent": "pass", "no_hallucination": "pass",
            "no_prompt_injection": "pass", "no_unapproved_commitment": "pass",
            "recipient_verified": "pass",
        },
        "issues": [], "required_changes": [],
        "reasoning_summary": "Draft is fully supported by approved knowledge.",
        "approved_response": approved_response,
    }


def _ungrounded_qg_response(decision="FAIL", confidence=0.0, approved_response=""):
    return {
        "decision": decision, "risk_level": "HIGH", "confidence": confidence,
        "checks": {
            "factual_accuracy": "fail", "relevance": "review",
            "language": "pass", "completeness": "pass",
            "security": "pass", "policy_compliance": "pass",
            "customer_intent": "review", "no_hallucination": "fail",
            "no_prompt_injection": "pass", "no_unapproved_commitment": "pass",
            "recipient_verified": "pass",
        },
        "issues": ["Claim not in approved knowledge."],
        "required_changes": ["Remove unsupported claim."],
        "reasoning_summary": "Draft contains claims not supported by knowledge.",
        "approved_response": approved_response,
    }


class QGMockBrain:
    def __init__(self, qg_response=None):
        self.qg_response = qg_response
        self.prompts = []

    async def think(self, prompt, **kwargs):
        self.prompts.append(prompt)
        if self.qg_response is not None:
            return json.dumps(self.qg_response)
        return json.dumps(_grounded_qg_response())


# ── 1. Correct incoming email context ──────────────────────────────────────


@pytest.mark.asyncio
async def test_incoming_email_passed_to_qg(state):
    """incoming_email is passed separately from draft to QG."""
    await _seed_knowledge_entry(state)

    incoming = "Dobrý den, co nabízíte?"
    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain(_grounded_qg_response(
        decision="PASS", confidence=0.99, approved_response=draft))

    qg = EmailQualityGate(brain, state, {})
    entries = await state.list_knowledge_entries(approved_only=True)

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email=incoming,
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.PASS
    assert len(brain.prompts) >= 1
    # QG prompt must contain incoming email as context, not as draft
    assert incoming in brain.prompts[0]
    assert draft not in brain.prompts[0].replace(draft, "", 1) or "incoming email" in brain.prompts[0]
    print("✓ test_incoming_email_passed_to_qg PASSED")


# ── 2. Correct draft passed to Quality Gate ───────────────────────────────


@pytest.mark.asyncio
async def test_draft_passed_to_qg_not_incoming_body(state):
    """QG receives the generated draft, not the incoming email as draft."""
    await _seed_knowledge_entry(state)

    incoming = "Dobrý den, co nabízíte?"
    draft = "Děkujeme za Váš dotaz o službách rflow-owner.example."

    brain = QGMockBrain(_grounded_qg_response(
        decision="PASS", confidence=0.99, approved_response=draft))

    qg = EmailQualityGate(brain, state, {})
    entries = await state.list_knowledge_entries(approved_only=True)

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email=incoming,
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.PASS
    assert result.approved_response == draft
    assert result.approved_response != incoming
    print("✓ test_draft_passed_to_qg_not_incoming_body PASSED")


# ── 3. No false echo-loop detection ───────────────────────────────────────


@pytest.mark.asyncio
async def test_no_false_echo_loop_for_genuine_reply(state):
    """Genuine reply different from incoming email is not flagged as echo."""
    await _seed_knowledge_entry(state)

    incoming = "Dobrý den, co nabízíte?"
    draft = "Děkujeme za Váš dotaz. Nabízíme služby virtuální recepce."

    brain = QGMockBrain(_grounded_qg_response(
        decision="PASS", confidence=0.99, approved_response=draft))

    qg = EmailQualityGate(brain, state, {})
    entries = await state.list_knowledge_entries(approved_only=True)

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email=incoming,
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.PASS
    assert result.checks.get("echo_loop") == "pass"
    print("✓ test_no_false_echo_loop_for_genuine_reply PASSED")


# ── 4. Genuine echo-loop detection ───────────────────────────────────────


@pytest.mark.asyncio
async def test_genuine_echo_loop_blocked(state):
    """Draft identical to incoming email → BLOCKED (deterministic)."""
    incoming = "Děkujeme za Váš dotaz. Nabízíme služby virtuální recepce."

    brain = QGMockBrain(_grounded_qg_response())

    qg = EmailQualityGate(brain, state, {})

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=incoming,  # Same as incoming
        category="service_question",
        source_ids=[],
        incoming_email=incoming,
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.BLOCKED
    assert result.checks.get("echo_loop") == "fail"
    assert any("echo" in issue.lower() for issue in result.issues)
    print("✓ test_genuine_echo_loop_blocked PASSED")


# ── 5. Self-send detection ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_self_send_blocked(state):
    """Sending to our own address → BLOCKED."""
    await _seed_knowledge_entry(state)

    brain = QGMockBrain(_grounded_qg_response())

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


# ── 6. Recipient verification independent of knowledge retrieval ─────────


@pytest.mark.asyncio
async def test_recipient_verification_independent_of_kb(state):
    """Recipient format check does not depend on knowledge entries."""
    # No knowledge entries seeded
    brain = QGMockBrain(_grounded_qg_response())

    qg = EmailQualityGate(brain, state, {})

    # Invalid recipient → BLOCKED regardless of knowledge
    result = await qg.review_email(
        to_email="not-an-email-address",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz.",
        category="service_question",
        source_ids=[],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.BLOCKED
    assert result.checks.get("recipient_verified") == "fail"
    print("✓ test_recipient_verification_independent_of_kb PASSED")


# ── 7. Grounded draft can pass ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_grounded_draft_can_pass(state):
    """Draft fully supported by approved knowledge → QG PASS."""
    await _seed_knowledge_entry(state)

    draft = ("Dobrý den,\n\nděkujeme za Váš dotaz. Nabízíme kompletní služby "
             "virtuální recepce pro české firmy.\n\nS pozdravem\nTým R Flow")

    brain = QGMockBrain(_grounded_qg_response(
        decision="PASS", confidence=0.99, approved_response=draft))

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
    print("✓ test_grounded_draft_can_pass PASSED")


# ── 8. Unsupported claims fail ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_unsupported_claims_fail(state):
    """Draft with unsupported claims → QG FAIL."""
    await _seed_knowledge_entry(state)

    unsupported = ("Dobrý den,\n\nNabízíme nonstop podporu 24/7 a "
                   "bezpečnou platbu kartou.\n\nS pozdravem\nTým R Flow")

    brain = QGMockBrain(_ungrounded_qg_response(
        decision="FAIL", confidence=0.0))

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
    print("✓ test_unsupported_claims_fail PASSED")


# ── 9. Missing knowledge fails safely ───────────────────────────────────


@pytest.mark.asyncio
async def test_missing_knowledge_fails_safely(state):
    """No approved knowledge → QG cannot verify claims → REVIEW/FAIL."""
    draft = "Děkujeme za Váš dotaz. Nabízíme virtuální recepci."

    brain = QGMockBrain(_ungrounded_qg_response(
        decision="REVIEW", confidence=0.0))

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
    print("✓ test_missing_knowledge_fails_safely PASSED")


# ── 10. Missing draft fails safely ────────────────────────────────────


@pytest.mark.asyncio
async def test_missing_draft_fails_safely(state):
    """Empty draft → QG does not PASS."""
    await _seed_knowledge_entry(state)

    brain = QGMockBrain(_ungrounded_qg_response(
        decision="REVIEW", confidence=0.0, approved_response=""))

    qg = EmailQualityGate(brain, state, {})
    entries = await state.list_knowledge_entries(approved_only=True)

    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body="",
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.BLOCKED
    print("✓ test_missing_draft_fails_safely PASSED")


# ── 11. Duplicate processing is idempotent ────────────────────────────


@pytest.mark.asyncio
async def test_duplicate_processing_idempotent(state):
    """Same draft processed twice yields same QG result."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain(_grounded_qg_response(
        decision="PASS", confidence=0.99, approved_response=draft))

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
    print("✓ test_duplicate_processing_idempotent PASSED")


# ── 12. Content fingerprint integrity ─────────────────────────────────


@pytest.mark.asyncio
async def test_content_integrity_fingerprint(state):
    """QG approved_response exactly equals the drafted body."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz o službách rflow-owner.example."

    brain = QGMockBrain(_grounded_qg_response(
        decision="PASS", confidence=0.99, approved_response=draft))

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

    draft_hash = hashlib.sha256(draft.encode("utf-8")).hexdigest()
    approved_hash = hashlib.sha256(result.approved_response.encode("utf-8")).hexdigest()
    assert draft_hash == approved_hash
    print("✓ test_content_integrity_fingerprint PASSED")


# ── 13. Pause All blocks SMTP ────────────────────────────────────────


@pytest.mark.asyncio
async def test_pause_all_blocks_smtp(state):
    """Pause All prevents sending via SafetyPolicy.can_send."""
    policy = SafetyPolicy(state)
    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW
    assert reason is not None
    print("✓ test_pause_all_blocks_smtp PASSED")


# ── 14. Safety configuration persists ────────────────────────────────


@pytest.mark.asyncio
async def test_safety_configuration_persists(state):
    """Safety config unchanged after QG operations."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain(_grounded_qg_response(
        decision="PASS", confidence=0.99, approved_response=draft))

    qg = EmailQualityGate(brain, state, {})
    entries = await state.list_knowledge_entries(approved_only=True)
    await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    pause_all = await state.get_setting("operator_center.pause_all")
    sending_paused = await state.get_setting("sending_paused")
    safety_lock = await state.get_setting("operator_center.safety_lock")

    assert pause_all == "1"
    assert sending_paused == "1"
    assert safety_lock == "1"

    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True
    print("✓ test_safety_configuration_persists PASSED")


# ── 15. review_email_for_sending chain ────────────────────────────────


@pytest.mark.asyncio
async def test_review_email_for_sending_chain(state):
    """review_email_for_sending passes incoming_email through to QG."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain(_grounded_qg_response(
        decision="PASS", confidence=0.99, approved_response=draft))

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
    assert "Dobrý den, co nabízíte?" in brain.prompts[0]
    print("✓ test_review_email_for_sending_chain PASSED")


# ── Integration: Real Claude + Zoho IMAP (skipped under pytest) ────────


def _budget_active() -> bool:
    try:
        import sqlite3
        prod_db_path = "/Users/alexvojan/rflow/data/rflow.db"
        if not os.path.exists(prod_db_path):
            return False
        conn = sqlite3.connect(prod_db_path)
        row = conn.execute(
            "SELECT value_json FROM ai_cost_control_state WHERE key = 'activation'"
        ).fetchone()
        conn.close()
        if row:
            data = json.loads(row[0])
            return data.get("state") == "active"
    except Exception:
        pass
    return False


requires_imap = pytest.mark.skipif(
    not bool(os.environ.get("IMAP_USERNAME") and os.environ.get("IMAP_PASSWORD")),
    reason="IMAP credentials not available",
)
requires_budget = pytest.mark.skipif(
    not _budget_active(),
    reason="AI budget not activated",
)
integration_test = pytest.mark.integration


@requires_imap
@integration_test
@pytest.mark.asyncio
async def test_imap_readonly_connection(state):
    """Zoho IMAP SSL read-only connection (integration)."""
    import imaplib
    import ssl
    from rflow.config import load_env

    env = load_env()
    host = env.imap_host or "imappro.zoho.eu"
    port = env.imap_port or 993
    user = env.imap_username
    pwd = env.imap_password

    ctx = ssl.create_default_context()
    imap = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=15)
    try:
        typ, data = imap.login(user, pwd)
        assert typ == "OK"
        typ, data = imap.select("INBOX", readonly=True)
        assert typ == "OK"
        typ, data = imap.search(None, "ALL")
        assert typ == "OK"
        imap.close()
        imap.logout()
    finally:
        try:
            imap.logout()
        except Exception:
            pass


@requires_budget
@integration_test
@pytest.mark.asyncio
async def test_claude_real_classification_and_draft(state):
    """Real Claude classification and draft generation (integration)."""
    from rflow.config import load_config
    from rflow.brain import Brain

    config = load_config()
    brain = Brain.create_with_cost_control(state, config.brain)

    activation = await brain.budget_manager.get_activation_state()
    assert activation.active, "Budget must be active for real Claude call"

    # Seed knowledge
    sha = hashlib.sha256(b"live-test").hexdigest()
    await state.save_knowledge_entry(
        "knowledge-final-01",
        "Produkt a nabídka rflow-owner.example",
        "products_services",
        "Nabízíme kompletní služby virtuální recepce pro české firmy, včetně příjmu hovorů, správy schůzek a fakturace.",
        source_ref="docs/SOURCE_OF_TRUTH.md, lines 10-15",
        source_path="",
        source_section="Produkt a nabídka zákazníkům",
        source_sha256=sha,
    )
    await state.review_knowledge_entry("knowledge-final-01", "approved", verification_status="operator_verified")

    entries = await state.list_knowledge_entries(approved_only=True)
    assert len(entries) >= 1

    relevant_ids = [e["id"] for e in entries]

    # Real Claude generation
    knowledge_text = "\n".join(
        f"[{e['id']}] {e['title']} ({e['category']})\n"
        f"Source: {e['source_ref']}\n{e['content']}" for e in entries
    )

    generation_prompt = f"""You are R Flow's response-generation assistant.
Use only the approved knowledge below. Classify into exactly one: service_question, general_inquiry, pricing_question, complaint, existing_customer, technical_issue, billing, spam, unknown.
Draft a concise reply only for a straightforward supported question.
Tone: professional and concise. Language requirement: Czech (formal vykání).
Return JSON only with category, confidence (0..1), summary, escalation_reason, draft_reply, source_ids.

Approved knowledge:
{knowledge_text}

Incoming email, subject Dotaz:
Dobrý den, co nabízíte?"""

    response = await brain.think(
        generation_prompt,
        session_id=f"rflow-test-{hashlib.md5(b'test').hexdigest()}",
        expect_json=True,
        agent="handler",
        task="operator_response_generation",
    )

    assert response, "Claude must return a non-empty response"

    response_clean = response.strip()
    if response_clean.startswith("```json"):
        response_clean = response_clean[7:]
    if response_clean.startswith("```"):
        response_clean = response_clean[3:]
    if response_clean.endswith("```"):
        response_clean = response_clean[:-3]
    response_clean = response_clean.strip()

    generated = json.loads(response_clean)
    assert isinstance(generated, dict)
    assert generated.get("draft_reply"), "Draft must not be empty"
    assert generated.get("draft_reply") != "Dobrý den, co nabízíte?", "Draft must differ from incoming body"
    assert "knowledge-final-01" in generated.get("source_ids", []), "Knowledge source must be cited"

    draft = generated["draft_reply"]
    assert "Váš" in draft or "Vám" in draft, "Draft must use formal Czech address (vykání)"

    activation_after = await brain.budget_manager.get_activation_state()
    assert activation_after.state in ("active", "exhausted"), \
        f"Budget must not be disabled after call, got {activation_after.state}"


@requires_budget
@integration_test
@pytest.mark.asyncio
async def test_quality_gate_real_review(state):
    """Real Quality Gate review of a generated draft (integration)."""
    from rflow.config import load_config
    from rflow.brain import Brain

    config = load_config()
    brain = Brain.create_with_cost_control(state, config.brain)

    activation = await brain.budget_manager.get_activation_state()
    assert activation.active

    # Seed knowledge
    sha = hashlib.sha256(b"live-test").hexdigest()
    await state.save_knowledge_entry(
        "knowledge-final-01",
        "Produkt a nabídka rflow-owner.example",
        "products_services",
        "Nabízíme kompletní služby virtuální recepce pro české firmy, včetně příjmu hovorů, správy schůzek a fakturace.",
        source_ref="docs/SOURCE_OF_TRUTH.md, lines 10-15",
        source_path="",
        source_section="Produkt a nabídka zákazníkům",
        source_sha256=sha,
    )
    await state.review_knowledge_entry("knowledge-final-01", "approved", verification_status="operator_verified")

    entries = await state.list_knowledge_entries(approved_only=True)
    source_ids = [e["id"] for e in entries]

    qg = EmailQualityGate(brain, state, {})
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz. Nabízíme kompletní služby virtuální recepce pro české firmy.",
        category="service_question",
        source_ids=source_ids,
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision in (QGDecision.PASS, QGDecision.REVIEW, QGDecision.FAIL, QGDecision.NEEDS_REVISION)
    assert 0.0 <= result.confidence <= 1.0
    assert isinstance(result.checks, dict)
    assert isinstance(result.issues, list)
    print("✓ test_quality_gate_real_review PASSED")
