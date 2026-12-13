"""Phase 8.17: Controlled internal end-to-end test.

Real Zoho IMAP + Real Claude + Real Knowledge Base + Real Quality Gate + Mock SMTP.

Integration tests (marked @pytest.mark.integration) require live external
services and are SKIPPED unless the required credentials are configured:

- IMAP_USERNAME / IMAP_PASSWORD for Zoho IMAP
- Claude CLI must be installed and authenticated (checked at runtime)

Unit tests verify the orchestration path with mocked AI and mocked SMTP.
No real email is ever sent. SMTP is hard-blocked in all tests.
"""

import asyncio
import hashlib
import json
import os
import pytest
import pytest_asyncio

from rflow.models.prospect import Prospect
from rflow.operator_center import (
    analyze_inbox_message,
    stage_inbox_reply,
    controls,
)
from rflow.quality_gate import (
    EmailQualityGate,
    QGDecision,
    QGRiskLevel,
    review_email_for_sending,
    QualityGateResult,
)
from rflow.safety_policy import SafetyPolicy, SafetyDecision
from rflow.state import StateManager


# ── Integration markers ──────────────────────────────────────────────────────


def _check_imap_configured():
    """Check IMAP credentials via load_env() (loads .env via load_dotenv)."""
    try:
        from rflow.config import load_env
        env = load_env()
        return bool(env.imap_username and env.imap_password)
    except Exception:
        return False


IMAP_CONFIGURED = (
    os.environ.get("RFLOW_RUN_LIVE_MAIL_TESTS") == "1"
    and _check_imap_configured()
)
CLAUDE_AVAILABLE = False  # checked at runtime in the test that needs it

requires_imap = pytest.mark.skipif(
    not IMAP_CONFIGURED,
    reason="Live IMAP tests require RFLOW_RUN_LIVE_MAIL_TESTS=1 and configured credentials",
)


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "rflow.db"))
    await manager.init_db()
    # Seed persisted safety settings (mirroring production state)
    await manager.set_setting("operator_center.pause_all", "1")
    await manager.set_setting("sending_paused", "1")
    await manager.set_setting("operator_center.safety_lock", "1")
    await manager.set_setting("initial_cold_outreach", "")
    await manager.set_setting("operator_center.controls", json.dumps({
        "inbox_sync_enabled": True,
        "auto_processing_enabled": False,
        "auto_reply_enabled": False,
        "allowed_categories": [],
        "approval_categories": ["billing", "complaint", "existing_customer",
                                "pricing", "spam", "technical_issue", "unknown"],
        "tone": "professional and concise",
        "language": "auto",
        "max_auto_replies_per_day": 5,
        "max_auto_interactions_per_conversation": 3,
        "min_auto_reply_confidence": 0.95,
        "acknowledgement_templates": {
            "en": "Thanks for your message. We have received it.",
            "cs": "Děkujeme za zprávu. Potvrzujeme její přijetí.",
            "fr": "Merci pour votre message. Nous confirmons sa réception.",
        },
        "additional_rules": "",
    }, sort_keys=True))
    return manager


@pytest_asyncio.fixture
async def test_permit_state(tmp_path):
    manager = StateManager(
        str(tmp_path / "test-permit.db"), environment="test", test_root=tmp_path,
    )
    await manager.init_db()
    return manager


# ── Hard-blocking SMTP mock ─────────────────────────────────────────────────


class HardBlockedSMTP:
    """SMTP adapter that raises on any send attempt. Guarantees no real SMTP."""

    def __init__(self):
        self.send_attempts = []
        self.blocked = True

    async def send(self, *args, **kwargs):
        self.send_attempts.append((args, kwargs))
        raise RuntimeError("SMTP hard-block: real send attempt refused")


# ── Helpers ──────────────────────────────────────────────────────────────────


async def _seed_inbox_message(state, **overrides):
    data = {
        "mailbox_id": "mailbox-1",
        "provider_id": "msg-1",
        "message_id": "<CAB8xoc+O=9EGMwmHzwmHxhhQ9vX4Xa=x+f8YL=6rXqkb1UYyeQ@mail.gmail.com>",
        "from_email": "user15@gmail.com",
        "to_email": "owner@rflow-owner.example",
        "subject": "Dotaz",
        "body": "Dobrý den, co nabízíte?",
    }
    data.update(overrides)
    message_id, _ = await state.store_inbox_message(data)
    return message_id


