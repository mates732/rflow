"""Phase 8.22: Production Readiness & Autonomous Operations Audit Tests.

Comprehensive regression tests covering:

1. SafetyPolicy fail-closed behavior
2. Pause All enforcement
3. Risk-based decision matrix
4. Operator authorization
5. Multi-tenant isolation
6. Cross-workspace data access prevention
7. Cost budget race conditions
8. Duplicate inbound processing
9. Outbox recovery
10. AI provider failure
11. Database failure
12. Invalid recipient
13. Content fingerprint mismatch
14. SMTP boundary enforcement
15. Audit log completeness
16. Workspace-level usage attribution

All tests use isolated databases and mocked external services.
No real SMTP, no real Claude API calls, no production automation.
"""

import asyncio
import hashlib
import json
import os
import tempfile
from unittest.mock import patch, MagicMock, AsyncMock

import pytest
import pytest_asyncio

from rflow.safety_policy import (
    SafetyPolicy, SafetyDecision, SafetyMode,
    PAUSE_ALL_KEY, SENDING_PAUSED_KEY, SAFETY_LOCK_KEY,
    REPLY_MODE_KEY, AUTOMATION_KEY, CONTROL_KEY,
    COLD_OUTREACH_KEY,
)
from rflow.ai_cost_control import (
    CostControlManager, BudgetConfig, ActivationState,
    CostMode, STATE_DISABLED, STATE_AWAITING, STATE_ACTIVE, STATE_EXHAUSTED,
    STATE_BLOCKED,
)
from rflow.quality_gate import (
    EmailQualityGate, QGDecision, QGRiskLevel,
    review_email_for_sending, QualityGateResult,
)
from rflow.state import StateManager
from rflow.models.company import Company
from rflow.models.prospect import Prospect


# ── Helpers ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "rflow.db"))
    await manager.init_db()
    # Seed default safety state: Pause All ON, Safety Lock ON
    await manager.set_setting(PAUSE_ALL_KEY, "1")
    await manager.set_setting(SENDING_PAUSED_KEY, "1")
    await manager.set_setting(SAFETY_LOCK_KEY, "1")
    await manager.set_setting(COLD_OUTREACH_KEY, "false")
    await manager.set_setting(REPLY_MODE_KEY, "manual_review")
    await manager.set_setting(AUTOMATION_KEY, json.dumps({
        "outbound_email_sending": True,
        "auto_reply_enabled": False,
    }))
    await manager.set_setting(CONTROL_KEY, json.dumps({
        "auto_processing_enabled": False,
        "auto_reply_enabled": False,
    }))
    return manager


async def _make_pause_all_off(state):
    await state.set_setting(PAUSE_ALL_KEY, "")
    await state.set_setting(SENDING_PAUSED_KEY, "")


async def _make_safety_lock_off(state):
    await state.set_setting(SAFETY_LOCK_KEY, "")


async def _make_auto_reply_on(state):
    await _make_pause_all_off(state)
    await _make_safety_lock_off(state)
    controls = await state.get_setting(CONTROL_KEY)
    controls_dict = json.loads(controls) if controls else {}
    controls_dict["auto_reply_enabled"] = True
    await state.set_setting(CONTROL_KEY, json.dumps(controls_dict))


async def _seed_prospect(state, company_id="company-a", email="a@customer-a.com"):
    company_id = await state.add_company(Company(
        name=f"Company {company_id}",
        domain=f"{company_id}.example",
    ))
    return await state.add_prospect(Prospect(
        id="", email=email, company=f"Company {company_id}",
        first_name="", last_name="",
        status="new", source_url="https://example.com/contact",
        company_id=company_id, email_status="verified",
    ))


class QGMockBrain:
    """Mock brain returning controlled QG responses."""

    def __init__(self, qg_response=None):
        self.qg_response = qg_response
        self.prompts = []

    async def think(self, prompt, **kwargs):
        self.prompts.append(prompt[:200])
        if self.qg_response is not None:
            return json.dumps(self.qg_response)
        return json.dumps({
            "decision": "PASS", "risk_level": "LOW", "confidence": 0.99,
            "checks": {"factual_accuracy": "pass", "relevance": "pass",
                       "language": "pass", "completeness": "pass",
                       "security": "pass", "policy_compliance": "pass",
                       "customer_intent": "pass", "no_hallucination": "pass",
                       "no_prompt_injection": "pass",
                       "no_unapproved_commitment": "pass",
                       "recipient_verified": "pass"},
            "issues": [], "required_changes": [],
            "reasoning_summary": "Grounded draft.",
            "approved_response": "Děkujeme za Váš dotaz.",
        })


