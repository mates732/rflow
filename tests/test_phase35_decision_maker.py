"""Tests for Phase 3.5 Decision-Maker Intelligence Infrastructure."""

import json
from datetime import UTC, datetime

import pytest

from rflow.models.decision_maker import (
    DecisionMaker,
    DecisionMakerEvidence,
    DecisionMakerRole,
    DraftAuthorization,
    EvidenceSource,
    VerificationState,
    WriterAuthorizationLevel,
)
from rflow.scoring import ScoringEngine, ScoringDimension


class TestDecisionMakerModel:
    """Test the DecisionMaker data model."""

    def test_decision_maker_creation(self):
        """Test creating a decision-maker with all fields."""
        dm = DecisionMaker(
            company_id="comp-123",
            full_name="Jan Novák",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.UNVERIFIED,
            email="jan@company.cz",
            phone="+420 123 456 789",
            linkedin_url="https://linkedin.com/in/jannovak",
            source="website",
            source_url="https://company.cz/team",
            is_decision_maker=True,
            is_influencer=False,
        )
        assert dm.company_id == "comp-123"
        assert dm.full_name == "Jan Novák"
        assert dm.role == DecisionMakerRole.OWNER
        assert dm.verification_state == VerificationState.UNVERIFIED
        assert dm.email == "jan@company.cz"
        assert dm.is_decision_maker is True

    def test_generic_mailbox_detection(self):
        """Test generic mailbox role detection."""
        dm = DecisionMaker(role=DecisionMakerRole.GENERIC_MAILBOX)
        assert dm.is_generic_mailbox is True

        dm2 = DecisionMaker(role=DecisionMakerRole.OWNER)
        assert dm2.is_generic_mailbox is False

    def test_verified_identity_property(self):
        """Test has_verified_identity property."""
        dm = DecisionMaker(verification_state=VerificationState.VERIFIED)
        assert dm.has_verified_identity is True

        dm2 = DecisionMaker(verification_state=VerificationState.INFERRED)
        assert dm2.has_verified_identity is False

    def test_can_receive_personalized_outreach(self):
        """Test personalized outreach eligibility."""
        # Verified decision-maker with email - should qualify
        dm = DecisionMaker(
            verification_state=VerificationState.VERIFIED,
            role=DecisionMakerRole.OWNER,
            is_decision_maker=True,
            email_verified=True,
        )
        assert dm.can_receive_personalized_outreach is True

        # Generic mailbox - should NOT qualify
        dm2 = DecisionMaker(
            verification_state=VerificationState.VERIFIED,
            role=DecisionMakerRole.GENERIC_MAILBOX,
            is_decision_maker=True,
            email_verified=True,
        )
        assert dm2.can_receive_personalized_outreach is False

        # Unverified - should NOT qualify
        dm3 = DecisionMaker(
            verification_state=VerificationState.UNVERIFIED,
            role=DecisionMakerRole.OWNER,
            is_decision_maker=True,
            email_verified=True,
        )
        assert dm3.can_receive_personalized_outreach is False

    def test_evidence_management(self):
        """Test adding evidence and confidence calculation."""
        dm = DecisionMaker()
        assert dm.confidence == 0.0

        # Add first evidence
        e1 = DecisionMakerEvidence(
            source_type=EvidenceSource.WEBSITE,
            source_url="https://company.cz/team",
            source_excerpt="Jan Novák - Owner",
            confidence=0.8,
        )
        dm.add_evidence(e1)
        assert len(dm.evidence) == 1
        assert dm.confidence == 0.8

        # Add second evidence (weighted average)
        e2 = DecisionMakerEvidence(
            source_type=EvidenceSource.LINKEDIN,
            source_url="https://linkedin.com/in/jannovak",
            source_excerpt="Jan Novák - Founder at Company",
            confidence=0.9,
        )
        dm.add_evidence(e2)
        assert len(dm.evidence) == 2
        # Weighted: (0.8*1.0 + 0.9*1.1) / (1.0 + 1.1) = 1.79 / 2.1 ≈ 0.852
        assert 0.85 < dm.confidence < 0.86

    def test_verification_transitions(self):
        """Test verification state transitions."""
        dm = DecisionMaker(
            evidence=[
                DecisionMakerEvidence(
                    source_type=EvidenceSource.WEBSITE,
                    source_url="https://company.cz",
                    source_excerpt="Jan Novák - Owner",
                    confidence=0.8,
                )
            ]
        )

        # Mark verified
        dm.mark_verified("operator")
        assert dm.verification_state == VerificationState.VERIFIED
        assert dm.last_verified_at is not None
        assert dm.verified_by == "operator"

        # Test inferred
        dm2 = DecisionMaker()
        dm2.mark_inferred("auto")
        assert dm2.verification_state == VerificationState.INFERRED
        assert dm2.verified_by == "auto"

        # Test rejected
        dm3 = DecisionMaker()
        dm3.mark_rejected("Wrong person")
        assert dm3.verification_state == VerificationState.REJECTED
        assert len(dm3.evidence) == 1
        assert "REJECTED" in dm3.evidence[0].source_excerpt

    def test_get_best_evidence(self):
        """Test retrieving highest confidence evidence."""
        dm = DecisionMaker(
            evidence=[
                DecisionMakerEvidence(
                    source_type=EvidenceSource.WEBSITE,
                    source_url="https://company.cz",
                    source_excerpt="Jan Novák - Owner",
                    confidence=0.6,
                ),
                DecisionMakerEvidence(
                    source_type=EvidenceSource.LINKEDIN,
                    source_url="https://linkedin.com/in/jannovak",
                    source_excerpt="Jan Novák - Founder",
                    confidence=0.9,
                ),
            ]
        )
        best = dm.get_best_evidence()
        assert best is not None
        assert best.confidence == 0.9
        assert best.source_type == EvidenceSource.LINKEDIN

    def test_evidence_summary(self):
        """Test human-readable evidence summary."""
        dm = DecisionMaker(
            evidence=[
                DecisionMakerEvidence(
                    source_type=EvidenceSource.WEBSITE,
                    source_url="https://company.cz/team",
                    source_excerpt="Jan Novák - Owner and Founder",
                    confidence=0.8,
                )
            ]
        )
        summary = dm.get_evidence_summary()
        assert "website" in summary.lower()
        assert "company.cz" in summary
        assert "0.80" in summary