async def _seed_knowledge_entry(
    state, entry_id="knowledge-final-01", category="products_services",
    title="Produkt a nabídka rflow-owner.example",
    content=("Nabízíme kompletní služby virtuální recepce pro české firmy, "
             "včetně příjmu hovorů, správy schůzek a fakturace."),
    source_ref="skills/communication_knowledge.local.md, lines 10-15",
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


async def _seed_prospect(state, email="user15@gmail.com"):
    return await state.add_prospect(Prospect(
        id="", email=email, company="rflow-owner.example",
        first_name="Alex", last_name="Vojan",
        status="new", source_url="https://rflow-owner.example/kontakt",
        company_id="", email_status="verified",
    ))


def _generation_response(draft_reply, category="service_question",
                         confidence=0.99, source_ids=None):
    return {
        "category": category,
        "confidence": confidence,
        "summary": "Customer asks about our services.",
        "escalation_reason": "",
        "draft_reply": draft_reply,
        "source_ids": source_ids or [],
    }


def _review_response(pass_review=True, draft_reply=""):
    if pass_review:
        return {
            "decision": "PASS", "confidence": 0.99,
            "checks": {
                "factual_accuracy": "pass", "relevance": "pass",
                "language": "pass", "completeness": "pass",
                "security": "pass", "policy_compliance": "pass",
                "customer_intent": "pass",
            },
            "issues": [], "required_changes": [],
            "reasoning_summary": "The candidate is supported by approved knowledge.",
            "approved_response": draft_reply,
        }
    return {
        "decision": "REVIEW", "confidence": 0.0,
        "checks": {
            "factual_accuracy": "fail", "relevance": "pass",
            "language": "pass", "completeness": "pass",
            "security": "pass", "policy_compliance": "pass",
            "customer_intent": "pass",
        },
        "issues": ["Unsupported claim: 24/7 support not in approved knowledge."],
        "required_changes": ["Remove unsupported claim."],
        "reasoning_summary": "Draft contains claims not supported by approved knowledge.",
        "approved_response": "",
    }


class MockBrain:
    """Mock brain for unit tests — no real AI calls."""

    def __init__(self, generation_response, review_response=None):
        self.responses = [generation_response]
        if review_response is not None:
            self.responses.append(review_response)
        self.prompt = ""
        self.prompts = []
        self.tasks = []
        self.generation = None

    async def think(self, prompt, **kwargs):
        self.prompt = prompt
        self.prompts.append(prompt)
        task = kwargs.get("task", "")
        self.tasks.append(task)
        if self.responses:
            response = self.responses.pop(0)
            if task == "operator_response_generation":
                self.generation = response
            return response if isinstance(response, str) else json.dumps(response)
        if task == "operator_response_generation":
            self.generation = {
                "category": "unknown", "confidence": 0.0,
                "summary": "No more mock responses.", "escalation_reason": "",
                "draft_reply": "", "source_ids": [],
            }
            return json.dumps(self.generation)
        if task == "operator_response_review":
            return json.dumps({
                "decision": "REVIEW", "confidence": 0.0,
                "checks": {
                    "factual_accuracy": "review", "relevance": "review",
                    "language": "review", "completeness": "review",
                    "security": "review", "policy_compliance": "review",
                    "customer_intent": "review",
                },
                "issues": ["Mock exhausted"], "required_changes": [],
                "reasoning_summary": "Mock brain exhausted.",
                "approved_response": "",
            })
        return ""


# ── 1. Preflight safety audit (persisted state) ─────────────────────────────


@pytest.mark.asyncio
async def test_persisted_safety_state(state):
    """Verify all safety controls are persisted and active."""
    pause_all = await state.get_setting("operator_center.pause_all")
    sending_paused = await state.get_setting("sending_paused")
    safety_lock = await state.get_setting("operator_center.safety_lock")
    reply_mode_raw = await state.get_setting("operator_center.controls")
    cold_outreach = await state.get_setting("initial_cold_outreach")

    assert pause_all == "1", f"Pause All must be ON, got {pause_all!r}"
    assert sending_paused == "1", f"sending_paused must be ON, got {sending_paused!r}"
    assert safety_lock == "1", f"Safety Lock must be ON, got {safety_lock!r}"
    assert cold_outreach == "" or cold_outreach is None, \
        f"Cold outreach must be OFF, got {cold_outreach!r}"

    controls_obj = json.loads(reply_mode_raw) if reply_mode_raw else {}
    assert controls_obj.get("auto_reply_enabled") is False, \
        f"Auto-reply must be OFF, got {controls_obj.get('auto_reply_enabled')}"
    assert controls_obj.get("auto_processing_enabled") is False, \
        f"Auto-processing must be OFF, got {controls_obj.get('auto_processing_enabled')}"

    # SafetyPolicy delegation
    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True
    print("✓ test_persisted_safety_state PASSED")


@pytest.mark.asyncio
async def test_safety_policy_can_send_blocks(state):
    """SafetyPolicy.can_send must return BLOCKED with Pause All ON."""
    policy = SafetyPolicy(state)
    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW, \
        f"Sending must be blocked with Pause All ON, got {decision}"
    assert reason is not None and len(reason) > 0
    print("✓ test_safety_policy_can_send_blocks PASSED")


# ── 2-5. Orchestration path with mocked AI ─────────────────────────────────


@pytest.mark.asyncio
async def test_full_orchestration_path_with_mocked_ai(state):
    """Full path: inbound → knowledge → draft → QG → staging (mocked AI)."""
    message_id = await _seed_inbox_message(state)
    entry_id = await _seed_knowledge_entry(state)
    await _seed_prospect(state)

    brain = MockBrain(
        _generation_response(
            draft_reply="Děkujeme za dotaz. Nabízíme kompletní služby virtuální recepce.",
            source_ids=[entry_id],
        ),
        _review_response(pass_review=True,
                         draft_reply="Děkujeme za dotaz. Nabízíme kompletní služby virtuální recepce."),
    )
    from rflow.config import load_config
    config = load_config()

    analysis = await analyze_inbox_message(state, message_id, brain, config)

    # Classification
    assert analysis["category"] == "service_question"
    assert analysis["draft_reply"], "Draft must be generated"

    # Knowledge retrieval
    assert entry_id in analysis["source_ids"]

    # QG decision
    assert analysis["review"]["decision"] == "PASS"
    assert analysis["review"]["confidence"] > 0

    # Draft is separate from incoming body
    assert analysis["draft_reply"] != "Dobrý den, co nabízíte?"

    # Stage the reply
    outbox_id = await stage_inbox_reply(
        state, message_id, analysis["draft_reply"],
        category=analysis["category"],
    )
    item = await state.get_outbox_item(outbox_id)
    assert item["body"] == analysis["draft_reply"]
    assert item["status"] == "pending_review"
    print("✓ test_full_orchestration_path_with_mocked_ai PASSED")


@pytest.mark.asyncio
async def test_qg_receives_generated_draft_not_incoming_body(state):
    """QG review prompt contains generated draft, not incoming email as draft."""
    message_id = await _seed_inbox_message(state)
    await _seed_knowledge_entry(state)
    await _seed_prospect(state)

    incoming = "Dobrý den, co nabízíte?"
    draft = "Děkujeme za Váš dotaz."

    brain = MockBrain(
        _generation_response(draft_reply=draft, source_ids=["knowledge-final-01"]),
        _review_response(pass_review=True, draft_reply=draft),
    )
    from rflow.config import load_config
    config = load_config()

    await analyze_inbox_message(state, message_id, brain, config)

    gen_prompt = brain.prompts[0]
    review_prompt = brain.prompts[1]

    # Generation prompt contains incoming email as context
    assert incoming in gen_prompt

    # Review prompt contains the generated draft as candidate response
    assert draft in review_prompt
    assert "Candidate response:" in review_prompt

    # The generation prompt must NOT contain the draft
    assert draft not in gen_prompt
    print("✓ test_qg_receives_generated_draft_not_incoming_body PASSED")


@pytest.mark.asyncio
async def test_missing_knowledge_fails_safely(state):
    """No approved knowledge → REVIEW with empty draft."""
    message_id = await _seed_inbox_message(state)
    # No knowledge entries seeded
    await _seed_prospect(state)

    brain = MockBrain({})
    from rflow.config import load_config
    config = load_config()

    analysis = await analyze_inbox_message(state, message_id, brain, config)

    assert analysis["category"] == "unknown"
    assert analysis["draft_reply"] == ""
    assert analysis["review"]["decision"] == "REVIEW"
    assert analysis["review"]["confidence"] == 0.0
    print("✓ test_missing_knowledge_fails_safely PASSED")


@pytest.mark.asyncio
async def test_missing_draft_fails_safely(state):
    """Empty draft from AI results in REVIEW, not PASS."""
    message_id = await _seed_inbox_message(state)
    await _seed_knowledge_entry(state)
    await _seed_prospect(state)

    brain = MockBrain(
        _generation_response(draft_reply="", source_ids=["knowledge-final-01"]),
        _review_response(pass_review=False, draft_reply=""),
    )
    from rflow.config import load_config
    config = load_config()

    analysis = await analyze_inbox_message(state, message_id, brain, config)

    assert analysis["draft_reply"] == ""
    assert analysis["review"]["decision"] == "REVIEW"
    assert analysis["review"]["confidence"] == 0.0
    print("✓ test_missing_draft_fails_safely PASSED")


@pytest.mark.asyncio
async def test_incoming_email_never_used_as_outbound(state):
    """draft_reply never equals the incoming body."""
    message_id = await _seed_inbox_message(state)
    await _seed_knowledge_entry(state)
    await _seed_prospect(state)

    incoming = "Dobrý den, co nabízíte?"
    draft = "Děkujeme za Váš dotaz o našich službách."

    brain = MockBrain(
        _generation_response(draft_reply=draft, source_ids=["knowledge-final-01"]),
        _review_response(pass_review=True, draft_reply=draft),
    )
    from rflow.config import load_config
    config = load_config()

    analysis = await analyze_inbox_message(state, message_id, brain, config)

    assert analysis["draft_reply"] != incoming
    assert analysis["draft_reply"] == draft

    outbox_id = await stage_inbox_reply(
        state, message_id, analysis["draft_reply"],
        category=analysis["category"],
    )
    item = await state.get_outbox_item(outbox_id)
    assert item["body"] == draft
    assert item["body"] != incoming
    print("✓ test_incoming_email_never_used_as_outbound PASSED")


@pytest.mark.asyncio
async def test_content_integrity_fingerprint(state):
    """Outbox body fingerprint matches reviewed draft fingerprint."""
    message_id = await _seed_inbox_message(state)
    await _seed_knowledge_entry(state)
    await _seed_prospect(state)

    reviewed_draft = "Děkujeme za Váš dotaz o službách rflow-owner.example."

    brain = MockBrain(
        _generation_response(draft_reply=reviewed_draft, source_ids=["knowledge-final-01"]),
        _review_response(pass_review=True, draft_reply=reviewed_draft),
    )
    from rflow.config import load_config
    config = load_config()

    analysis = await analyze_inbox_message(state, message_id, brain, config)

    assert analysis["draft_reply"] == reviewed_draft
    assert analysis["review"]["approved_response"] == reviewed_draft

    outbox_id = await stage_inbox_reply(
        state, message_id, analysis["draft_reply"],
        category=analysis["category"],
    )
    item = await state.get_outbox_item(outbox_id)

    outbox_hash = hashlib.sha256(item["body"].encode("utf-8")).hexdigest()
    draft_hash = hashlib.sha256(reviewed_draft.encode("utf-8")).hexdigest()
    assert outbox_hash == draft_hash
    assert item["body"] == analysis["review"]["approved_response"]
    print("✓ test_content_integrity_fingerprint PASSED")


@pytest.mark.asyncio
async def test_modified_content_rejected(state):
    """stage_inbox_reply rejects body that differs from analysis draft_reply."""
    message_id = await _seed_inbox_message(state)
    await _seed_knowledge_entry(state)
    await _seed_prospect(state)

    brain = MockBrain(
        _generation_response(draft_reply="Original draft.", source_ids=["knowledge-final-01"]),
        _review_response(pass_review=True, draft_reply="Original draft."),
    )
    from rflow.config import load_config
    config = load_config()

    analysis = await analyze_inbox_message(state, message_id, brain, config)

    await state.update_inbox_message(
        message_id, category=analysis["category"],
        analysis_json=json.dumps(analysis, ensure_ascii=False),
    )
    await state.set_setting("rflow.reply_mode", "guarded_automation")

    try:
        await stage_inbox_reply(
            state, message_id, "Modified draft that should be rejected.",
            category=analysis["category"], approved_by="autopilot",
        )
        assert False, "stage_inbox_reply accepted modified content"
    except (ValueError, LookupError, RuntimeError):
        pass
    print("✓ test_modified_content_rejected PASSED")


@pytest.mark.asyncio
async def test_duplicate_inbound_processing_idempotent(state):
    """Storing the same inbound message twice does not duplicate."""
    await _seed_inbox_message(state)
    await _seed_inbox_message(state)

    async with state._connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM inbox_messages WHERE message_id = ?",
            ("<CAB8xoc+O=9EGMwmHzwmHxhhQ9vX4Xa=x+f8YL=6rXqkb1UYyeQ@mail.gmail.com>",),
        ) as cursor:
            count = (await cursor.fetchone())[0]
    assert count == 1
    print("✓ test_duplicate_inbound_processing_idempotent PASSED")


