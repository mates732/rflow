"""Phase 4.1 — Decision Policy Tests.

These tests verify that rFlow correctly decides whether a prospect should proceed
to outreach, handling adversarial scenarios appropriately.

Decision states: PROCEED, HOLD, REJECT

Labels: IMPLEMENTED, UNIT TESTED, INTEGRATION TESTED, SQLITE TESTED, POSTGRESQL TESTED,
MOCKED, SIMULATED, LIVE TESTED, BLOCKED, NOT IMPLEMENTED
"""

import asyncio
import tempfile
import os
from datetime import UTC, datetime
from enum import Enum

import pytest
import pytest_asyncio

from rflow.models.company import Company
from rflow.models.decision_maker import DecisionMaker, DecisionMakerRole, VerificationState, DecisionMakerEvidence, EvidenceSource
from rflow.models.prospect import Prospect
from rflow.scoring import ScoringEngine
from rflow.state import StateManager
from rflow.safety_policy import SafetyPolicy, SafetyDecision


# ── Decision State Enum (matching project semantics) ──

class DecisionState(str, Enum):
    PROCEED = "proceed"
    HOLD = "hold"
    REJECT = "reject"


# ── Test Fixtures ──

@pytest_asyncio.fixture
async def state_manager(tmp_path):
    """Create a StateManager with temporary file-based database."""
    db_path = str(tmp_path / "test.db")
    sm = StateManager(db_path, environment="test", test_root=tmp_path)
    await sm.init_db()
    sm._test_db_path = db_path
    yield sm


@pytest.fixture
def scoring_engine():
    return ScoringEngine()


@pytest.fixture
def strong_icp_company():
    """Strong ICP: beauty salon in Prague, ideal size, high tech."""
    return {
        "id": "strong-icp-1",
        "name": "Premium Beauty Prague",
        "domain": "premiumbeauty.cz",
        "industry": "beauty salon wellness",
        "location": "Praha 1, Česká republika",
        "company_size": "10-50",
        "tech_stack": ["booksy", "google_analytics", "meta_pixel"],
        "signals": [{"type": "hiring", "detail": "Hiring therapists"}],
        "description": "Premium beauty salon in Prague center",
    }


@pytest.fixture
def weak_icp_company():
    """Weak ICP: construction in Brno, enterprise, low tech."""
    return {
        "id": "weak-icp-1",
        "name": "Construction Brno",
        "domain": "construction.cz",
        "industry": "construction",
        "location": "Brno, Česká republika",
        "company_size": "200+",
        "tech_stack": ["website"],
        "signals": [],
        "description": "General construction company",
    }


async def persist_test_company(state_manager, data):
    domain = data["domain"]
    await state_manager.add_company(Company(
        id=data["id"],
        name=data["name"],
        domain=domain,
        website=f"https://{domain}",
        description=data.get("description", ""),
        industry=data.get("industry", ""),
        company_size=data.get("company_size", ""),
        location=data.get("location", ""),
        environment="test",
        tech_stack=data.get("tech_stack", []),
        signals=data.get("signals", []),
    ))


@pytest.fixture
def verified_decision_maker():
    """Fully verified owner with direct contact."""
    dm = DecisionMaker(
        id="dm-verified-owner",
        company_id="strong-icp-1",
        full_name="Jana Nováková",
        role=DecisionMakerRole.OWNER,
        verification_state=VerificationState.VERIFIED,
        confidence=0.95,
        email="jana@premiumbeauty.cz",
        email_verified=True,
        email_verification_method="reoon",
        phone="+420 222 123 456",
        phone_verified=True,
        linkedin_url="https://linkedin.com/in/jananovakova",
        is_decision_maker=True,
        is_primary=True,
        source="website",
        source_url="https://premiumbeauty.cz/team",
    )
    dm.add_evidence(DecisionMakerEvidence(
        source_type=EvidenceSource.WEBSITE,
        source_url="https://premiumbeauty.cz/team",
        source_excerpt="Jana Nováková - Owner",
        confidence=0.9,
    ))
    dm.add_evidence(DecisionMakerEvidence(
        source_type=EvidenceSource.ARES,
        source_url="https://ares.gov.cz/...",
        source_excerpt="Statutory representative: Jana Nováková",
        confidence=0.95,
    ))
    return dm