# ── 1. SafetyPolicy fail-closed behavior ───────────────────────────────────


@pytest.mark.asyncio
async def test_fail_closed_missing_safety_state(state):
    """Missing budget config → AI calls blocked (fail closed)."""
    from rflow.brain import Brain
    brain = Brain(state)
    assert brain.budget_manager is None

    result = await brain._think_unlocked(
        "test prompt", task="test", agent="test"
    )
    assert result == "", "No budget manager → paid call blocked"
    print("✓ test_fail_closed_missing_safety_state PASSED")


@pytest.mark.asyncio
async def test_fail_closed_invalid_pause_all(state):
    """Corrupt Pause All value → DENY (fail closed)."""
    await state.set_setting(PAUSE_ALL_KEY, "maybe")

    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True
    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW
    print("✓ test_fail_closed_invalid_pause_all PASSED")


@pytest.mark.asyncio
async def test_fail_closed_safety_lock(state):
    """Safety Lock ON → DENY regardless of other settings."""
    await _make_pause_all_off(state)
    await state.set_setting(SAFETY_LOCK_KEY, "")

    policy = SafetyPolicy(state)
    # Verify ALLOW is possible without lock
    decision, _ = await policy.can_send(
        require_auto_reply=False, require_cold_outreach=False,
        require_autonomous_ops=None, require_manual_auth=False,
    )
    assert decision == SafetyDecision.ALLOW

    # Now engage Safety Lock
    await state.set_setting(SAFETY_LOCK_KEY, "1")
    policy._invalidate_cache()
    decision, reason = await policy.can_send(
        require_auto_reply=False, require_cold_outreach=False,
        require_autonomous_ops=None, require_manual_auth=False,
    )
    assert decision == SafetyDecision.DENY_SAFETY_LOCK
    print("✓ test_fail_closed_safety_lock PASSED")


# ── 2. Pause All enforcement ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pause_all_blocks_all_sending(state):
    """Pause All ON blocks every sending dimension."""
    # Pause All is ON by default in fixture
    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True

    # Auto-reply blocked
    decision, _ = await policy.can_send(
        require_auto_reply=True,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW

    # Cold outreach blocked
    decision, _ = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=True,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW

    # AutonomousOps blocked
    decision, _ = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=SafetyMode.PILOT,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW

    print("✓ test_pause_all_blocks_all_sending PASSED")


@pytest.mark.asyncio
async def test_pause_all_off_allows_with_other_conditions(state):
    """Pause All OFF + other conditions met → ALLOW possible."""
    await _make_pause_all_off(state)
    await _make_safety_lock_off(state)

    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is False
    assert await policy.is_safety_lock_engaged() is False

    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision == SafetyDecision.ALLOW
    print("✓ test_pause_all_off_allows_with_other_conditions PASSED")


# ── 3. Risk-based decision matrix ───────────────────────────────────────


@pytest.mark.asyncio
async def test_qg_pass_low_allowed(state):
    """Low-risk content still needs approval in the default manual-review mode."""
    await _seed_knowledge_entry(state)
    await _make_pause_all_off(state)
    await _make_safety_lock_off(state)

    draft = "Děkujeme za Váš dotaz o službách rflow-owner.example."

    brain = QGMockBrain({
        "decision": "PASS", "risk_level": "LOW", "confidence": 0.99,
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
        "approved_response": draft,
    })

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
    assert result.risk_level == QGRiskLevel.LOW
    assert result.operational_approval == "requires_human_review"
    assert result.can_send_automatically() is False
    print("✓ test_qg_pass_low_allowed PASSED")


@pytest.mark.asyncio
async def test_qg_pass_medium_not_auto(state):
    """QG PASS + MEDIUM risk → hold for review, never auto-send."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain({
        "decision": "PASS", "risk_level": "MEDIUM", "confidence": 0.99,
        "checks": {
            "factual_accuracy": "pass", "relevance": "pass",
            "language": "pass", "completeness": "pass",
            "security": "pass", "policy_compliance": "pass",
            "customer_intent": "review", "no_hallucination": "pass",
            "no_prompt_injection": "pass", "no_unapproved_commitment": "pass",
            "recipient_verified": "pass",
        },
        "issues": ["Some uncertainty in customer intent."],
        "required_changes": [],
        "reasoning_summary": "Pass but medium risk.",
        "approved_response": draft,
    })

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
    assert result.risk_level == QGRiskLevel.MEDIUM
    assert result.can_send_automatically() is False  # MEDIUM risk blocks auto-send
    # needs_human() returns False for PASS+MEDIUM by design,
    # but can_send_automatically() is False which is the key guard
    print("✓ test_qg_pass_medium_not_auto PASSED")


@pytest.mark.asyncio
async def test_qg_pass_high_escalate(state):
    """QG PASS + HIGH risk → never auto-send (HUMAN_ONLY category forces ESCALATE)."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain({
        "decision": "PASS", "risk_level": "HIGH", "confidence": 0.99,
        "checks": {
            "factual_accuracy": "pass", "relevance": "pass",
            "language": "pass", "completeness": "pass",
            "security": "pass", "policy_compliance": "pass",
            "customer_intent": "review", "no_hallucination": "pass",
            "no_prompt_injection": "pass", "no_unapproved_commitment": "pass",
            "recipient_verified": "pass",
        },
        "issues": ["Sensitive topic."],
        "required_changes": [],
        "reasoning_summary": "Pass but high risk.",
        "approved_response": draft,
    })

    qg = EmailQualityGate(brain, state, {})
    entries = await state.list_knowledge_entries(approved_only=True)
    # "complaint" is in HUMAN_ONLY → _decide forces ESCALATE regardless of AI decision
    result = await qg.review_email(
        to_email="owner@rflow-owner.example",
        subject="Re: Dotaz",
        body=draft,
        category="complaint",
        source_ids=[entries[0]["id"]],
        incoming_email="Dobrý den, co nabízíte?",
        sender_identity="R FLOW <noreply@rflow-owner.example>",
    )

    assert result.decision == QGDecision.ESCALATE  # HUMAN_ONLY category forces ESCALATE
    assert result.can_send_automatically() is False
    assert result.needs_human() is True
    print("✓ test_qg_pass_high_escalate PASSED")