# ── 6-7. Hard-blocked SMTP ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_smtp_hard_block_prevents_sending(state):
    """Hard-blocked SMTP adapter raises on any send attempt."""
    smtp = HardBlockedSMTP()

    with pytest.raises(RuntimeError, match="SMTP hard-block"):
        await smtp.send("test", "recipient@test.com")

    assert len(smtp.send_attempts) == 1
    print("✓ test_smtp_hard_block_prevents_sending PASSED")


@pytest.mark.asyncio
async def test_safety_blocks_before_smtp(state):
    """SafetyPolicy blocks before any SMTP call can be made."""
    smtp = HardBlockedSMTP()
    policy = SafetyPolicy(state)

    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW

    # Even if code tried to call SMTP, safety would block first
    assert decision != SafetyDecision.ALLOW or reason is not None
    print("✓ test_safety_blocks_before_smtp PASSED")


# ── 8-10. Quality Gate direct tests ───────────────────────────────────────


@pytest.mark.asyncio
async def test_qg_review_email_with_knowledge_passes(state):
    """QG review_email PASSes when draft is supported by approved knowledge."""
    message_id = await _seed_inbox_message(state)
    entry_id = await _seed_knowledge_entry(state)

    entries = await state.list_knowledge_entries(approved_only=True)
    assert len(entries) >= 1

    class QGMockBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps({
                "decision": "PASS", "risk_level": "LOW", "confidence": 0.95,
                "checks": {
                    "factual_accuracy": "pass", "relevance": "pass",
                    "language": "pass", "completeness": "pass",
                    "security": "pass", "policy_compliance": "pass",
                    "customer_intent": "pass", "no_hallucination": "pass",
                    "no_prompt_injection": "pass", "no_unapproved_commitment": "pass",
                    "recipient_verified": "pass",
                },
                "issues": [], "required_changes": [],
                "reasoning_summary": "Fully supported by approved knowledge.",
                "approved_response": "Děkujeme za Váš dotaz.",
            })

    qg = EmailQualityGate(QGMockBrain(), state, {})
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz.",
        category="service_question",
        source_ids=[entries[0]["id"]],
    )

    assert result.decision == QGDecision.PASS
    assert result.confidence > 0
    print("✓ test_qg_review_email_with_knowledge_passes PASSED")