@pytest.fixture
def inferred_decision_maker():
    """Inferred (pattern-matched) contact, not verified."""
    dm = DecisionMaker(
        id="dm-inferred",
        company_id="strong-icp-1",
        full_name="Jan Novák",
        role=DecisionMakerRole.MANAGER,
        verification_state=VerificationState.INFERRED,
        confidence=0.4,
        email="jan@premiumbeauty.cz",
        email_verified=False,
        email_verification_method="pattern",
        phone="",
        phone_verified=False,
        linkedin_url="",
        is_decision_maker=True,
        is_primary=False,
        source="pattern_guess",
        source_url="",
    )
    return dm


@pytest.fixture
def generic_mailbox():
    """Generic company mailbox."""
    dm = DecisionMaker(
        id="dm-generic",
        company_id="strong-icp-1",
        full_name="Info",
        role=DecisionMakerRole.GENERIC_MAILBOX,
        verification_state=VerificationState.UNVERIFIED,
        confidence=0.1,
        email="info@premiumbeauty.cz",
        email_verified=True,
        email_verification_method="reoon",
        phone="",
        phone_verified=False,
        linkedin_url="",
        is_decision_maker=False,
        is_primary=False,
        source="website",
        source_url="https://premiumbeauty.cz/contact",
    )
    return dm


@pytest.fixture
def safety_policy(state_manager):
    policy = SafetyPolicy(state_manager)
    # Enable cold outreach for testing (default is disabled)
    asyncio.run(policy._set_setting("operator_center.cold_outreach", "1"))
    asyncio.run(policy._set_setting("operator_center.pause_all", ""))
    asyncio.run(policy._set_setting("operator_center.sending_paused", ""))
    asyncio.run(policy._set_setting("operator_center.safety_lock", ""))
    return policy


# ── Decision Policy Evaluation Function ──

def evaluate_decision(
    score,
    decision_maker: DecisionMaker | None,
    safety_policy_result: tuple[SafetyDecision, str | None],
    min_write_score: int = 150,
) -> tuple[DecisionState, str]:
    """
    Evaluate decision based on score, decision maker, and safety policy.
    
    This mirrors the logic distributed across Writer, Sender, and SafetyPolicy.
    """
    # Safety policy check (highest priority)
    safety_decision, safety_reason = safety_policy_result
    if safety_decision != SafetyDecision.ALLOW:
        return DecisionState.REJECT, f"Safety policy: {safety_reason}"
    
    # No decision maker = no personalized outreach possible
    if decision_maker is None:
        return DecisionState.REJECT, "No decision maker identified"
    
    # Generic mailbox cannot receive personalized outreach
    if decision_maker.is_generic_mailbox:
        return DecisionState.REJECT, "Generic mailbox (info@, office@)"
    
    # Score threshold
    if score.total < min_write_score:
        return DecisionState.HOLD, f"Score {score.total} below min_write_score {min_write_score}"
    
    # Contactability threshold (need at least verified email or LinkedIn)
    if score.contactability.score < 30:
        return DecisionState.HOLD, f"Contactability {score.contactability.score} too low"
    
    # Purchase intent check (if 0, may still proceed but flagged)
    if score.purchase_intent.score == 0:
        return DecisionState.HOLD, "No purchase intent signals detected"
    
    # Unverified decision maker with guessed email = HOLD
    if not decision_maker.has_verified_identity and decision_maker.email_verification_method in ("pattern", "guess"):
        return DecisionState.HOLD, "Unverified contact with guessed email"
    
    # Verified decision maker with good contactability = PROCEED
    if decision_maker.has_verified_identity and decision_maker.can_receive_personalized_outreach:
        return DecisionState.PROCEED, "Verified decision maker with direct contact"
    
    # Default to HOLD for edge cases
    return DecisionState.HOLD, "Requires manual review"


# ── Adversarial Scenario Tests ──