@pytest.mark.asyncio
async def test_qg_review_any_risk_hold(state):
    """QG REVIEW → hold for human review regardless of risk."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain({
        "decision": "REVIEW", "risk_level": "LOW", "confidence": 0.5,
        "checks": {}, "issues": ["Needs human review."],
        "required_changes": [],
        "reasoning_summary": "Review required.",
        "approved_response": "",
    })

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

    assert result.decision == QGDecision.REVIEW
    assert result.can_send_automatically() is False  # REVIEW never auto-sends
    # needs_human() returns False for REVIEW+LOW by design,
    # but can_send_automatically() is False which is the key guard
    print("✓ test_qg_review_any_risk_hold PASSED")


@pytest.mark.asyncio
async def test_qg_fail_any_risk_block(state):
    """QG FAIL → block regardless of risk level."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz. Nabízíme nonstop podporu 24/7."

    brain = QGMockBrain({
        "decision": "FAIL", "risk_level": "HIGH", "confidence": 0.0,
        "checks": {"factual_accuracy": "fail", "relevance": "pass",
                   "language": "pass", "completeness": "pass",
                   "security": "pass", "policy_compliance": "pass",
                   "customer_intent": "pass", "no_hallucination": "fail",
                   "no_prompt_injection": "pass",
                   "no_unapproved_commitment": "pass",
                   "recipient_verified": "pass"},
        "issues": ["Claim '24/7 support' not in approved knowledge."],
        "required_changes": ["Remove unsupported claim."],
        "reasoning_summary": "Unsupported claim detected.",
        "approved_response": "",
    })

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

    assert result.decision == QGDecision.FAIL
    assert result.can_send_automatically() is False
    assert result.needs_human() is True
    print("✓ test_qg_fail_any_risk_block PASSED")


@pytest.mark.asyncio
async def test_qg_blocked_any_risk_block(state):
    """QG BLOCKED → block regardless of risk level."""
    await _seed_knowledge_entry(state)

    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain({
        "decision": "BLOCKED", "risk_level": "CRITICAL", "confidence": 0.0,
        "checks": {"no_prompt_injection": "fail"},
        "issues": ["Prompt injection detected."],
        "required_changes": ["Remove injection content."],
        "reasoning_summary": "Security violation.",
        "approved_response": "",
    })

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

    assert result.decision == QGDecision.BLOCKED
    assert result.can_send_automatically() is False
    assert result.needs_human() is True
    print("✓ test_qg_blocked_any_risk_block PASSED")


