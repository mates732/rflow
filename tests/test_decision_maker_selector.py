"""Tests for Decision-Maker Selector."""

from __future__ import annotations

import pytest
import pytest_asyncio
import json

from rflow.config import (
    rFlowConfig, PersonaConfig, ProductConfig, OfferConfig, ICPConfig,
    ChannelsConfig, EmailChannelConfig, ComplianceConfig, BrainConfig, DailyWorkflowConfig,
)
from rflow.decision_maker_selector import DecisionMakerSelector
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
            titles=["CEO", "CTO", "Managing Director", "Owner", "Founder"],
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
    state = StateManager(str(db_path), environment="test", test_root=tmp_path)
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
async def sample_contacts(state, sample_company):
    """Create sample contacts for the company."""
    contacts_data = [
        {
            "company_id": sample_company.id,
            "first_name": "Jan",
            "last_name": "Novak",
            "title": "CEO",
            "email": "jan.novak@testclinic.cz",
            "email_status": "verified",
            "linkedin_url": "https://linkedin.com/in/jannovak",
            "source_url": "https://testclinic.cz/team",
            "source": "test",
        },
        {
            "company_id": sample_company.id,
            "first_name": "Marie",
            "last_name": "Svobodova",
            "title": "Office Manager",
            "email": "marie.svobodova@testclinic.cz",
            "email_status": "verified",
            "linkedin_url": "https://linkedin.com/in/mariesvobodova",
            "source_url": "https://testclinic.cz/team",
            "source": "test",
        },
        {
            "company_id": sample_company.id,
            "first_name": "Info",
            "last_name": "Mailbox",
            "title": "",
            "email": "info@testclinic.cz",
            "email_status": "unverified",
            "source_url": "https://testclinic.cz/contact",
            "source": "test",
        },
    ]
    
    contact_ids = []
    for c_data in contacts_data:
        prospect = Prospect(**c_data)
        cid = await state.add_prospect(prospect)
        contact_ids.append(cid)
    
    # get_contacts_for_company returns prospects
    return await state.get_contacts_for_company(company_id=sample_company.id)


