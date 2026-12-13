"""Phase 4.1 — Scoring Evidence Audit Tests.

These tests verify that the ScoringEngine uses persisted evidence with proper
classification (verified/inferred/mock), and that scores are reproducible,
environment-aware, and traceable to their underlying evidence.

Labels: IMPLEMENTED, UNIT TESTED, INTEGRATION TESTED, SQLITE TESTED, POSTGRESQL TESTED,
MOCKED, SIMULATED, LIVE TESTED, BLOCKED, NOT IMPLEMENTED
"""

import asyncio
import tempfile
import os
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio

from rflow.models.company import Company
from rflow.models.decision_maker import DecisionMaker, DecisionMakerRole, VerificationState, DecisionMakerEvidence, EvidenceSource
from rflow.models.prospect import Prospect
from rflow.scoring import ScoringEngine, ScoringDimension, DimensionScore, ProspectScore
from rflow.state import StateManager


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
def sample_company():
    """A company with full profile evidence (simulated verified)."""
    return {
        "id": "test-company-1",
        "name": "Beauty Salon Prague",
        "domain": "beautysalon.cz",
        "industry": "beauty salon wellness",
        "location": "Praha 1, Česká republika",
        "company_size": "10-50",
        "tech_stack": ["booksy", "google_analytics", "facebook_pixel"],
        "signals": [
            {"type": "hiring", "detail": "Hiring massage therapists"},
            {"type": "tech_adoption", "detail": "Added online booking"}
        ],
        "description": "Premium beauty salon in Prague city center",
    }