class TestDraftAuthorization:
    """Test writer authorization levels."""

    def test_exploratory_draft_factory(self):
        """Test exploratory draft creation."""
        auth = DraftAuthorization.exploratory(
            company_id="comp-123",
            prospect_id="prospect-456",
            authorized_by="operator",
        )
        assert auth.level == WriterAuthorizationLevel.EXPLORATORY
        assert auth.company_id == "comp-123"
        assert auth.prospect_id == "prospect-456"
        assert auth.decision_maker_id == ""
        assert "address_generic_mailbox" in auth.conditions
        assert "frame_as_questions" in auth.conditions

    def test_decision_maker_draft_factory(self):
        """Test decision-maker draft creation."""
        auth = DraftAuthorization.decision_maker(
            company_id="comp-123",
            prospect_id="prospect-456",
            decision_maker_id="dm-789",
            authorized_by="operator",
        )
        assert auth.level == WriterAuthorizationLevel.DECISION_MAKER
        assert auth.decision_maker_id == "dm-789"
        assert "verified_identity" in auth.conditions

    def test_autonomous_draft_factory(self):
        """Test autonomous draft creation."""
        auth = DraftAuthorization.autonomous(
            company_id="comp-123",
            prospect_id="prospect-456",
            decision_maker_id="dm-789",
            authorized_by="operator",
        )
        assert auth.level == WriterAuthorizationLevel.AUTONOMOUS
        assert auth.expires_at is None
        assert "compliance_check" in auth.conditions