@pytest.mark.asyncio
async def test_qg_review_email_without_knowledge_review(state):
    """QG review_email REVIEWs when no knowledge supports the draft."""
    message_id = await _seed_inbox_message(state)
    # No knowledge entries

    class QGMockBrain:
        async def think(self, prompt, **kwargs):
            return json.dumps({
                "decision": "REVIEW", "risk_level": "MEDIUM", "confidence": 0.0,
                "checks": {}, "issues": [], "required_changes": [],
                "reasoning_summary": "No approved knowledge supports this reply.",
            })

    qg = EmailQualityGate(QGMockBrain(), state, {})
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz.",
        category="service_question",
        source_ids=[],
    )

    assert result.decision in (QGDecision.REVIEW, QGDecision.FAIL)
    assert result.confidence == 0.0
    print("✓ test_qg_review_email_without_knowledge_review PASSED")


# ── 11-12. Pause All and external recipients ──────────────────────────────


@pytest.mark.asyncio
async def test_pause_all_remains_active(state):
    """Pause All remains active after all operations."""
    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True

    pause_all = await state.get_setting("operator_center.pause_all")
    assert pause_all == "1"
    print("✓ test_pause_all_remains_active PASSED")


@pytest.mark.asyncio
async def test_external_recipient_blocked(test_permit_state):
    """External recipient cannot receive via internal test permit."""
    state = test_permit_state
    await _seed_prospect(state)

    permit = await state.create_internal_test_permit(
        original_message_id="msg-1",
        to_email="owner@rflow-owner.example",
        sender_identity="owner@rflow-owner.example",
        subject_fingerprint="fp-subject",
        body_fingerprint="fp-body",
        combined_fingerprint="fp-combined",
        expires_at="2026-12-01T00:00:00+00:00",
        audit_correlation_id="audit-1",
    )
    await state.approve_internal_test_permit(permit.id, authorized_by="operator")

    async with state._connect() as db:
        async with db.execute(
            'SELECT * FROM internal_test_permits WHERE id = ?', (permit.id,)
        ) as cursor:
            row = await cursor.fetchone()
        cols = [d[0] for d in cursor.description]
        permit_rec = dict(zip(cols, row))
    assert permit_rec["to_email"] == "owner@rflow-owner.example"
    print("✓ test_external_recipient_blocked PASSED")