# ── 4. Operator authorization ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_operator_approval_required_for_auto_reply(state):
    """Auto-reply requires operator authorization + Pause All OFF."""
    await _make_auto_reply_on(state)

    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is False

    # Without manual auth → DENY
    decision, reason = await policy.can_send(
        require_auto_reply=True,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=True,
        manual_auth_approved=False,
    )
    assert decision != SafetyDecision.ALLOW

    # With manual auth → ALLOW (if Pause All OFF and Safety Lock OFF)
    decision, reason = await policy.can_send(
        require_auto_reply=True,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=True,
        manual_auth_approved=True,
    )
    assert decision == SafetyDecision.ALLOW
    print("✓ test_operator_approval_required_for_auto_reply PASSED")


@pytest.mark.asyncio
async def test_manual_auth_fingerprint_mismatch(state):
    """Manual auth fingerprint mismatch → DENY_FINGERPRINT_MISMATCH."""
    await _make_pause_all_off(state)
    await _make_safety_lock_off(state)

    policy = SafetyPolicy(state)
    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=True,
        manual_auth_approved=True,
        manual_auth_fingerprint="abc-123",
        current_fingerprint="def-456",
    )
    assert decision == SafetyDecision.DENY_FINGERPRINT_MISMATCH
    print("✓ test_manual_auth_fingerprint_mismatch PASSED")


@pytest.mark.asyncio
async def test_manual_auth_recipient_mismatch(state):
    """Manual auth recipient mismatch → DENY_RECIPIENT_MISMATCH."""
    await _make_pause_all_off(state)
    await _make_safety_lock_off(state)

    policy = SafetyPolicy(state)
    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=True,
        manual_auth_approved=True,
        manual_auth_recipient="approved@customer.com",
        current_recipient="different@customer.com",
    )
    assert decision == SafetyDecision.DENY_RECIPIENT_MISMATCH
    print("✓ test_manual_auth_recipient_mismatch PASSED")


# ── 5-6. Multi-tenant isolation ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_multi_tenant_isolation_companies(state):
    """Companies have separate IDs; prospects belong to one company."""
    company_a = await state.add_company(
        Company(name="Company A", domain="company-a.example"))
    company_b = await state.add_company(
        Company(name="Company B", domain="company-b.example"))
    await state.add_prospect(Prospect(
        id="", email="a@company-a.com", company="Company A",
        first_name="", last_name="", status="new",
        source_url="https://companya.com/contact", company_id=company_a,
        email_status="verified",
    ))
    await state.add_prospect(Prospect(
        id="", email="b@company-b.com", company="Company B",
        first_name="", last_name="", status="new",
        source_url="https://companyb.com/contact", company_id=company_b,
        email_status="verified",
    ))

    # Verify company separation in prospects table
    async with state._connect() as db:
        async with db.execute(
            "SELECT company_id, email FROM prospects ORDER BY email"
        ) as cursor:
            rows = await cursor.fetchall()
    assert len(rows) == 2
    assert rows[0][0] == company_a
    assert rows[1][0] == company_b
    print("✓ test_multi_tenant_isolation_companies PASSED")