class TestScoringEngine:
    """Test the deterministic scoring engine."""

    def setup_method(self):
        self.engine = ScoringEngine()

    def test_icp_fit_scoring(self):
        """Test ICP Fit scoring with various company profiles."""
        # Perfect match company
        company = {
            "industry": "beauty salon wellness",
            "location": "Praha 1, Czech Republic",
            "company_size": "10-50",
            "tech_stack": ["booksy", "google_analytics", "wordpress"],
        }
        score = self.engine._score_icp_fit(company)
        assert score.dimension == ScoringDimension.ICP_FIT
        assert 80 <= score.score <= 100  # Should score high
        assert "industry" in score.evidence
        assert "geography" in score.evidence
        assert "company_size" in score.evidence
        assert "tech_readiness" in score.evidence

    def test_icp_fit_no_match(self):
        """Test ICP Fit for non-matching company."""
        company = {
            "industry": "construction",
            "location": "Berlin, Germany",
            "company_size": "500+",
            "tech_stack": [],
        }
        score = self.engine._score_icp_fit(company)
        # Enterprise size gives 5 points, so score is 5 not 0
        assert score.score == 5

    def test_contactability_with_verified_decision_maker(self):
        """Test contactability scoring with verified decision-maker."""
        from rflow.models.decision_maker import DecisionMaker, DecisionMakerRole, VerificationState

        dm = DecisionMaker(
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            email="jan@company.cz",
            email_verified=True,
            phone="+420 123 456 789",
            linkedin_url="https://linkedin.com/in/jannovak",
        )

        score = self.engine._score_contactability(
            dm, "verified", True, "https://linkedin.com/in/jannovak"
        )
        assert score.dimension == ScoringDimension.CONTACTABILITY
        assert score.score > 80  # High contactability
        assert score.evidence["email"]["score"] == 30
        assert score.evidence["phone"]["score"] == 20
        assert score.evidence["linkedin"]["score"] == 15
        assert score.evidence["contact_type"]["score"] == 20
        assert score.evidence["role_bonus"]["score"] == 15

    def test_contactability_generic_mailbox(self):
        """Test contactability scoring for generic mailbox."""
        from rflow.models.decision_maker import DecisionMaker, DecisionMakerRole, VerificationState

        dm = DecisionMaker(
            role=DecisionMakerRole.GENERIC_MAILBOX,
            verification_state=VerificationState.UNVERIFIED,
            email="info@company.cz",
        )

        score = self.engine._score_contactability(dm, "verified", False, "")
        assert score.score < 50  # Lower contactability
        assert score.evidence["contact_type"]["score"] == 10  # Generic mailbox
        assert "role_bonus" not in score.evidence  # No role bonus

    def test_purchase_intent_scoring(self):
        """Test purchase intent scoring with various signals."""
        signals = [
            {"type": "hiring", "detail": "Hiring marketing manager"},
            {"type": "tech_adoption", "detail": "Implemented new CRM"},
        ]
        score = self.engine._score_purchase_intent(signals)
        assert score.dimension == ScoringDimension.PURCHASE_INTENT
        assert score.score == 45  # 30 + 15
        assert len(score.evidence["signals"]) == 2

    def test_purchase_intent_no_signals(self):
        """Test purchase intent with no signals."""
        score = self.engine._score_purchase_intent([])
        assert score.score == 0

    def test_operational_fit_scoring(self):
        """Test operational fit scoring."""
        ops_data = {
            "online_booking": True,
            "multi_location": True,
            "staff_5_plus": True,
            "high_no_show": False,
            "marketing_active": True,
        }
        score = self.engine._score_operational_fit(ops_data)
        assert score.dimension == ScoringDimension.OPERATIONAL_FIT
        assert score.score == 80  # 30 + 20 + 20 + 10
        assert len(score.evidence["factors"]) == 4

    def test_full_prospect_scoring(self):
        """Test complete four-dimensional scoring."""
        from rflow.models.decision_maker import DecisionMaker, DecisionMakerRole, VerificationState

        company = {
            "industry": "beauty salon",
            "location": "Praha 2",
            "company_size": "10-50",
            "tech_stack": ["booksy", "google_analytics"],
        }
        dm = DecisionMaker(
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            email="jan@company.cz",
            email_verified=True,
            phone="+420 123 456 789",
            linkedin_url="https://linkedin.com/in/jannovak",
        )
        signals = [{"type": "hiring"}, {"type": "tech_adoption"}]
        ops = {"online_booking": True, "staff_5_plus": True}

        result = self.engine.score_prospect(
            prospect_id="prospect-123",
            company=company,
            decision_maker=dm,
            email_status="verified",
            phone_verified=True,
            linkedin_url="https://linkedin.com/in/jannovak",
            buying_signals=signals,
            operational_data=ops,
        )

        assert result.prospect_id == "prospect-123"
        assert result.icp_fit.score > 0
        assert result.contactability.score > 0
        assert result.purchase_intent.score > 0
        assert result.operational_fit.score > 0
        assert result.total > 0

        # Verify dimensions are independent (contactability doesn't affect ICP)
        icp_only_company = {"industry": "beauty", "location": "Praha", "company_size": "10-50", "tech_stack": ["booksy"]}
        icp_score = self.engine._score_icp_fit(icp_only_company)
        assert icp_score.score == result.icp_fit.score  # Same ICP regardless of contact

    def test_scoring_explanation_strings(self):
        """Test that scoring produces explainable strings."""
        company = {"industry": "beauty", "location": "Praha", "company_size": "10-50", "tech_stack": []}
        score = self.engine._score_icp_fit(company)
        assert "ICP Fit:" in score.explanation
        assert "Industry" in score.explanation
        assert "Geography" in score.explanation

        from rflow.models.decision_maker import DecisionMaker
        dm = DecisionMaker(role=DecisionMakerRole.OWNER, email="test@test.cz")
        contact_score = self.engine._score_contactability(dm, "verified", False, "")
        assert "Contactability:" in contact_score.explanation