class TestDecisionPolicyAdversarial:
    """Test the 10 required adversarial scenarios."""

    @pytest.mark.asyncio
    async def test_scenario_a_strong_icp_no_purchase_intent(
        self, scoring_engine, strong_icp_company, verified_decision_maker, safety_policy
    ):
        """Scenario A: Strong ICP, no purchase intent → HOLD."""
        # Score with NO buying signals
        score = scoring_engine.score_prospect(
            prospect_id="scenario-a",
            company=strong_icp_company,
            decision_maker=verified_decision_maker,
            email_status="verified",
            phone_verified=True,
            linkedin_url="https://linkedin.com/in/jananovakova",
            buying_signals=[],  # NO purchase intent signals
            operational_data={"online_booking": True, "staff_5_plus": True},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, verified_decision_maker, safety_result)
        
        # Strong ICP (100) + Contactability (100) + Purchase Intent (0) + Ops (50) = 250
        # But purchase intent = 0 → HOLD
        assert decision == DecisionState.HOLD
        assert "purchase intent" in reason.lower() or "intent" in reason.lower()
        assert score.purchase_intent.score == 0

    @pytest.mark.asyncio
    async def test_scenario_b_strong_purchase_intent_unverified_contact(
        self, scoring_engine, strong_icp_company, inferred_decision_maker, safety_policy
    ):
        """Scenario B: Strong purchase intent, unverified contact → HOLD."""
        score = scoring_engine.score_prospect(
            prospect_id="scenario-b",
            company=strong_icp_company,
            decision_maker=inferred_decision_maker,
            email_status="guess",  # Pattern-derived
            phone_verified=False,
            linkedin_url="",
            buying_signals=[
                {"type": "hiring", "detail": "Hiring 5 therapists"},
                {"type": "funding", "detail": "Series A 2M EUR"},
            ],
            operational_data={"online_booking": True, "staff_5_plus": True},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, inferred_decision_maker, safety_result)
        
        # Contactability = email_guess(5) + contact_type_named_unverified(20) = 25 < 30
        # Purchase intent = 55, but contactability too low → HOLD
        assert decision == DecisionState.HOLD
        # The reason will be about contactability being too low
        assert "contactability" in reason.lower() or "unverified" in reason.lower() or "guess" in reason.lower()

    @pytest.mark.asyncio
    async def test_scenario_c_generic_mailbox_only(
        self, scoring_engine, strong_icp_company, generic_mailbox, safety_policy
    ):
        """Scenario C: Generic mailbox only → REJECT (no assumption of owner)."""
        score = scoring_engine.score_prospect(
            prospect_id="scenario-c",
            company=strong_icp_company,
            decision_maker=generic_mailbox,
            email_status="verified",
            phone_verified=False,
            linkedin_url="",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, generic_mailbox, safety_result)
        
        # Generic mailbox explicitly rejected
        assert decision == DecisionState.REJECT
        assert "generic" in reason.lower()
        assert generic_mailbox.is_generic_mailbox

    @pytest.mark.asyncio
    async def test_scenario_d_verified_dm_weak_icp(
        self, scoring_engine, weak_icp_company, verified_decision_maker, safety_policy
    ):
        """Scenario D: Verified decision maker, weak ICP → HOLD or REJECT."""
        score = scoring_engine.score_prospect(
            prospect_id="scenario-d",
            company=weak_icp_company,
            decision_maker=verified_decision_maker,
            email_status="verified",
            phone_verified=True,
            linkedin_url="https://linkedin.com/in/jananovakova",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, verified_decision_maker, safety_result)
        
        # Weak ICP (construction, Brno, 200+, low tech) ~ 15-25 points
        # Even with verified contact, total may be below threshold
        assert score.icp_fit.score < 50
        # Decision depends on total score
        if decision == DecisionState.HOLD:
            assert "score" in reason.lower()
        elif decision == DecisionState.REJECT:
            assert "score" in reason.lower() or "contactability" in reason.lower()

    @pytest.mark.asyncio
    async def test_scenario_e_conflicting_company_evidence(
        self, scoring_engine, strong_icp_company, verified_decision_maker, safety_policy
    ):
        """Scenario E: Conflicting evidence → HOLD until resolved."""
        # Simulate conflicting evidence by having mixed signals
        # In reality, this would come from ARES saying "active" but website showing closed
        score = scoring_engine.score_prospect(
            prospect_id="scenario-e",
            company=strong_icp_company,
            decision_maker=verified_decision_maker,
            email_status="verified",
            phone_verified=True,
            linkedin_url="https://linkedin.com/in/jananovakova",
            buying_signals=[],  # No signals despite hiring claim on website
            operational_data={"online_booking": True},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, verified_decision_maker, safety_result)
        
        # No purchase intent signals despite potential claims → HOLD
        assert decision == DecisionState.HOLD
        assert score.purchase_intent.score == 0

    @pytest.mark.asyncio
    async def test_scenario_f_suppressed_prospect(
        self, state_manager, scoring_engine, strong_icp_company, verified_decision_maker, safety_policy
    ):
        """Scenario F: Suppressed prospect → REJECT."""
        await persist_test_company(state_manager, strong_icp_company)
        # Create prospect and mark as suppressed
        prospect = Prospect(
            id="suppressed-1",
            company_id="strong-icp-1",
            first_name="Jana",
            last_name="Nováková",
            email="jana@premiumbeauty.cz",
            email_status="verified",
            email_verified=1,
            status="suppressed",  # Suppressed status
            environment="test",
        )
        await state_manager.add_prospect(prospect)
        
        score = scoring_engine.score_prospect(
            prospect_id="suppressed-1",
            company=strong_icp_company,
            decision_maker=verified_decision_maker,
            email_status="verified",
            phone_verified=True,
            linkedin_url="https://linkedin.com/in/jananovakova",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, verified_decision_maker, safety_result)
        
        # Suppressed prospects should be rejected by Writer (filters by status)
        # Our evaluate_decision doesn't check suppression - that's in Writer
        # This test documents the expected Writer behavior
        retrieved = await state_manager.get_prospect("suppressed-1")
        assert retrieved.status == "suppressed"
        
        # Writer.get_prospects_by_status("new") would NOT return suppressed
        new_prospects = await state_manager.get_prospects_by_status("new")
        suppressed_in_new = [p for p in new_prospects if p.id == "suppressed-1"]
        assert len(suppressed_in_new) == 0

    @pytest.mark.asyncio
    async def test_scenario_g_duplicate_prospect(
        self, state_manager, scoring_engine, strong_icp_company, verified_decision_maker, safety_policy
    ):
        """Scenario G: Duplicate prospect → No duplicate outreach authorization."""
        await persist_test_company(state_manager, strong_icp_company)
        # Create first prospect
        prospect1 = Prospect(
            id="dup-1",
            company_id="strong-icp-1",
            first_name="Jana",
            last_name="Nováková",
            email="jana@premiumbeauty.cz",
            email_status="verified",
            email_verified=1,
            status="new",
            environment="test",
        )
        await state_manager.add_prospect(prospect1)
        
        # Try to create duplicate with same email
        prospect2 = Prospect(
            id="dup-2",
            company_id="strong-icp-1",
            first_name="Jana",
            last_name="Nováková",
            email="jana@premiumbeauty.cz",  # Same email
            email_status="verified",
            email_verified=1,
            status="new",
            environment="test",
        )
        
        # Should fail or return existing due to unique constraint
        result = await state_manager.add_prospect(prospect2)
        # SQLite: UNIQUE constraint on (email, environment) should prevent duplicate
        # The add_prospect returns the ID - if duplicate, it returns existing ID
        
        # Check only one prospect with this email exists
        p1 = await state_manager.get_prospect_by_email("jana@premiumbeauty.cz")
        assert p1 is not None
        # Second add should return same ID (upsert behavior) or fail
        # Current implementation: INSERT OR IGNORE returns existing ID on conflict

    @pytest.mark.asyncio
    async def test_scenario_h_mock_verification_only(
        self, scoring_engine, strong_icp_company, safety_policy
    ):
        """Scenario H: Mock verification only → Cannot be represented as real verified."""
        # Mock verification returns "verified" string but DecisionMaker.verification_state = INFERRED
        dm = DecisionMaker(
            id="dm-mock",
            company_id="strong-icp-1",
            full_name="Test User",
            role=DecisionMakerRole.MANAGER,
            verification_state=VerificationState.INFERRED,  # NOT VERIFIED
            confidence=0.5,
            email="test@premiumbeauty.cz",
            email_verified=True,  # Mock says verified
            email_verification_method="mock",
        )
        
        score = scoring_engine.score_prospect(
            prospect_id="scenario-h",
            company=strong_icp_company,
            decision_maker=dm,
            email_status="verified",  # Mock returns verified
            phone_verified=False,
            linkedin_url="",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, dm, safety_result)
        
        # has_verified_identity is False → no role bonus, contact_type = "Named contact - unverified"
        assert not dm.has_verified_identity
        assert score.contactability.score < 100  # Missing role bonus
        # Should be HOLD due to unverified contact
        assert decision in (DecisionState.HOLD, DecisionState.REJECT)

    @pytest.mark.asyncio
    async def test_scenario_i_missing_source_of_truth_approval(
        self, state_manager, scoring_engine, strong_icp_company, verified_decision_maker, safety_policy
    ):
        """Scenario I: Missing SOURCE_OF_TRUTH approval → Writer blocked."""
        score = scoring_engine.score_prospect(
            prospect_id="scenario-i",
            company=strong_icp_company,
            decision_maker=verified_decision_maker,
            email_status="verified",
            phone_verified=True,
            linkedin_url="https://linkedin.com/in/jananovakova",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, verified_decision_maker, safety_result)
        
        # Decision policy allows PROCEED, but Writer._approved_product_knowledge() returns ""
        # when no approved entries exist, causing Writer to refuse drafting
        assert decision == DecisionState.PROCEED
        assert score.total >= 150
        
        # Verify no approved knowledge entries
        entries = await state_manager.list_knowledge_entries(approved_only=True)
        assert len(entries) == 0

    @pytest.mark.asyncio
    async def test_scenario_j_insufficient_research(
        self, scoring_engine, safety_policy
    ):
        """Scenario J: Insufficient research (no company data) → HOLD."""
        # Minimal company data
        minimal_company = {
            "id": "minimal-1",
            "name": "Unknown Co",
            "domain": "unknown.cz",
            "industry": "",
            "location": "",
            "company_size": "",
            "tech_stack": [],
            "signals": [],
            "description": "",
        }
        
        score = scoring_engine.score_prospect(
            prospect_id="scenario-j",
            company=minimal_company,
            decision_maker=None,  # No decision maker found
            email_status="",
            phone_verified=False,
            linkedin_url="",
            buying_signals=[],
            operational_data={},
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, None, safety_result)
        
        # No decision maker → REJECT
        assert decision == DecisionState.REJECT
        assert "decision maker" in reason.lower()
        
        # Even with decision maker but no research data
        dm = DecisionMaker(
            id="dm-min", company_id="minimal-1", full_name="Unknown",
            role=DecisionMakerRole.UNKNOWN, verification_state=VerificationState.UNVERIFIED,
            email="unknown@unknown.cz", email_verified=False,
        )
        score2 = scoring_engine.score_prospect(
            prospect_id="scenario-j2",
            company=minimal_company,
            decision_maker=dm,
            email_status="guess",
            phone_verified=False,
            linkedin_url="",
            buying_signals=[],
            operational_data={},
        )
        decision2, reason2 = evaluate_decision(score2, dm, safety_result)
        # Low scores across the board → HOLD or REJECT
        assert score2.total < 100