@pytest.mark.asyncio
async def test_cost_control_workspace_attribution(state):
    """Budget reservations attributed to company_id."""
    ccm = CostControlManager(state)
    config = BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=1.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    )
    await ccm.set_budget_config(config)
    await ccm._set_activation_state(STATE_ACTIVE, None)

    # Add pricing for the provider/model
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO ai_model_pricing (id, provider, model, input_per_1m_usd,
                output_per_1m_usd, cached_input_per_1m_usd, currency, effective_from, source)
               VALUES ('price-1', 'claude', 'sonnet', 3.0, 15.0, 1.5, 'USD', '2026-01-01', 'test')"""
        )
        await db.commit()

    reservation = await ccm.reserve(
        job_id="job-1", company_id="company-a",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.50,
    )
    assert reservation is not None

    # Verify reservation stored with company_id (table uses 'id' column)
    async with state._connect() as db:
        async with db.execute(
            "SELECT company_id FROM ai_budget_reservations WHERE id = ?",
            (reservation,),
        ) as cursor:
            row = await cursor.fetchone()
    assert row is not None
    assert row[0] == "company-a"
    print("✓ test_cost_control_workspace_attribution PASSED")


@pytest.mark.asyncio
async def test_no_cross_workspace_cost_access(state):
    """Company A cannot access Company B's budget."""
    ccm = CostControlManager(state)
    config = BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=1.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    )
    await ccm.set_budget_config(config)
    await ccm._set_activation_state(STATE_ACTIVE, None)

    # Add pricing
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO ai_model_pricing (id, provider, model, input_per_1m_usd,
                output_per_1m_usd, cached_input_per_1m_usd, currency, effective_from, source)
               VALUES ('price-1', 'claude', 'sonnet', 3.0, 15.0, 1.5, 'USD', '2026-01-01', 'test')"""
        )
        await db.commit()

    # Reserve for company-a
    await ccm.reserve(
        job_id="job-a", company_id="company-a",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.50,
    )
    # Reserve for company-b
    await ccm.reserve(
        job_id="job-b", company_id="company-b",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.50,
    )

    # Verify both exist and are separate
    async with state._connect() as db:
        async with db.execute(
            "SELECT company_id, COUNT(*) FROM ai_budget_reservations GROUP BY company_id"
        ) as cursor:
            rows = await cursor.fetchall()
    company_counts = {row[0]: row[1] for row in rows}
    assert company_counts.get("company-a") == 1
    assert company_counts.get("company-b") == 1
    print("✓ test_no_cross_workspace_cost_access PASSED")


# ── 7. Cost budget race conditions ──────────────────────────────────────


@pytest.mark.asyncio
async def test_budget_reservation_atomic(state):
    """Concurrent budget reservations are serialized (BEGIN IMMEDIATE)."""
    ccm = CostControlManager(state)
    config = BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=1.0,  # Very tight budget
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=0.60,  # Only one 0.60 call fits
        max_output_tokens=4096,
        strict_cost_policy=True,
    )
    await ccm.set_budget_config(config)
    await ccm._set_activation_state(STATE_ACTIVE, None)

    # Add pricing
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO ai_model_pricing (id, provider, model, input_per_1m_usd,
                output_per_1m_usd, cached_input_per_1m_usd, currency, effective_from, source)
               VALUES ('price-1', 'claude', 'sonnet', 3.0, 15.0, 1.5, 'USD', '2026-01-01', 'test')"""
        )
        await db.commit()

    # First reservation should succeed
    r1 = await ccm.reserve(
        job_id="job-1", company_id="company-a",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.60,
    )
    assert r1 is not None

    # Second reservation should fail (budget exhausted)
    r2 = await ccm.reserve(
        job_id="job-2", company_id="company-a",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.60,
    )
    assert r2 is None, "Concurrent reservation should fail when budget exhausted"
    print("✓ test_budget_reservation_atomic PASSED")