class TestOperatorResearchInterface:
    """Test the operator research interface."""

    @pytest.mark.asyncio
    async def test_interface_creation(self, tmp_path):
        """Test interface can be instantiated."""
        from rflow.state import StateManager
        from rflow.operator_research import OperatorResearchInterface

        db_path = str(tmp_path / "test.db")
        state = StateManager(db_path)
        await state.init_db()
        interface = OperatorResearchInterface(state)
        assert interface is not None


class TestSerpDiscovery:
    """Test the SERP discovery module."""

    @pytest.mark.asyncio
    async def test_mock_provider(self):
        """Test mock provider returns empty results."""
        from rflow.serp_discovery import MockSerpProvider, SearchQuery

        provider = MockSerpProvider()
        query = SearchQuery(query="test", company_name="Test Company")
        results = await provider.search(query)
        assert results == []

    @pytest.mark.asyncio
    async def test_search_query_building(self):
        """Test search query string construction."""
        from rflow.serp_discovery import SearchQuery

        query = SearchQuery(
            query="founder",
            company_name="Fictional Company 170",
            domain="firma13.cz",
            role_hints=["founder", "owner"],
            site_restriction="linkedin.com",
        )
        search_string = query.to_search_string()
        assert "Fictional Company 170" in search_string
        assert "firma13.cz" in search_string
        assert "linkedin.com" in search_string
        assert "founder" in search_string

    @pytest.mark.asyncio
    async def test_serp_discovery_queries(self):
        """Test decision-maker query building."""
        from rflow.serp_discovery import SerpDiscovery, MockSerpProvider

        discovery = SerpDiscovery(provider=MockSerpProvider())
        queries = discovery._build_queries(
            company_name="Fictional Company 170",
            domain="firma13.cz",
            role_hints=["founder"],
            additional_queries=None,
        )
        assert "founder_owner" in queries
        assert "director_management" in queries
        assert "linkedin" in queries
        assert "website_team" in queries
        assert "czech_registry" in queries

    @pytest.mark.asyncio
    async def test_provider_factory(self):
        """Test provider factory function."""
        from rflow.serp_discovery import create_provider_from_config, MockSerpProvider

        provider = create_provider_from_config({"provider": "mock"})
        assert isinstance(provider, MockSerpProvider)

        provider2 = create_provider_from_config({"provider": "serper", "api_key": "test"})
        assert provider2.__class__.__name__ == "SerperProvider"


class TestDataModelIntegration:
    """Test integration with existing models."""

    def test_decision_maker_roles_enum(self):
        """Test all required roles exist."""
        roles = [r.value for r in DecisionMakerRole]
        required = ["owner", "founder", "director", "manager", "staff",
                    "legal_representative", "generic_mailbox", "unknown"]
        for r in required:
            assert r in roles

    def test_verification_states_enum(self):
        """Test all required verification states exist."""
        states = [s.value for s in VerificationState]
        required = ["verified", "inferred", "unverified", "rejected"]
        for s in required:
            assert s in states

    def test_evidence_sources_enum(self):
        """Test all required evidence sources exist."""
        sources = [s.value for s in EvidenceSource]
        required = ["website", "linkedin", "ares", "serp", "operator",
                    "email_signature", "referral", "other"]
        for s in required:
            assert s in sources

    def test_writer_authorization_levels(self):
        """Test all three authorization levels exist."""
        levels = [l.value for l in WriterAuthorizationLevel]
        required = ["exploratory", "decision_maker", "autonomous"]
        for l in required:
            assert l in levels


class TestMigrationCompatibility:
    """Test that new models don't break existing functionality."""

    def test_prospect_model_unchanged(self):
        """Test Prospect model still works as before."""
        from rflow.models.prospect import Prospect, COMPANY_INBOX_SOURCE

        p = Prospect(
            company_id="comp-1",
            first_name="Jan",
            last_name="Novák",
            email="jan@company.cz",
            title="Owner",
            source=COMPANY_INBOX_SOURCE,
        )
        assert p.is_company_inbox is True
        assert p.full_name() == "Jan Novák"
        assert p.is_valid() is True

    def test_company_model_unchanged(self):
        """Test Company model still works."""
        from rflow.models.company import Company

        c = Company(
            name="Test Company",
            domain="test.cz",
            industry="beauty",
            company_size="10-50",
        )
        assert c.domain == "test.cz"
        # id defaults to empty string (set by DB on insert)
        assert c.id == ""
        assert c.name == "Test Company"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])