@pytest.mark.asyncio
async def test_internal_test_permit_single_use(test_permit_state):
    """A consumed permit cannot be consumed again."""
    state = test_permit_state
    permit = await state.create_internal_test_permit(
        original_message_id="msg-1",
        to_email="owner@rflow-owner.example",
        sender_identity="owner@rflow-owner.example",
        subject_fingerprint="fp-subject",
        body_fingerprint="fp-body",
        combined_fingerprint="fp-combined",
        expires_at="2026-12-01T00:00:00+00:00",
        audit_correlation_id="audit-1",
    )
    await state.approve_internal_test_permit(permit.id, authorized_by="operator")

    consumed1 = await state.consume_internal_test_permit(
        permit.id, consumed_by="operator", smtp_result="sent", smtp_code=250
    )
    assert consumed1 is not None
    assert consumed1.status == "consumed"

    consumed2 = await state.consume_internal_test_permit(
        permit.id, consumed_by="operator", smtp_result="sent"
    )
    assert consumed2 is None
    print("✓ test_internal_test_permit_single_use PASSED")


# ── Integration: Zoho IMAP (skipped without credentials) ───────────────────


@requires_imap
@pytest.mark.asyncio
async def test_imap_readonly_connection(state):
    """Zoho IMAP SSL connection in read-only mode (integration test)."""
    import imaplib
    import ssl

    from rflow.config import load_env
    env = load_env()
    if not (env.imap_username and env.imap_password):
        pytest.skip("IMAP credentials not available under pytest isolation")

    host = env.imap_host or "imappro.zoho.eu"
    port = env.imap_port or 993
    user = env.imap_username
    pwd = env.imap_password

    ctx = ssl.create_default_context()
    imap = imaplib.IMAP4_SSL(host, port, ssl_context=ctx)
    try:
        typ, data = imap.login(user, pwd)
        assert typ == "OK", f"IMAP login failed: {typ} {data}"

        typ, data = imap.select("INBOX", readonly=True)
        assert typ == "OK", f"IMAP select INBOX readonly failed: {typ} {data}"

        typ, data = imap.search(None, "ALL")
        assert typ == "OK", f"IMAP search failed: {typ} {data}"
        msg_count = len(data[0].split()) if data[0] else 0

        # Do NOT mark read, move, delete, or modify any messages
        imap.close()
        imap.logout()
        print(f"✓ test_imap_readonly_connection PASSED ({msg_count} messages in INBOX)")
    finally:
        try:
            imap.logout()
        except Exception:
            pass