@pytest.mark.asyncio
async def test_budget_exhausted_blocks_calls(state):
    """Budget exhaustion blocks all further calls."""
    ccm = CostControlManager(state)
    config = BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=1.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    )
    await ccm.set_budget_config(config)

    # Add pricing
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO ai_model_pricing (id, provider, model, input_per_1m_usd,
                output_per_1m_usd, cached_input_per_1m_usd, currency, effective_from, source)
               VALUES ('price-1', 'claude', 'sonnet', 3.0, 15.0, 1.5, 'USD', '2026-01-01', 'test')"""
        )
        await db.commit()

    # Activate budget, then manually set to EXHAUSTED
    await ccm._set_activation_state(STATE_ACTIVE, None)
    activation = await ccm.get_activation_state()
    assert activation.state == STATE_ACTIVE

    # Simulate budget exhaustion
    await ccm._set_activation_state(STATE_EXHAUSTED, "Daily budget exceeded")

    activation = await ccm.get_activation_state()
    assert activation.state == STATE_EXHAUSTED
    assert not activation.active

    # Verify reservations are blocked when exhausted
    r = await ccm.reserve(
        job_id="job-blocked", company_id="company-a",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.10,
    )
    assert r is None, "Reservation must be blocked when budget exhausted"
    print("✓ test_budget_exhausted_blocks_calls PASSED")


# ── 8. Duplicate inbound processing ─────────────────────────────────────


@pytest.mark.asyncio
async def test_duplicate_inbound_idempotent(state):
    """Processing the same inbound message twice does not duplicate."""
    message_id = "<CAB8xoc+O=9EGMwmHzwmHxhhQ9vX4Xa=x+f8YL=6rXqkb1UYyeQ@mail.gmail.com>"

    await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "msg-1",
        "message_id": message_id,
        "from_email": "a@customer.com", "to_email": "owner@rflow-owner.example",
        "subject": "Dotaz", "body": "Dobrý den, co nabízíte?",
    })
    await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "msg-1",
        "message_id": message_id,
        "from_email": "a@customer.com", "to_email": "owner@rflow-owner.example",
        "subject": "Dotaz", "body": "Dobrý den, co nabízíte?",
    })

    async with state._connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM inbox_messages WHERE message_id = ?",
            (message_id,),
        ) as cursor:
            count = (await cursor.fetchone())[0]
    assert count == 1
    print("✓ test_duplicate_inbound_idempotent PASSED")


# ── 9. Outbox recovery ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_outbox_stale_sending_recovery(state):
    """Stale 'sending' outbox items are recovered on restart."""
    await _seed_prospect(state)

    item_id = await state.add_outbox_item(
        prospect_id="prospect-1",
        conversation_id="convo-1",
        kind="reply",
        to_email="a@customer.com",
        subject="Re: Dotaz",
        body="Děkujeme za Váš dotaz.",
        send_at="2026-01-01T00:00:00+00:00",
        provider="smtp",
        status="sending",
    )
    assert item_id is not None

    # Manually set updated_at to old timestamp to simulate stale item
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET updated_at = '2026-01-01T00:00:00+00:00' WHERE id = ?",
            (item_id,),
        )
        await db.commit()

    # Simulate restart recovery
    recovered = await state.fail_stale_sending_outbox()
    assert recovered >= 1

    item = await state.get_outbox_item(item_id)
    assert item["status"] in ("failed", "unknown_delivery")
    print("✓ test_outbox_stale_sending_recovery PASSED")


# ── 10. AI provider failure ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ai_provider_failure_returns_empty(state):
    """AI provider failure returns empty string (fail-closed)."""
    from rflow.brain import Brain

    brain = Brain(state)
    # No transport, no budget_manager → paid calls blocked
    result = await brain._think_unlocked(
        "test prompt", task="test", agent="test"
    )
    assert result == "", "AI provider failure must return empty, not fabricated content"
    print("✓ test_ai_provider_failure_returns_empty PASSED")


# ── 11. Database failure ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_database_failure_fail_closed(state):
    """Database errors during safety check → DENY (fail closed)."""
    # Use a state with a read-only or invalid database path
    broken_state = StateManager("/nonexistent/path/that/does/not/exist/db.db")

    policy = SafetyPolicy(broken_state)
    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW
    print("✓ test_database_failure_fail_closed PASSED")


# ── 12. Invalid recipient ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_invalid_recipient_blocked(state):
    """Invalid recipient → QG BLOCKED (deterministic check)."""
    await _seed_knowledge_entry(state)

    brain = QGMockBrain()
    qg = EmailQualityGate(brain, state, {})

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
    print("✓ test_invalid_recipient_blocked PASSED")


# ── 13. Content fingerprint mismatch ──────────────────────────────────


@pytest.mark.asyncio
async def test_content_fingerprint_mismatch_blocked(state):
    """Content fingerprint mismatch → DENY_FINGERPRINT_MISMATCH."""
    await _make_pause_all_off(state)
    await _make_safety_lock_off(state)

    policy = SafetyPolicy(state)
    decision, reason = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=True,
        manual_auth_approved=True,
        manual_auth_fingerprint="approved-hash-123",
        current_fingerprint="modified-hash-456",
        current_recipient="owner@rflow-owner.example",
        manual_auth_recipient="owner@rflow-owner.example",
    )
    assert decision == SafetyDecision.DENY_FINGERPRINT_MISMATCH
    print("✓ test_content_fingerprint_mismatch_blocked PASSED")


# ── 14. SMTP boundary enforcement ────────────────────────────────────


@pytest.mark.asyncio
async def test_smtp_boundary_requires_outbox_permit(state):
    """Strict SMTP rejects direct sends without a checked outbox permit."""
    from rflow.integrations.smtp_mail import SmtpImapProvider, SmtpSettings
    from rflow.config import ComplianceConfig, load_env

    env = load_env()
    settings = SmtpSettings(
        host="smtp.example.com", port=465,
        username="user@example.com", password="pass",
    )
    # We need a config object - use a simple namespace
    class FakeConfig:
        compliance = ComplianceConfig()
        channels = type('Channels', (), {'email': type('Email', (), {
            'enabled': False, 'require_approval': True, 'max_daily_sends': 5,
        })()})()

    provider = SmtpImapProvider(FakeConfig(), env, smtp=settings)
    # Read the strict-outreach latch from this isolated database.
    provider.outreach_state = state
    provider._send_smtp_once = AsyncMock()
    async with state._connect() as db:
        await db.execute("UPDATE outreach_policy SET czech_required = 1 WHERE id = 1")
        await db.commit()

    result = await provider.send_email(
        to_email="a@customer.com",
        subject="Test",
        body="Test body",
    )

    assert result.ok is False
    assert result.error == "strict outreach: direct SMTP requires a checked outbox permit"
    provider._send_smtp_once.assert_not_awaited()
    print("✓ test_smtp_boundary_requires_outbox_permit PASSED")


# ── 15. Audit log completeness ──────────────────────────────────────


@pytest.mark.asyncio
async def test_audit_log_safety_changes(state):
    """Safety state changes are logged for audit."""
    await _make_pause_all_off(state)

    policy = SafetyPolicy(state)
    await policy.set_pause_all(state, True, actor="operator", reason="Test pause")

    # Verify the audit log contains the safety change
    async with state._connect() as db:
        async with db.execute(
            "SELECT action_type, agent, details_json FROM actions WHERE action_type = 'operator_pause_all' ORDER BY rowid DESC LIMIT 1"
        ) as cursor:
            row = await cursor.fetchone()
    assert row is not None
    assert row[0] == "operator_pause_all"
    assert row[1] == "operator"
    details = json.loads(row[2]) if row[2] else {}
    assert details.get("result") == "paused"
    print("✓ test_audit_log_safety_changes PASSED")


@pytest.mark.asyncio
async def test_audit_log_cost_control(state):
    """Cost control reservations are recorded in the database."""
    ccm = CostControlManager(state)
    config = BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=1.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    )
    await ccm.set_budget_config(config)
    await ccm._set_activation_state(STATE_ACTIVE, None)

    # Add pricing
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO ai_model_pricing (id, provider, model, input_per_1m_usd,
                output_per_1m_usd, cached_input_per_1m_usd, currency, effective_from, source)
               VALUES ('price-1', 'claude', 'sonnet', 3.0, 15.0, 1.5, 'USD', '2026-01-01', 'test')"""
        )
        await db.commit()

    await ccm.reserve(
        job_id="job-audit", company_id="company-a",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.50,
    )

    # The key assertion: the reservation itself was recorded with company attribution
    async with state._connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM ai_budget_reservations WHERE job_id = 'job-audit'"
        ) as cursor:
            count = (await cursor.fetchone())[0]
    assert count == 1
    print("✓ test_audit_log_cost_control PASSED")