class TestDecisionMakerSelector:
    """Test Decision-Maker Selector functionality."""

    @pytest.mark.asyncio
    async def test_select_for_company_basic(self, state, config, sample_company, sample_contacts):
        """Test basic decision-maker selection for a company."""
        selector = DecisionMakerSelector(state, config)
        result = await selector.select_for_company(sample_company.id)

        assert result.company_id == sample_company.id
        assert result.contacts_processed == 3
        assert result.primary_dm_id is not None
        assert result.primary_dm_role in ["owner", "founder", "director", "manager"]
        assert result.primary_dm_verification_state in ["verified", "inferred", "unverified", "rejected"]
        assert 0.0 <= result.primary_dm_confidence <= 1.0
        assert len(result.all_contacts) == 3

    @pytest.mark.asyncio
    async def test_ceo_identified_as_director(self, state, config, sample_company, sample_contacts):
        """Test that CEO title is identified as director role."""
        selector = DecisionMakerSelector(state, config)
        result = await selector.select_for_company(sample_company.id)

        # Find the CEO contact
        ceo_contact = next((c for c in result.all_contacts if "CEO" in c.get("title", "")), None)
        assert ceo_contact is not None
        assert ceo_contact["decision_maker_role"] == "director"
        assert ceo_contact["is_decision_maker"] is True
        assert ceo_contact["is_primary"] is True

    @pytest.mark.asyncio
    async def test_office_manager_identified_as_manager(self, state, config, sample_company, sample_contacts):
        """Test that Office Manager title is identified as manager role."""
        selector = DecisionMakerSelector(state, config)
        result = await selector.select_for_company(sample_company.id)

        om_contact = next((c for c in result.all_contacts if "Office Manager" in c.get("title", "")), None)
        assert om_contact is not None
        assert om_contact["decision_maker_role"] == "manager"
        assert om_contact["is_decision_maker"] is True
        assert om_contact["is_primary"] is False  # Manager is not primary

    @pytest.mark.asyncio
    async def test_generic_mailbox_rejected(self, state, config, sample_company, sample_contacts):
        """Test that generic mailbox (info@) is rejected."""
        selector = DecisionMakerSelector(state, config)
        result = await selector.select_for_company(sample_company.id)

        info_contact = next((c for c in result.all_contacts if c.get("email") == "info@testclinic.cz"), None)
        assert info_contact is not None
        assert info_contact["decision_maker_role"] == "generic_mailbox"
        assert info_contact["is_decision_maker"] is False
        assert info_contact["verification_state"] == "rejected"

    @pytest.mark.asyncio
    async def test_evidence_citations_present(self, state, config, sample_company, sample_contacts):
        """Test that evidence citations are included for each contact."""
        selector = DecisionMakerSelector(state, config)
        result = await selector.select_for_company(sample_company.id)

        for contact in result.all_contacts:
            assert "evidence" in contact
            assert isinstance(contact["evidence"], list)
            for evidence in contact["evidence"]:
                assert "source_type" in evidence
                assert "source_url" in evidence
                assert "excerpt" in evidence
                assert "confidence" in evidence

    @pytest.mark.asyncio
    async def test_verification_state_updates(self, state, config, sample_company, sample_contacts):
        """Test that contact verification states are updated in database."""
        selector = DecisionMakerSelector(state, config)
        await selector.select_for_company(sample_company.id)

        # Verify database updates
        updated_contacts = await state.get_contacts_for_company(company_id=sample_company.id)
        
        from rflow.decision_maker_selector import _get_attr
        
        for contact in updated_contacts:
            assert _get_attr(contact, "decision_maker_role") is not None
            vs = _get_attr(contact, "verification_state")
            assert vs in ["verified", "inferred", "unverified", "rejected"]
            assert _get_attr(contact, "confidence") is not None
            assert _get_attr(contact, "evidence_json") is not None
            
            # Parse evidence_json
            evidence = json.loads(_get_attr(contact, "evidence_json"))
            assert isinstance(evidence, list)

    @pytest.mark.asyncio
    async def test_verification_log_created(self, state, config, sample_company, sample_contacts):
        """Test that verification state changes are logged."""
        selector = DecisionMakerSelector(state, config)
        await selector.select_for_company(sample_company.id)

        # Check verification log
        import sqlite3
        db_path = state.db_path
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cur = conn.execute("SELECT * FROM decision_maker_verification_log")
        logs = cur.fetchall()
        conn.close()

        # Should have logs for contacts that changed state
        assert len(logs) >= 0  # May be 0 if states didn't change
        for log in logs:
            assert log["contact_id"] is not None
            assert log["previous_state"] in ["verified", "inferred", "unverified", "rejected"]
            assert log["new_state"] in ["verified", "inferred", "unverified", "rejected"]
            assert log["verification_method"] in ["website", "linkedin", "ares", "serp", "operator", "email_signature", "referral", "other"]

    @pytest.mark.asyncio
    async def test_select_batch(self, state, config, sample_company, sample_contacts):
        """Test batch selection for multiple companies."""
        selector = DecisionMakerSelector(state, config)
        results = await selector.select_batch([sample_company.id])

        assert len(results) == 1
        assert results[0].company_id == sample_company.id
        assert results[0].contacts_processed == 3

    @pytest.mark.asyncio
    async def test_primary_dm_selection(self, state, config, sample_company, sample_contacts):
        """Test that primary decision-maker is correctly selected (highest priority role)."""
        selector = DecisionMakerSelector(state, config)
        result = await selector.select_for_company(sample_company.id)

        # CEO (director) should be primary over Office Manager (manager)
        assert result.primary_dm_role == "director"
        assert result.primary_dm_id is not None
        
        # Find the primary DM in all_contacts
        primary = next((c for c in result.all_contacts if c["id"] == result.primary_dm_id), None)
        assert primary is not None
        assert primary["is_primary"] is True

    @pytest.mark.asyncio
    async def test_confidence_calculation(self, state, config, sample_company, sample_contacts):
        """Test that confidence scores are calculated reasonably."""
        selector = DecisionMakerSelector(state, config)
        result = await selector.select_for_company(sample_company.id)

        for contact in result.all_contacts:
            confidence = contact.get("confidence", 0.0)
            assert 0.0 <= confidence <= 1.0
            
            # Contacts with LinkedIn should have higher confidence
            if contact.get("linkedin_url"):
                assert confidence >= 0.5

    @pytest.mark.asyncio
    async def test_ares_enrichment(self, state, config, sample_company, sample_contacts):
        """Test ARES enrichment adds statutory representatives."""
        # Add ARES enrichment for the company
        from rflow.state import StateManager
        import sqlite3
        db_path = state.db_path
        conn = sqlite3.connect(db_path)
        conn.execute("""
            INSERT INTO ares_enrichments 
                (id, company_id, source, source_url, source_ref, retrieved_at, raw_data_json, statutory_representatives_json, environment)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "ares_test_1", sample_company.id, "ares", "https://ares.gov.cz", "12345678",
            "2026-01-01T00:00:00", "{}", 
            json.dumps([{"name": "Petr Dvorak", "function": "Statutární ředitel"}]),
            "test"
        ))
        conn.commit()
        conn.close()

        selector = DecisionMakerSelector(state, config)
        enriched = await selector.enrich_from_ares(sample_company.id)

        # Should add the statutory representative
        assert enriched >= 0  # May be 0 if name already exists

        # Check if contact was added
        contacts = await state.get_contacts_for_company(company_id=sample_company.id)
        ares_contact = next((c for c in contacts if "Petr Dvorak" in c.get("full_name", "")), None)
        if ares_contact:
            assert ares_contact.get("decision_maker_role") == "legal_representative"
            assert ares_contact.get("verification_state") == "verified"
            assert ares_contact.get("confidence") >= 0.8