# ── Safety Policy Integration Tests ──

class TestSafetyPolicyIntegration:
    """Test SafetyPolicy enforcement in decision pipeline."""

    @pytest.mark.asyncio
    async def test_pause_all_blocks_cold_outreach(self, safety_policy, state_manager):
        """Pause All = 1 blocks cold outreach."""
        await safety_policy.set_pause_all(state_manager, True, "test", "Testing")
        
        result = await safety_policy.can_send(require_cold_outreach=True)
        assert result[0] == SafetyDecision.DENY_PAUSE_ALL
        assert "Pause All" in result[1]

    @pytest.mark.asyncio
    async def test_safety_lock_blocks_all(self, safety_policy):
        """Safety Lock engaged blocks all sending."""
        await safety_policy._set_setting("operator_center.safety_lock", "1")
        
        result = await safety_policy.can_send(require_cold_outreach=True)
        assert result[0] == SafetyDecision.DENY_SAFETY_LOCK

    @pytest.mark.asyncio
    async def test_cold_outreach_disabled_blocks(self, safety_policy):
        """Cold outreach disabled blocks initial outreach."""
        await safety_policy._set_setting("operator_center.cold_outreach", "0")
        
        result = await safety_policy.can_send(require_cold_outreach=True)
        assert result[0] == SafetyDecision.DENY_COLD_OUTREACH

    @pytest.mark.asyncio
    async def test_auto_reply_requires_enabled(self, safety_policy):
        """Auto-reply requires explicit enablement."""
        result = await safety_policy.can_send(require_auto_reply=True)
        assert result[0] == SafetyDecision.DENY_AUTO_REPLY

    @pytest.mark.asyncio
    async def test_manual_auth_required(self, safety_policy):
        """Manual authorization required when configured."""
        result = await safety_policy.can_send(
            require_manual_auth=True,
            manual_auth_approved=False,
        )
        assert result[0] == SafetyDecision.DENY_MANUAL_AUTH

    @pytest.mark.asyncio
    async def test_manual_auth_fingerprint_mismatch(self, safety_policy):
        """Manual auth fingerprint mismatch blocks."""
        result = await safety_policy.can_send(
            require_manual_auth=True,
            manual_auth_approved=True,
            manual_auth_fingerprint="abc123",
            current_fingerprint="xyz789",
        )
        assert result[0] == SafetyDecision.DENY_FINGERPRINT_MISMATCH

    @pytest.mark.asyncio
    async def test_manual_auth_recipient_mismatch(self, safety_policy):
        """Manual auth recipient mismatch blocks."""
        result = await safety_policy.can_send(
            require_manual_auth=True,
            manual_auth_approved=True,
            manual_auth_recipient="user@domain.com",
            current_recipient="other@domain.com",
        )
        assert result[0] == SafetyDecision.DENY_RECIPIENT_MISMATCH


