"""Tests for ICF Scorer."""

from __future__ import annotations

import pytest
import pytest_asyncio

from rflow.config import (
    rFlowConfig, PersonaConfig, ProductConfig, OfferConfig, ICPConfig,
    ChannelsConfig, EmailChannelConfig, ComplianceConfig, BrainConfig, DailyWorkflowConfig,
)
from rflow.icf_scorer import ICFScorer
from rflow.models.company import Company
from rflow.models.prospect import Prospect
from rflow.state import StateManager


@pytest.fixture
def config():
    """Create a test configuration."""
    return rFlowConfig(
        persona=PersonaConfig(
            name="Test User",
            company="Test Company",
            role="Founder",
            email="test@test.com",
            linkedin="",
            tone="professional",
        ),
        product=ProductConfig(
            name="Test Product",
            description="Test description",
            pricing="Custom",
            key_benefits=[],
            objection_responses={},
            offer=OfferConfig(
                primary="Test",
                entry="Test",
                goal="book_call",
                booking_method="suggest_times",
                booking_url="",
                meeting_duration="15",
                meeting_owner="Test",
            ),
        ),
        icp=ICPConfig(
            industries=["Healthcare", "Technology"],
            company_size="1-200",
            titles=["CEO", "CTO"],
            geography=["Czech Republic"],
            hiring_signals=["hiring", "head of growth"],
        ),
        channels=ChannelsConfig(
            email=EmailChannelConfig(
                enabled=True,
                provider="smtp",
                max_daily_sends=30,
                require_approval=False,
                send_to_risky=False,
                max_bounce_rate=0.05,
            ),
        ),
        compliance=ComplianceConfig(
            postal_address="Test Address",
            opt_out_line="Opt out",
            do_not_contact=[],
        ),
        brain=BrainConfig(
            provider="claude",
            model="claude-sonnet",
            model_id="claude-sonnet",
            reasoning_effort="medium",
            pricing_verified=True,
        ),
        daily_workflow=DailyWorkflowConfig(
            enabled=True,
            mode="outreach",
            start_date="2026-01-01",
            start_time="09:00",
            weekdays=[0, 1, 2, 3, 4],
            allowed_sources=["osm"],
        ),
    )


@pytest_asyncio.fixture
async def state(config, tmp_path):
    """Create a test state manager."""
    db_path = tmp_path / "test.db"
    state = StateManager(str(db_path), environment="test")
    await state.init_db()
    yield state


@pytest_asyncio.fixture
async def sample_company(state):
    """Create a sample company."""
    company = Company(
        name="Test Medical Clinic",
        domain="testclinic.cz",
        website="https://testclinic.cz",
        description="Medical clinic in Prague",
        industry="Healthcare",
        company_size="50",
        location="Prague, Czech Republic",
        source="test",
    )
    company_id = await state.add_company(company)
    return await state.get_company(company_id)


@pytest_asyncio.fixture
async def sample_prospect(state, sample_company):
    """Create a sample prospect."""
    prospect = Prospect(
        company_id=sample_company.id,
        first_name="Jan",
        last_name="Novak",
        email="jan.novak@testclinic.cz",
        email_status="verified",
        title="CEO",
        source="test",
    )
    prospect_id = await state.add_prospect(prospect)
    return await state.get_prospect(prospect_id)


class TestICFScorer:
    """Test ICF Scorer functionality."""

    @pytest.mark.asyncio
    async def test_score_prospect_basic(self, state, config, sample_company, sample_prospect):
        """Test basic prospect scoring."""
        scorer = ICFScorer(state, config)
        result = await scorer.score_prospect(sample_prospect.id)

        assert result.prospect_id == sample_prospect.id
        assert result.company_id == sample_company.id
        assert 0 <= result.total_score <= 400
        assert 0 <= result.icp_fit.score <= 100
        assert 0 <= result.contactability.score <= 100
        assert 0 <= result.purchase_intent.score <= 100
        assert 0 <= result.operational_fit.score <= 100
        assert result.icp_fit.dimension == "icp_fit"
        assert result.contactability.dimension == "contactability"
        assert result.purchase_intent.dimension == "purchase_intent"
        assert result.operational_fit.dimension == "operational_fit"

    @pytest.mark.asyncio
    async def test_icp_fit_industry_match(self, state, config, sample_company, sample_prospect):
        """Test ICP fit scores industry match."""
        scorer = ICFScorer(state, config)
        result = await scorer.score_prospect(sample_prospect.id)

        # Company is Healthcare, which is in ICP industries
        assert result.icp_fit.score > 0
        assert any("Industry match" in e.reasoning for e in [result.icp_fit])

    @pytest.mark.asyncio
    async def test_contactability_verified_email(self, state, config, sample_company, sample_prospect):
        """Test contactability scores verified email."""
        scorer = ICFScorer(state, config)
        result = await scorer.score_prospect(sample_prospect.id)

        # Prospect has verified email
        assert result.contactability.score > 0
        assert any("Verified email" in e.reasoning for e in [result.contactability])

    @pytest.mark.asyncio
    async def test_score_batch(self, state, config, sample_company, sample_prospect):
        """Test batch scoring."""
        scorer = ICFScorer(state, config)
        results = await scorer.score_batch([sample_prospect.id])

        assert len(results) == 1
        assert results[0].prospect_id == sample_prospect.id

    @pytest.mark.asyncio
    async def test_evidence_citations_present(self, state, config, sample_company, sample_prospect):
        """Test that evidence citations are included."""
        scorer = ICFScorer(state, config)
        result = await scorer.score_prospect(sample_prospect.id)

        # Each dimension should have evidence (even if empty list)
        assert isinstance(result.icp_fit.evidence, list)
        assert isinstance(result.contactability.evidence, list)
        assert isinstance(result.purchase_intent.evidence, list)
        assert isinstance(result.operational_fit.evidence, list)

    @pytest.mark.asyncio
    async def test_total_score_is_sum(self, state, config, sample_company, sample_prospect):
        """Test that total score equals sum of dimensions."""
        scorer = ICFScorer(state, config)
        result = await scorer.score_prospect(sample_prospect.id)

        expected_total = (
            result.icp_fit.score +
            result.contactability.score +
            result.purchase_intent.score +
            result.operational_fit.score
        )
        assert result.total_score == expected_total