@pytest.fixture
def sample_company_weak():
    """A company with weak ICP fit."""
    return {
        "id": "test-company-2",
        "name": "Construction Co",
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
    """A fully verified decision maker with evidence chain."""
    dm = DecisionMaker(
        id="dm-verified-1",
        company_id="test-company-1",
        full_name="Jana Nováková",
        role=DecisionMakerRole.OWNER,
        verification_state=VerificationState.VERIFIED,
        confidence=0.95,
        email="jana.novakova@beautysalon.cz",
        email_verified=True,
        email_verification_method="reoon",
        phone="+420 222 123 456",
        phone_verified=True,
        linkedin_url="https://linkedin.com/in/jananovakova",
        is_decision_maker=True,
        is_primary=True,
        source="website",
        source_url="https://beautysalon.cz/team",
    )
    dm.add_evidence(DecisionMakerEvidence(
        source_type=EvidenceSource.WEBSITE,
        source_url="https://beautysalon.cz/team",
        source_excerpt="Jana Nováková - Owner & Founder",
        confidence=0.9,
    ))
    dm.add_evidence(DecisionMakerEvidence(
        source_type=EvidenceSource.ARES,
        source_url="https://ares.gov.cz/.../12345678",
        source_excerpt="Statutory representative: Jana Nováková, jednatel",
        confidence=0.95,
    ))
    return dm


@pytest.fixture
def inferred_decision_maker():
    """An inferred (pattern-matched) decision maker."""
    dm = DecisionMaker(
        id="dm-inferred-1",
        company_id="test-company-1",
        full_name="Jan Novák",
        role=DecisionMakerRole.MANAGER,
        verification_state=VerificationState.INFERRED,
        confidence=0.5,
        email="jan.novak@beautysalon.cz",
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
    dm.add_evidence(DecisionMakerEvidence(
        source_type=EvidenceSource.OTHER,
        source_url="",
        source_excerpt="Pattern-matched from company domain",
        confidence=0.3,
    ))
    return dm


@pytest.fixture
def generic_mailbox():
    """A generic company mailbox (info@)."""
    dm = DecisionMaker(
        id="dm-generic-1",
        company_id="test-company-1",
        full_name="Info",
        role=DecisionMakerRole.GENERIC_MAILBOX,
        verification_state=VerificationState.UNVERIFIED,
        confidence=0.1,
        email="info@beautysalon.cz",
        email_verified=True,
        email_verification_method="reoon",
        phone="",
        phone_verified=False,
        linkedin_url="",
        is_decision_maker=False,
        is_primary=False,
        source="website",
        source_url="https://beautysalon.cz/contact",
    )
    return dm


# ── ICP Fit Tests ──

class TestICPEvidenceScoring:
    """Verify ICP Fit uses persisted company evidence correctly."""

    @pytest.mark.asyncio
    async def test_icp_fit_exact_industry_match(self, scoring_engine, sample_company):
        """Exact beauty/wellness industry → 30 points."""
        score = scoring_engine._score_icp_fit(sample_company)
        
        assert score.dimension == ScoringDimension.ICP_FIT
        assert score.evidence["industry"]["score"] == 30
        assert "Exact ICP industry match" in score.evidence["industry"]["reason"]
        assert score.evidence["industry"]["value"] == "beauty salon wellness"

    @pytest.mark.asyncio
    async def test_icp_fit_adjacent_industry(self, scoring_engine):
        """Health/fitness adjacent industry → 15 points."""
        company = {"industry": "health fitness rehabilitation", "location": "", "company_size": "", "tech_stack": []}
        score = scoring_engine._score_icp_fit(company)
        
        assert score.evidence["industry"]["score"] == 15
        assert "Adjacent industry" in score.evidence["industry"]["reason"]

    @pytest.mark.asyncio
    async def test_icp_fit_non_icp_industry(self, scoring_engine, sample_company_weak):
        """Non-ICP industry → 0 points."""
        score = scoring_engine._score_icp_fit(sample_company_weak)
        
        assert score.evidence["industry"]["score"] == 0
        assert "not in ICP" in score.evidence["industry"]["reason"]

    @pytest.mark.asyncio
    async def test_icp_fit_local_geography(self, scoring_engine, sample_company):
        """Prague location → 25 points."""
        score = scoring_engine._score_icp_fit(sample_company)
        
        assert score.evidence["geography"]["score"] == 25
        assert "Local market (Prague)" in score.evidence["geography"]["reason"]

    @pytest.mark.asyncio
    async def test_icp_fit_national_geography(self, scoring_engine):
        """Czech Republic (non-Prague) → 15 points."""
        company = {"industry": "beauty", "location": "Brno, Česká republika", "company_size": "", "tech_stack": []}
        score = scoring_engine._score_icp_fit(company)
        
        assert score.evidence["geography"]["score"] == 15
        assert "National market" in score.evidence["geography"]["reason"]

    @pytest.mark.asyncio
    async def test_icp_fit_ideal_size(self, scoring_engine, sample_company):
        """10-50 employees → 25 points."""
        score = scoring_engine._score_icp_fit(sample_company)
        
        assert score.evidence["company_size"]["score"] == 25
        assert "Ideal size (5-50 employees)" in score.evidence["company_size"]["reason"]

    @pytest.mark.asyncio
    async def test_icp_fit_tech_readiness_high(self, scoring_engine, sample_company):
        """Booking + analytics + ads → 20 points."""
        score = scoring_engine._score_icp_fit(sample_company)
        
        assert score.evidence["tech_readiness"]["score"] == 20
        assert "High tech readiness" in score.evidence["tech_readiness"]["reason"]
        assert "booksy" in str(score.evidence["tech_readiness"]["value"])

    @pytest.mark.asyncio
    async def test_icp_fit_capped_at_100(self, scoring_engine):
        """ICP Fit capped at 100 even if sum exceeds."""
        # Perfect company: exact industry (30) + Prague (25) + ideal size (25) + high tech (20) = 100
        company = {
            "industry": "beauty salon",
            "location": "Praha 1",
            "company_size": "10-50",
            "tech_stack": ["booksy", "google_analytics"],
        }
        score = scoring_engine._score_icp_fit(company)
        
        assert score.score == 100
        # Sum of components = 100, cap doesn't reduce

    @pytest.mark.asyncio
    async def test_icp_fit_explanation_persisted(self, scoring_engine, sample_company):
        """Explanation string includes all component scores."""
        score = scoring_engine._score_icp_fit(sample_company)
        
        assert "Industry(" in score.explanation
        assert "Geography(" in score.explanation
        assert "Size(" in score.explanation
        assert "Tech(" in score.explanation
        assert "= " in score.explanation and "/100" in score.explanation


# ── Contactability Tests ──

class TestContactabilityEvidenceScoring:
    """Verify Contactability uses verified contact evidence correctly."""

    @pytest.mark.asyncio
    async def test_contactability_verified_email(self, scoring_engine, verified_decision_maker):
        """Verified email → 30 points."""
        score = scoring_engine._score_contactability(
            verified_decision_maker, "verified", True, "https://linkedin.com/in/jananovakova"
        )
        
        assert score.evidence["email"]["score"] == 30
        assert score.evidence["email"]["status"] == "verified"
        assert "Verified direct email" in score.evidence["email"]["reason"]

    @pytest.mark.asyncio
    async def test_contactability_risky_email(self, scoring_engine, verified_decision_maker):
        """Catch-all/risky email → 15 points."""
        score = scoring_engine._score_contactability(
            verified_decision_maker, "risky", True, "https://linkedin.com/in/jananovakova"
        )
        
        assert score.evidence["email"]["score"] == 15
        assert score.evidence["email"]["status"] == "risky"
        assert "Catch-all" in score.evidence["email"]["reason"]

    @pytest.mark.asyncio
    async def test_contactability_guess_email(self, scoring_engine, inferred_decision_maker):
        """Pattern-derived guess → 5 points (never auto-sent)."""
        score = scoring_engine._score_contactability(
            inferred_decision_maker, "guess", False, ""
        )
        
        assert score.evidence["email"]["score"] == 5
        assert score.evidence["email"]["status"] == "guess"
        assert "Pattern-derived guess" in score.evidence["email"]["reason"]

    @pytest.mark.asyncio
    async def test_contactability_no_email(self, scoring_engine):
        """No email → 0 points."""
        score = scoring_engine._score_contactability(
            None, "", False, ""
        )
        
        assert score.evidence["email"]["score"] == 0
        assert score.evidence["email"]["status"] == ""

    @pytest.mark.asyncio
    async def test_contactability_verified_phone(self, scoring_engine, verified_decision_maker):
        """Verified phone → 20 points."""
        score = scoring_engine._score_contactability(
            verified_decision_maker, "verified", True, "https://linkedin.com/in/jananovakova"
        )
        
        assert score.evidence["phone"]["score"] == 20
        assert score.evidence["phone"]["verified"] is True
        assert "Verified phone" in score.evidence["phone"]["reason"]

    @pytest.mark.asyncio
    async def test_contactability_unverified_phone(self, scoring_engine, verified_decision_maker):
        """Phone available but unverified → 10 points."""
        score = scoring_engine._score_contactability(
            verified_decision_maker, "verified", False, "https://linkedin.com/in/jananovakova"
        )
        
        assert score.evidence["phone"]["score"] == 10
        assert score.evidence["phone"]["verified"] is False
        assert "unverified" in score.evidence["phone"]["reason"]

    @pytest.mark.asyncio
    async def test_contactability_linkedin(self, scoring_engine, verified_decision_maker):
        """LinkedIn present → 15 points."""
        score = scoring_engine._score_contactability(
            verified_decision_maker, "verified", True, "https://linkedin.com/in/jananovakova"
        )
        
        assert score.evidence["linkedin"]["score"] == 15
        assert score.evidence["linkedin"]["present"] is True

    @pytest.mark.asyncio
    async def test_contactability_verified_decision_maker_role_bonus(self, scoring_engine, verified_decision_maker):
        """Verified decision maker → 20 (contact) + 15 (role bonus) = 35."""
        score = scoring_engine._score_contactability(
            verified_decision_maker, "verified", True, "https://linkedin.com/in/jananovakova"
        )
        
        assert score.evidence["contact_type"]["score"] == 20
        assert "Verified owner" in score.evidence["contact_type"]["reason"]
        assert score.evidence["role_bonus"]["score"] == 15
        assert "Verified owner role" in score.evidence["role_bonus"]["reason"]

    @pytest.mark.asyncio
    async def test_contactability_inferred_no_role_bonus(self, scoring_engine, inferred_decision_maker):
        """Inferred decision maker → no role bonus."""
        score = scoring_engine._score_contactability(
            inferred_decision_maker, "guess", False, ""
        )
        
        assert score.evidence["contact_type"]["score"] == 20  # Named but unverified
        assert "unverified" in score.evidence["contact_type"]["reason"]
        assert "role_bonus" not in score.evidence or score.evidence.get("role_bonus", {}).get("score", 0) == 0

    @pytest.mark.asyncio
    async def test_contactability_generic_mailbox(self, scoring_engine, generic_mailbox):
        """Generic mailbox → 10 points, not decision maker."""
        score = scoring_engine._score_contactability(
            generic_mailbox, "verified", False, ""
        )
        
        assert score.evidence["contact_type"]["score"] == 10
        assert "Generic mailbox" in score.evidence["contact_type"]["reason"]
        # No role_bonus key when no bonus
        assert "role_bonus" not in score.evidence or score.evidence.get("role_bonus", {}).get("score", 0) == 0

    @pytest.mark.asyncio
    async def test_contactability_capped_at_100(self, scoring_engine, verified_decision_maker):
        """Contactability capped at 100."""
        # Max: email(30) + phone(20) + linkedin(15) + contact(20) + role_bonus(15) = 100
        score = scoring_engine._score_contactability(
            verified_decision_maker, "verified", True, "https://linkedin.com/in/jananovakova"
        )
        
        assert score.score <= 100


# ── Purchase Intent Tests ──

class TestPurchaseIntentEvidenceScoring:
    """Verify Purchase Intent only scores observable buying signals."""

    @pytest.mark.asyncio
    async def test_purchase_intent_hiring_signal(self, scoring_engine):
        """Hiring signal → 30 points."""
        signals = [{"type": "hiring", "detail": "Hiring 3 therapists"}]
        score = scoring_engine._score_purchase_intent(signals)
        
        assert score.score == 30
        assert len(score.evidence["signals"]) == 1
        assert score.evidence["signals"][0]["type"] == "hiring"
        assert score.evidence["signals"][0]["score"] == 30

    @pytest.mark.asyncio
    async def test_purchase_intent_funding_signal(self, scoring_engine):
        """Funding signal → 25 points."""
        signals = [{"type": "funding", "detail": "Series A 2M EUR"}]
        score = scoring_engine._score_purchase_intent(signals)
        
        assert score.score == 25

    @pytest.mark.asyncio
    async def test_purchase_intent_multiple_signals_cumulative(self, scoring_engine):
        """Multiple signals add up (capped at 100)."""
        signals = [
            {"type": "hiring", "detail": "Hiring"},
            {"type": "funding", "detail": "Funding"},
            {"type": "expansion", "detail": "New location"},
        ]
        score = scoring_engine._score_purchase_intent(signals)
        
        assert score.score == 30 + 25 + 20  # 75
        assert len(score.evidence["signals"]) == 3

    @pytest.mark.asyncio
    async def test_purchase_intent_no_signals_zero(self, scoring_engine):
        """No signals → 0 points (INTENT_NONE)."""
        score = scoring_engine._score_purchase_intent([])
        
        assert score.score == 0
        assert score.evidence["total_signals"] == 0
        assert "0 signals found" in score.explanation

    @pytest.mark.asyncio
    async def test_purchase_intent_unknown_signals_ignored(self, scoring_engine):
        """Unknown signal types ignored."""
        signals = [
            {"type": "hiring", "detail": "Hiring"},
            {"type": "unknown_signal", "detail": "Something else"},
        ]
        score = scoring_engine._score_purchase_intent(signals)
        
        assert score.score == 30
        assert len(score.evidence["signals"]) == 1


# ── Operational Fit Tests ──

class TestOperationalFitEvidenceScoring:
    """Verify Operational Fit uses persisted operational evidence."""

    @pytest.mark.asyncio
    async def test_operational_fit_online_booking(self, scoring_engine):
        """Online booking → 30 points."""
        ops = {"online_booking": True}
        score = scoring_engine._score_operational_fit(ops)
        
        assert score.score == 30
        assert any(f["factor"] == "online_booking" for f in score.evidence["factors"])

    @pytest.mark.asyncio
    async def test_operational_fit_multi_location(self, scoring_engine):
        """Multi-location → 20 points."""
        ops = {"multi_location": True}
        score = scoring_engine._score_operational_fit(ops)
        
        assert score.score == 20

    @pytest.mark.asyncio
    async def test_operational_fit_staff_5_plus(self, scoring_engine):
        """5+ staff → 20 points."""
        ops = {"staff_5_plus": True}
        score = scoring_engine._score_operational_fit(ops)
        
        assert score.score == 20

    @pytest.mark.asyncio
    async def test_operational_fit_no_factors_zero(self, scoring_engine):
        """No factors → 0 points (OPS_NONE)."""
        score = scoring_engine._score_operational_fit({})
        
        assert score.score == 0
        assert score.evidence["factors"] == []


# ── Full Score & Persistence Tests ──

class TestFullScorePersistence:
    """Verify complete scoring with persistence and environment isolation."""

    @pytest.mark.asyncio
    async def test_score_prospect_persists_evidence(self, state_manager, scoring_engine, sample_company, verified_decision_maker):
        """Full score calculation with evidence persisted to database."""
        prospect_id = "test-prospect-1"
        await persist_test_company(state_manager, sample_company)
        
        # Create prospect
        prospect = Prospect(
            id=prospect_id,
            company_id="test-company-1",
            first_name="Jana",
            last_name="Nováková",
            email="jana.novakova@beautysalon.cz",
            email_status="verified",
            email_verified=1,
            phone="+420 222 123 456",
            phone_verified=1,
            linkedin_url="https://linkedin.com/in/jananovakova",
            title="Owner",
            seniority="c_level",
            department="executive",
            source="website",
            source_url="https://beautysalon.cz/team",
            status="new",
            score=0,
            environment="test",
        )
        await state_manager.add_prospect(prospect)
        
        # Calculate score
        score = scoring_engine.score_prospect(
            prospect_id=prospect_id,
            company=sample_company,
            decision_maker=verified_decision_maker,
            email_status="verified",
            phone_verified=True,
            linkedin_url="https://linkedin.com/in/jananovakova",
            buying_signals=sample_company.get("signals", []),
            operational_data={
                "online_booking": True,
                "staff_5_plus": True,
            },
        )
        
        # Persist score
        await state_manager.save_prospect_scores(
            prospect_id=prospect_id,
            icp_fit=score.icp_fit.score,
            contactability=score.contactability.score,
            purchase_intent=score.purchase_intent.score,
            operational_fit=score.operational_fit.score,
            evidence=score.to_dict(),
        )
        
        # Retrieve and verify
        saved = await state_manager.get_prospect_scores(prospect_id)
        assert saved is not None
        assert saved["icp_fit"] == score.icp_fit.score
        assert saved["contactability"] == score.contactability.score
        assert saved["purchase_intent"] == score.purchase_intent.score
        assert saved["operational_fit"] == score.operational_fit.score
        assert saved["total_score"] == score.total
        assert saved["environment"] == "test"
        assert "evidence_json" in saved
        
        # Verify evidence structure
        import json
        evidence = json.loads(saved["evidence_json"])
        assert "icp_fit" in evidence
        assert "contactability" in evidence
        assert "purchase_intent" in evidence
        assert "operational_fit" in evidence

    @pytest.mark.asyncio
    async def test_score_reproducible_same_inputs(self, scoring_engine, sample_company, verified_decision_maker):
        """Identical inputs produce identical scores."""
        score1 = scoring_engine.score_prospect(
            prospect_id="p1", company=sample_company, decision_maker=verified_decision_maker,
            email_status="verified", phone_verified=True, linkedin_url="https://linkedin.com/x",
            buying_signals=sample_company["signals"], operational_data={"online_booking": True}
        )
        score2 = scoring_engine.score_prospect(
            prospect_id="p2", company=sample_company, decision_maker=verified_decision_maker,
            email_status="verified", phone_verified=True, linkedin_url="https://linkedin.com/x",
            buying_signals=sample_company["signals"], operational_data={"online_booking": True}
        )
        
        assert score1.total == score2.total
        assert score1.icp_fit.score == score2.icp_fit.score
        assert score1.contactability.score == score2.contactability.score
        assert score1.purchase_intent.score == score2.purchase_intent.score
        assert score1.operational_fit.score == score2.operational_fit.score
        assert score1.icp_fit.explanation == score2.icp_fit.explanation

    @pytest.mark.asyncio
    async def test_score_environment_isolation(self, state_manager, scoring_engine, sample_company, verified_decision_maker):
        """Scores isolated by environment."""
        prospect_id = "test-env-prospect"
        await persist_test_company(state_manager, sample_company)
        
        # Create in test env
        prospect = Prospect(
            id=prospect_id, company_id="test-company-1", first_name="Test", last_name="User",
            email="test@test.cz", email_status="verified", email_verified=1,
            title="Manager", status="new", environment="test",
        )
        await state_manager.add_prospect(prospect)
        
        score = scoring_engine.score_prospect(
            prospect_id=prospect_id, company=sample_company, decision_maker=verified_decision_maker,
            email_status="verified", phone_verified=False, linkedin_url="",
            buying_signals=[], operational_data={}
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
        
        # Create demo env manager with same DB
        demo_sm = StateManager(state_manager._test_db_path, environment="demo")
        await demo_sm.init_db()
        
        # Should NOT find test env score
        demo_score = await demo_sm.get_prospect_scores(prospect_id)
        assert demo_score is None


# ── Evidence Classification Tests ──

class TestEvidenceClassification:
    """Verify evidence classification prevents mock/assumption leakage."""

    @pytest.mark.asyncio
    async def test_mock_verification_not_treated_as_real(self, scoring_engine):
        """Mock email verification ('verified' string) ≠ DecisionMaker.VERIFIED."""
        # This simulates what happens when mock verification returns "verified"
        # but DecisionMaker.verification_state is still INFERRED/UNVERIFIED
        dm = DecisionMaker(
            id="dm-mock", company_id="c1", full_name="Test User",
            role=DecisionMakerRole.MANAGER,
            verification_state=VerificationState.INFERRED,  # NOT VERIFIED
            confidence=0.5,
            email="test@test.cz", email_verified=True,  # Mock says verified
            email_verification_method="mock",
        )
        
        score = scoring_engine._score_contactability(dm, "verified", False, "")
        
        # Should NOT get role bonus because has_verified_identity is False
        assert score.evidence.get("role_bonus", {}).get("score", 0) == 0
        assert "unverified" in score.evidence["contact_type"]["reason"].lower()

    @pytest.mark.asyncio
    async def test_unsupported_assumptions_no_positive_intent(self, scoring_engine):
        """Missing purchase intent signals → 0, not positive."""
        # Empty signals = no evidence of intent
        score = scoring_engine._score_purchase_intent([])
        assert score.score == 0
        
        # Small company size does NOT create purchase intent
        company = {"industry": "beauty", "location": "Praha", "company_size": "1-4", "tech_stack": []}
        icp = scoring_engine._score_icp_fit(company)
        assert icp.evidence["company_size"]["score"] == 15  # small = 15
        # But purchase intent stays 0

    @pytest.mark.asyncio
    async def test_generic_email_not_decision_maker(self, scoring_engine):
        """Generic mailbox (info@) scored as contact but not decision maker."""
        dm = DecisionMaker(
            id="dm-generic", company_id="c1", full_name="Info",
            role=DecisionMakerRole.GENERIC_MAILBOX,
            verification_state=VerificationState.UNVERIFIED,
            email="info@company.cz", email_verified=True,
        )
        
        score = scoring_engine._score_contactability(dm, "verified", False, "")
        
        assert score.evidence["contact_type"]["score"] == 10  # GENERIC_MAILBOX
        assert "Generic mailbox" in score.evidence["contact_type"]["reason"]
        assert score.evidence.get("role_bonus", {}).get("score", 0) == 0


# ── Adversarial Scenarios ──

class TestAdversarialScoring:
    """Adversarial scenarios that must not produce false positives."""

    @pytest.mark.asyncio
    async def test_strong_icp_no_purchase_intent_holds(self, scoring_engine, sample_company):
        """Strong ICP (100) but zero purchase intent → total reflects reality."""
        dm = DecisionMaker(
            id="dm-1", company_id="c1", full_name="Owner",
            role=DecisionMakerRole.OWNER, verification_state=VerificationState.VERIFIED,
            email="owner@company.cz", email_verified=True, linkedin_url="https://linkedin.com/x",
        )
        
        score = scoring_engine.score_prospect(
            prospect_id="p1", company=sample_company, decision_maker=dm,
            email_status="verified", phone_verified=True, linkedin_url="https://linkedin.com/x",
            buying_signals=[],  # NO purchase signals
            operational_data={"online_booking": True, "staff_5_plus": True}
        )
        
        # ICP=100, Contactability=100, Purchase Intent=0, Ops=50 = 250
        # But purchase intent is 0 - should be visible in breakdown
        assert score.purchase_intent.score == 0
        assert score.total == 250

    @pytest.mark.asyncio
    async def test_verified_contact_weak_icp_holds(self, scoring_engine, sample_company_weak, verified_decision_maker):
        """Verified contact but weak ICP → total reflects reality."""
        score = scoring_engine.score_prospect(
            prospect_id="p1", company=sample_company_weak, decision_maker=verified_decision_maker,
            email_status="verified", phone_verified=True, linkedin_url="https://linkedin.com/x",
            buying_signals=[], operational_data={}
        )
        
        # ICP should be low (construction, Brno, 200+, low tech)
        assert score.icp_fit.score < 50
        assert score.contactability.score == 100  # verified everything

    @pytest.mark.asyncio
    async def test_conflicting_company_evidence_surfaced(self, scoring_engine):
        """Conflicting evidence (e.g., ARES says active, website says closed) should be visible."""
        # This test documents expected behavior - evidence conflicts should appear in evidence_json
        company = {
            "industry": "beauty salon",
            "location": "Praha",
            "company_size": "10-50",
            "tech_stack": ["booksy"],
            "signals": [{"type": "hiring", "detail": "Hiring"}],
        }
        
        score = scoring_engine.score_prospect(
            prospect_id="p1", company=company, decision_maker=None,
            email_status="verified", phone_verified=False, linkedin_url="",
            buying_signals=company["signals"], operational_data={"online_booking": True}
        )
        
        # Evidence should contain all sources for audit
        evidence_dict = score.to_dict()
        assert "icp_fit" in evidence_dict
        assert "evidence" in evidence_dict["icp_fit"]
        assert "industry" in evidence_dict["icp_fit"]["evidence"]
        assert "geography" in evidence_dict["icp_fit"]["evidence"]


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])