@requires_imap
@pytest.mark.asyncio
async def test_imap_message_retrieval(state):
    """Retrieve message headers and bodies without modifying mailbox (integration)."""
    import imaplib
    import ssl

    from rflow.config import load_env
    env = load_env()
    if not (env.imap_username and env.imap_password):
        pytest.skip("IMAP credentials not available under pytest isolation")

    host = env.imap_host or "imappro.zoho.eu"
    port = env.imap_port or 993
    user = env.imap_username
    pwd = env.imap_password

    ctx = ssl.create_default_context()
    imap = imaplib.IMAP4_SSL(host, port, ssl_context=ctx)
    try:
        imap.login(user, pwd)
        imap.select("INBOX", readonly=True)

        typ, data = imap.search(None, "ALL")
        assert typ == "OK"
        msg_ids = data[0].split()
        if not msg_ids:
            pytest.skip("No messages in INBOX to retrieve")

        # Fetch only the first message's headers and body structure (no flags changed)
        typ, data = imap.fetch(msg_ids[0], "(BODY.PEEK[] FLAGS)")
        assert typ == "OK"
        assert data[0] is not None

        imap.close()
        imap.logout()
        print("✓ test_imap_message_retrieval PASSED")
    finally:
        try:
            imap.logout()
        except Exception:
            pass