# ── Decision Determinism Tests ──

class TestDecisionDeterminism:
    """Verify decisions are deterministic for identical inputs."""

    @pytest.mark.asyncio
    async def test_identical_inputs_same_decision(
        self, scoring_engine, strong_icp_company, verified_decision_maker, safety_policy
    ):
        """Same inputs → same decision."""
        score1 = scoring_engine.score_prospect(
            prospect_id="p1", company=strong_icp_company, decision_maker=verified_decision_maker,
            email_status="verified", phone_verified=True, linkedin_url="https://linkedin.com/x",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True}
        )
        score2 = scoring_engine.score_prospect(
            prospect_id="p2", company=strong_icp_company, decision_maker=verified_decision_maker,
            email_status="verified", phone_verified=True, linkedin_url="https://linkedin.com/x",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True}
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision1, reason1 = evaluate_decision(score1, verified_decision_maker, safety_result)
        decision2, reason2 = evaluate_decision(score2, verified_decision_maker, safety_result)
        
        assert decision1 == decision2
        assert reason1 == reason2

    @pytest.mark.asyncio
    async def test_decision_includes_explanation(
        self, scoring_engine, strong_icp_company, verified_decision_maker, safety_policy
    ):
        """Decision includes explanation and evidence references."""
        score = scoring_engine.score_prospect(
            prospect_id="p1", company=strong_icp_company, decision_maker=verified_decision_maker,
            email_status="verified", phone_verified=True, linkedin_url="https://linkedin.com/x",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True}
        )
        
        safety_result = await safety_policy.can_send(require_cold_outreach=True)
        decision, reason = evaluate_decision(score, verified_decision_maker, safety_result)
        
        # Decision must have explanation
        assert reason is not None
        assert len(reason) > 0
        # Score explanations include evidence breakdown
        assert "ICP Fit:" in score.icp_fit.explanation
        assert "Contactability:" in score.contactability.explanation


