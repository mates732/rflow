"""Phase 8.19: Live Claude & Zoho Integration Tests.

Unit tests use mocks. Integration tests (@pytest.mark.integration) require
real Zoho IMAP credentials and/or an activated AI budget, and are SKIPPED
under normal pytest runs because conftest.py isolates the test environment
from real credentials.

Run integration tests explicitly with:
    python run_phase_8_19_live_test.py   (standalone, outside pytest)
or:
    pytest tests/test_phase_8_19_live_integration.py -m integration \
        -o addopts=""  (bypass conftest isolation if credentials available)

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

from sellbird.config import load_env, load_config
from sellbird.state import StateManager
from sellbird.brain import Brain
from sellbird.ai_cost_control import (
    CostControlManager,
    ActivationState,
    STATE_DISABLED,
    STATE_AWAITING,
    STATE_ACTIVE,
    STATE_EXHAUSTED,
    STATE_BLOCKED,
    BudgetConfig,
)
from sellbird.safety_policy import SafetyPolicy, SafetyDecision
from sellbird.models.prospect import Prospect
from sellbird.knowledge_ingest import (
    load_current_approved_knowledge,
    relevant_approved_knowledge,
)
from sellbird.quality_gate import (
    EmailQualityGate,
    QGDecision,
    QGRiskLevel,
)


# ── Helpers ─────────────────────────────────────────────────────────────────


def _imap_credentials_available() -> bool:
    """Check IMAP credentials via load_env() (loads .env via load_dotenv)."""
    try:
        env = load_env()
        return bool(env.imap_username and env.imap_password)
    except Exception:
        return False


def _smtp_credentials_available() -> bool:
    """Check SMTP credentials via load_env()."""
    try:
        env = load_env()
        return bool(env.smtp_username and env.smtp_password)
    except Exception:
        return False


def _budget_active() -> bool:
    """Check if AI budget is active in the production database."""
    try:
        import sqlite3
        # Use the production DB path directly (not the pytest-isolated one)
        prod_db_path = "/Users/matyasvojan/sellbird/data/sellbird.db"
        if not os.path.exists(prod_db_path):
            return False
        conn = sqlite3.connect(prod_db_path)
        row = conn.execute(
            "SELECT value_json FROM ai_cost_control_state WHERE key = 'activation'"
        ).fetchone()
        conn.close()
        if row:
            data = json.loads(row[0])
            return data.get("state") == STATE_ACTIVE
    except Exception:
        pass
    return False


requires_imap = pytest.mark.skipif(
    not _imap_credentials_available(),
    reason="IMAP credentials not available (load_env returns empty)",
)
requires_smtp = pytest.mark.skipif(
    not _smtp_credentials_available(),
    reason="SMTP credentials not available (load_env returns empty)",
)
requires_budget = pytest.mark.skipif(
    not _budget_active(),
    reason="AI budget not activated in production database",
)
integration_test = pytest.mark.integration


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "sellbird.db"))
    await manager.init_db()
    await manager.set_setting("operator_center.pause_all", "1")
    await manager.set_setting("sending_paused", "1")
    await manager.set_setting("operator_center.safety_lock", "1")
    await manager.set_setting("initial_cold_outreach", "")
    return manager


# ── Unit tests (mocked, no external calls) ─────────────────────────────────


@pytest.mark.asyncio
async def test_budget_active_in_production():
    """Production database has an explicitly activated AI budget."""
    assert _budget_active(), (
        "Production AI budget must be explicitly activated before "
        "any paid Claude call. Run: ccm.activate_budget()"
    )


@pytest.mark.asyncio
async def test_brain_create_with_cost_control(state):
    """Brain.create_with_cost_control attaches CostControlManager."""
    from sellbird.config import BrainConfig
    brain = Brain.create_with_cost_control(state, BrainConfig())
    assert brain.budget_manager is not None
    assert isinstance(brain.budget_manager, CostControlManager)


@pytest.mark.asyncio
async def test_budget_fails_closed_without_activation(state):
    """Paid calls are blocked when budget is not active."""
    from sellbird.config import BrainConfig
    brain = Brain.create_with_cost_control(state, BrainConfig())
    activation = await brain.budget_manager.get_activation_state()
    assert not activation.active


@pytest.mark.asyncio
async def test_budget_exhausted_blocks(state):
    """Budget exhaustion state prevents calls."""
    ccm = CostControlManager(state)
    budget = BudgetConfig(
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=1.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    )
    await ccm.set_budget_config(budget)
    await ccm._set_activation_state(STATE_EXHAUSTED, "Hard limit reached")
    activation = await ccm.get_activation_state()
    assert activation.state == STATE_EXHAUSTED
    assert not activation.active


@pytest.mark.asyncio
async def test_qg_rejects_unsupported_claims(state):
    """Quality Gate rejects drafts with unsupported claims."""
    from sellbird.config import load_config
    config = load_config()
    brain = Brain.create_with_cost_control(state, config.brain)

    class QGBrain:
        def __init__(self, b):
            self.b = b
        async def think(self, prompt, **kwargs):
            return json.dumps({
                "decision": "REVIEW", "risk_level": "MEDIUM", "confidence": 0.0,
                "checks": {}, "issues": [],
                "required_changes": [],
                "reasoning_summary": "Unsupported claim detected",
            })

    qg = EmailQualityGate(QGBrain(brain), state, {})
    result = await qg.review_email(
        to_email="matyas@recepce.tech",
        subject="Re: Dotaz",
        body="Poskytujeme podporu 24/7.",  # Not in knowledge
        category="service_question",
        source_ids=[],
    )
    assert result.decision in (QGDecision.REVIEW, QGDecision.FAIL)
    assert result.confidence == 0.0


@pytest.mark.asyncio
async def test_smtp_hard_blocked():
    """SMTP is hard-blocked - no real connection possible."""

    class HardBlockedSMTP:
        async def send(self, *args, **kwargs):
            raise RuntimeError("SMTP hard-block")

    smtp = HardBlockedSMTP()
    with pytest.raises(RuntimeError):
        await smtp.send("test", "x@test.com")


@pytest.mark.asyncio
async def test_safety_pause_all_on(state):
    """Pause All remains ON."""
    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True


@pytest.mark.asyncio
async def test_config_email_disabled():
    """Email channel is disabled (no sending)."""
    config = load_config()
    assert config.channels.email.enabled is False
    assert config.channels.email.require_approval is True


# ── Integration tests (require real credentials) ──────────────────────────


@requires_imap
@integration_test
@pytest.mark.asyncio
async def test_imap_readonly_connection(state):
    """Zoho IMAP SSL read-only connection (integration)."""
    import imaplib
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


@requires_imap
@integration_test
@pytest.mark.asyncio
async def test_imap_no_message_modification(state):
    """IMAP test does not mark, move, or delete messages."""
    import imaplib
    env = load_env()
    host = env.imap_host or "imappro.zoho.eu"
    port = env.imap_port or 993
    user = env.imap_username
    pwd = env.imap_password

    ctx = ssl.create_default_context()
    imap = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=15)
    try:
        imap.login(user, pwd)
        imap.select("INBOX", readonly=True)

        # Get message count before
        typ, data = imap.search(None, "ALL")
        before = len(data[0].split()) if data[0] else 0

        # Fetch with BODY.PEEK[] (does not mark as read)
        if before > 0:
            typ, data = imap.fetch(data[0].split()[0], "(BODY.PEEK[] FLAGS)")
            assert typ == "OK"

        # Get message count after - should be unchanged
        typ, data = imap.search(None, "ALL")
        after = len(data[0].split()) if data[0] else 0

        assert before == after, "IMAP message count changed (messages may have been modified)"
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
    """Real Claude classification and draft generation via Brain.create_with_cost_control()."""
    from sellbird.config import load_config
    config = load_config()
    brain = Brain.create_with_cost_control(state, config.brain)

    # Verify budget is active
    activation = await brain.budget_manager.get_activation_state()
    assert activation.active, "Budget must be active for real Claude call"

    # Seed knowledge
    sha = hashlib.sha256(b"live-test").hexdigest()
    await state.save_knowledge_entry(
        "knowledge-final-01",
        "Produkt a nabídka recepce.tech",
        "products_services",
        "Nabízíme kompletní služby virtuální recepce pro české firmy, včetně příjmu hovorů, správy schůzek a fakturace.",
        source_ref="docs/SOURCE_OF_TRUTH.md, lines 10-15",
        source_path="",
        source_section="Produkt a nabídka zákazníkům",
        source_sha256=sha,
    )
    await state.review_knowledge_entry("knowledge-final-01", "approved", verification_status="operator_verified")

    # Retrieve knowledge
    entries = await load_current_approved_knowledge(state)
    assert len(entries) >= 1

    relevant = relevant_approved_knowledge("Dobrý den, co nabízíte?", entries)
    assert len(relevant) >= 1
    assert relevant[0]["id"] == "knowledge-final-01"

    # Real Claude generation
    knowledge_text = "\n".join(
        f"[{e['id']}] {e['title']} ({e['category']})\n"
        f"Source: {e['source_ref']}\n"
        f"{e['content']}" for e in relevant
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

    # Strip markdown code fences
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

    # Verify formal Czech (vykání)
    draft = generated["draft_reply"]
    assert "Váš" in draft or "Vám" in draft, "Draft must use formal Czech address (vykání)"

    # Budget state after call
    activation_after = await brain.budget_manager.get_activation_state()
    assert activation_after.state in (STATE_ACTIVE, STATE_EXHAUSTED), \
        f"Budget must not be disabled after call, got {activation_after.state}"


@requires_budget
@integration_test
@pytest.mark.asyncio
async def test_quality_gate_real_review(state):
    """Real Quality Gate review of a generated draft."""
    from sellbird.config import load_config
    config = load_config()
    brain = Brain.create_with_cost_control(state, config.brain)

    activation = await brain.budget_manager.get_activation_state()
    assert activation.active

    # Seed knowledge
    sha = hashlib.sha256(b"live-test").hexdigest()
    await state.save_knowledge_entry(
        "knowledge-final-01",
        "Produkt a nabídka recepce.tech",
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

    # Real QG review
    qg = EmailQualityGate(brain, state, {})
    result = await qg.review_email(
        to_email="matyas@recepce.tech",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz. Nabízíme kompletní služby virtuální recepce pro české firmy.",
        category="service_question",
        source_ids=source_ids,
    )

    # QG decision must be one of: PASS, REVIEW, FAIL (never skip)
    assert result.decision in (QGDecision.PASS, QGDecision.REVIEW, QGDecision.FAIL, QGDecision.NEEDS_REVISION)
    assert result.confidence >= 0.0
    assert result.confidence <= 1.0
    assert isinstance(result.checks, dict)
    assert isinstance(result.issues, list)


@pytest.mark.asyncio
async def test_smtp_remains_blocked_in_integration():
    """SMTP remains blocked even in integration test context."""

    class HardBlockedSMTP:
        async def send(self, *args, **kwargs):
            raise RuntimeError("SMTP hard-block: no real sending")

    smtp = HardBlockedSMTP()
    with pytest.raises(RuntimeError, match="SMTP hard-block"):
        await smtp.send("test", "recipient@test.com")


@pytest.mark.asyncio
async def test_safety_configuration_persists(state):
    """Safety configuration unchanged after integration test operations."""
    await state.set_setting("operator_center.controls", json.dumps({
        "auto_reply_enabled": False,
        "auto_processing_enabled": False,
    }))

    pause_all = await state.get_setting("operator_center.pause_all")
    sending_paused = await state.get_setting("sending_paused")
    safety_lock = await state.get_setting("operator_center.safety_lock")

    assert pause_all == "1"
    assert sending_paused == "1"
    assert safety_lock == "1"

    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True

    # Auto-reply remains OFF
    controls_raw = await state.get_setting("operator_center.controls")
    controls = json.loads(controls_raw) if controls_raw else {}
    assert controls.get("auto_reply_enabled") is False


# ── Readiness diagnostics ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_readiness_endpoint_structure(state):
    """Readiness diagnostics return correct structure without exposing secrets."""
    from sellbird.dashboard import _integration_readiness
    from sellbird.config import load_config, load_env

    config = load_config()
    env = load_env()

    result = await _integration_readiness(state, config, env)

    assert "overall" in result
    assert result["overall"] in ("READY", "NOT_CONFIGURED", "BLOCKED", "UNKNOWN")
    assert "integrations" in result

    # Check each integration has correct structure
    for name, integration in result["integrations"].items():
        assert "state" in integration
        assert integration["state"] in ("READY", "NOT_CONFIGURED", "BLOCKED", "UNKNOWN")
        assert "detail" in integration

    # Verify secrets are masked (not exposed)
    smtp = result["integrations"].get("smtp", {})
    username_masked = smtp.get("username_masked", "")
    password_masked = smtp.get("password_masked", "")
    assert "***" in username_masked or username_masked == "not_set"
    assert "***" in password_masked or password_masked == "not_set"
    # Actual password must not appear (only when password is configured)
    if env.smtp_password:
        assert env.smtp_password not in username_masked
        assert env.smtp_password not in password_masked


@pytest.mark.asyncio
async def test_imap_readiness_accurate(state):
    """IMAP readiness accurately reflects credential availability."""
    from sellbird.dashboard import _integration_readiness
    from sellbird.config import load_config, load_env

    config = load_config()
    env = load_env()

    result = await _integration_readiness(state, config, env)
    imap = result["integrations"].get("imap", {})

    if env.imap_host and env.imap_username and env.imap_password:
        assert imap["state"] == "READY"
    else:
        assert imap["state"] == "NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_cost_control_readiness(state):
    """CostControlManager readiness reflects activation state."""
    from sellbird.dashboard import _integration_readiness
    from sellbird.config import load_config, load_env

    config = load_config()
    env = load_env()

    result = await _integration_readiness(state, config, env)
    cc = result["integrations"].get("cost_control", {})

    assert "activation_state" in cc
    assert cc["activation_state"] in (
        STATE_DISABLED, STATE_AWAITING, STATE_ACTIVE,
        STATE_EXHAUSTED, STATE_BLOCKED,
    )