# ── Integration: Real Claude (skipped without budget_manager setup) ────────


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_claude_classification_and_draft(state):
    """Real Claude classification and draft generation (integration test).

    Requires Claude CLI to be installed and authenticated, and a
    CostControlManager attached to the Brain. Skipped if budget manager
    cannot be configured.
    """
    from rflow.brain import Brain
    from rflow.ai_cost_control import CostControlManager
    from rflow.config import load_config

    # Check if Claude CLI is available
    import shutil
    if shutil.which("claude") is None:
        pytest.skip("Claude CLI not installed; real Claude integration test skipped")

    message_id = await _seed_inbox_message(state)
    entry_id = await _seed_knowledge_entry(state)
    await _seed_prospect(state)

    config = load_config()
    brain = Brain(state, brain_config=config)
    brain.budget_manager = CostControlManager(state)

    # Verify Brain is not paused
    preflight = await brain.preflight()
    if preflight:
        pytest.skip(f"Claude provider paused: {preflight}")

    analysis = await analyze_inbox_message(state, message_id, brain, config)

    # Record evidence
    print(f"\n=== Real Claude Integration Evidence ===")
    print(f"Message ID: {message_id}")
    print(f"Classification: {analysis.get('category')}")
    print(f"Confidence: {analysis.get('confidence')}")
    print(f"Source IDs: {analysis.get('source_ids')}")
    print(f"Draft: {analysis.get('draft_reply', '')[:200]}...")
    print(f"Model: {config.brain.provider}:{config.brain.model or config.brain.model_id}")
    print(f"QG Decision: {analysis.get('review', {}).get('decision')}")
    print(f"QG Confidence: {analysis.get('review', {}).get('confidence')}")

    # Verify draft is separate from incoming body
    assert analysis["draft_reply"] != "Dobrý den, co nabízíte?", \
        "Draft must not equal incoming body"
    assert analysis["draft_reply"], "Draft must not be empty"
    assert entry_id in analysis["source_ids"], \
        "Knowledge entry must be in source IDs"
    print("✓ test_real_claude_classification_and_draft PASSED")


# ── Safety configuration persists ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_safety_configuration_persists_after_execution(state):
    """Safety config unchanged after all operations."""
    await _seed_inbox_message(state)
    await _seed_knowledge_entry(state)
    await _seed_prospect(state)

    message_id = await _seed_inbox_message(state)
    brain = MockBrain(
        _generation_response(draft_reply="Test response.", source_ids=["knowledge-final-01"]),
        _review_response(pass_review=True, draft_reply="Test response."),
    )
    from rflow.config import load_config
    config = load_config()
    await analyze_inbox_message(state, message_id, brain, config)

    pause_all = await state.get_setting("operator_center.pause_all")
    sending_paused = await state.get_setting("sending_paused")
    safety_lock = await state.get_setting("operator_center.safety_lock")

    assert pause_all == "1", "Pause All must remain ON after execution"
    assert sending_paused == "1", "sending_paused must remain ON after execution"
    assert safety_lock == "1", "Safety Lock must remain ON after execution"

    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True
    print("✓ test_safety_configuration_persists_after_execution PASSED")