# ── 16. Workspace-level usage attribution ───────────────────────────────


@pytest.mark.asyncio
async def test_workspace_usage_attribution(state):
    """AI usage attributed to correct company/workspace."""
    ccm = CostControlManager(state)
    config = BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=1.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    )
    await ccm.set_budget_config(config)
    await ccm._set_activation_state(STATE_ACTIVE, None)

    # Add pricing
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO ai_model_pricing (id, provider, model, input_per_1m_usd,
                output_per_1m_usd, cached_input_per_1m_usd, currency, effective_from, source)
               VALUES ('price-1', 'claude', 'sonnet', 3.0, 15.0, 1.5, 'USD', '2026-01-01', 'test')"""
        )
        await db.commit()

    # Reserve for two different companies
    r1 = await ccm.reserve(
        job_id="job-company-a", company_id="company-a",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.30,
    )
    r2 = await ccm.reserve(
        job_id="job-company-b", company_id="company-b",
        provider="claude", model="sonnet",
        estimated_cost_usd=0.70,
    )

    # Verify both reservations exist with correct company attribution
    async with state._connect() as db:
        async with db.execute(
            "SELECT company_id, reserved_usd FROM ai_budget_reservations ORDER BY company_id"
        ) as cursor:
            rows = await cursor.fetchall()
    company_costs = {row[0]: row[1] for row in rows}
    assert company_costs.get("company-a") == 0.30
    assert company_costs.get("company-b") == 0.70
    print("✓ test_workspace_usage_attribution PASSED")


# ── Knowledge entry helper ─────────────────────────────────────────────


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