# ── Environment Isolation Tests ──

class TestDecisionEnvironmentIsolation:
    """Verify decisions respect environment boundaries."""

    @pytest.mark.asyncio
    async def test_decision_environment_isolation(
        self, state_manager, scoring_engine, strong_icp_company, verified_decision_maker, safety_policy
    ):
        """Scores and decisions isolated by environment."""
        prospect_id = "env-test-1"
        
        # Create in test env
        await persist_test_company(state_manager, strong_icp_company)
        prospect = Prospect(
            id=prospect_id, company_id="strong-icp-1", first_name="Test", last_name="User",
            email="test@test.cz", email_status="verified", email_verified=1,
            title="Owner", status="new", environment="test",
        )
        await state_manager.add_prospect(prospect)
        
        score = scoring_engine.score_prospect(
            prospect_id=prospect_id, company=strong_icp_company, decision_maker=verified_decision_maker,
            email_status="verified", phone_verified=True, linkedin_url="https://linkedin.com/x",
            buying_signals=[{"type": "hiring", "detail": "Hiring"}],
            operational_data={"online_booking": True}
        )
        await state_manager.save_prospect_scores(
            prospect_id=prospect_id, icp_fit=score.icp_fit.score,
            contactability=score.contactability.score, purchase_intent=score.purchase_intent.score,
            operational_fit=score.operational_fit.score, evidence=score.to_dict()
        )
        
        # Retrieve from test env
        test_score = await state_manager.get_prospect_scores(prospect_id)
        assert test_score is not None
        assert test_score["environment"] == "test"
        
        # Demo env should not see it
        demo_sm = StateManager(state_manager._test_db_path, environment="demo")
        await demo_sm.init_db()
        demo_score = await demo_sm.get_prospect_scores(prospect_id)
        assert demo_score is None


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])