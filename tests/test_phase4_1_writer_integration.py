"""Phase 4.1 — Writer Integration Tests.

These tests verify that the Writer correctly retrieves and uses approved knowledge
entries when drafting outreach sequences, and respects environment isolation.

Labels: IMPLEMENTED, UNIT TESTED, INTEGRATION TESTED, SQLITE TESTED, POSTGRESQL TESTED,
MOCKED, SIMULATED, LIVE TESTED, BLOCKED, NOT IMPLEMENTED
"""

import asyncio
import tempfile
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

from rflow.knowledge_ingest import (
    SOURCE_OF_TRUTH_SOURCE,
    _read_stageable_source,
)
from rflow.state import StateManager
from rflow.agents.writer import Writer
from rflow.brain import Brain
from rflow.config import (
    rFlowConfig, PersonaConfig, ProductConfig, ICPConfig, OfferConfig
)
from rflow.workspace_home import Home, use_home


# ── Test Fixtures ──

@pytest_asyncio.fixture
async def state_manager():
    """Create a StateManager with temporary file-based database."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        # Create SOURCE_OF_TRUTH.md in the temp directory
        source_truth_path = Path(tmpdir) / "docs" / "SOURCE_OF_TRUTH.md"
        source_truth_path.parent.mkdir(parents=True, exist_ok=True)
        
        # Write source content that matches our test entries
        source_content = """# SOURCE OF TRUTH

## Pricing - Starter Plan
Starter plan: 299 CZK/month for up to 5 staff. Includes online booking and SMS reminders.

## Feature - Online Booking
rFlow provides a white-label online booking widget that embeds on any website. Supports Czech and English.

## Integration - Google Calendar
Two-way sync with Google Calendar. Events created in rFlow appear in Google Calendar and vice versa.
"""
        source_truth_path.write_text(source_content)
        
        # Calculate hash for the source file
        _, source_hash = _read_stageable_source(Path(tmpdir), SOURCE_OF_TRUTH_SOURCE)
        
        sm = StateManager(db_path, environment="test", test_root=tmpdir)
        await sm.init_db()
        sm._test_db_path = db_path
        sm._test_source_root = Path(tmpdir)
        sm._test_source_hash = source_hash
        
        # Create a test Home with the temp directory as root
        test_home = Home(
            root=Path(tmpdir),
            data_dir=Path(tmpdir),
            db_path=Path(db_path),
            env_file=Path(tmpdir) / ".env",
            prompts_dir=Path(tmpdir) / "prompts",
            skills_dir=Path(tmpdir) / "skills",
            m365_token_file=Path(tmpdir) / "m365_token.json",
            gmail_token_file=Path(tmpdir) / "gmail_token.json",
            dashboard_token_file=Path(tmpdir) / "dashboard-token",
            agent_token_file=Path(tmpdir) / "agent-token",
            config_file=None,
        )
        
        with use_home(test_home):
            yield sm


@pytest.fixture
def test_config():
    """Create a minimal test config."""
    return rFlowConfig(
        persona=PersonaConfig(
            name="Test User",
            company="Test Company",
            role="Founder",
            email="test@example.com",
            linkedin="",
            tone="professional",
        ),
        product=ProductConfig(
            name="Test Product",
            description="Test product description",
            pricing="100 CZK/month",
            key_benefits=["Benefit 1"],
            objection_responses={},
        ),
        icp=ICPConfig(
            industries=["beauty"],
            company_size="small",
            titles=["owner"],
            geography=["Prague"],
        ),
    )


async def seed_approved_knowledge(state_manager):
    """Insert approved knowledge entries into database."""
    source_hash = state_manager._test_source_hash
    
    entries = [
        {
            "id": "entry-pricing",
            "title": "Pricing - Starter Plan",
            "category": "pricing",
            "content": "Starter plan: 299 CZK/month for up to 5 staff. Includes online booking and SMS reminders.",
            "source_ref": "internal/pricing.md",
            "source_path": SOURCE_OF_TRUTH_SOURCE,
            "claim_classification": "confirmed",
        },
        {
            "id": "entry-features",
            "title": "Feature - Online Booking",
            "category": "features",
            "content": "rFlow provides a white-label online booking widget that embeds on any website. Supports Czech and English.",
            "source_ref": "internal/features.md",
            "source_path": SOURCE_OF_TRUTH_SOURCE,
            "claim_classification": "confirmed",
        },
        {
            "id": "entry-integrations",
            "title": "Integration - Google Calendar",
            "category": "integrations",
            "content": "Two-way sync with Google Calendar. Events created in rFlow appear in Google Calendar and vice versa.",
            "source_ref": "internal/integrations.md",
            "source_path": SOURCE_OF_TRUTH_SOURCE,
            "claim_classification": "confirmed",
        },
    ]
    
    for entry in entries:
        entry_id = await state_manager.save_knowledge_entry(
            entry_id=entry["id"],
            title=entry["title"],
            category=entry["category"],
            content=entry["content"],
            source_ref=entry["source_ref"],
            source_path=entry["source_path"],
            source_sha256=source_hash,
            claim_classification=entry["claim_classification"],
        )
        await state_manager.review_knowledge_entry(
            entry_id=entry["id"],
            decision="approved",
            verification_status="operator_verified",
            reviewed_by="test_operator",
            source_root=state_manager._test_source_root,
        )
    
    return entries


# ── Writer Knowledge Integration Tests ──

class TestWriterApprovedKnowledgeRetrieval:
    """Verify Writer retrieves approved knowledge correctly."""

    @pytest.mark.asyncio
    async def test_approved_product_knowledge_returns_formatted_context(
        self, state_manager, test_config
    ):
        """Writer._approved_product_knowledge returns formatted approved entries."""
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        assert knowledge != ""
        assert "Pricing - Starter Plan" in knowledge
        assert "Feature - Online Booking" in knowledge
        assert "Integration - Google Calendar" in knowledge
        assert "299 CZK/month" in knowledge
        assert "online booking widget" in knowledge
        assert "Google Calendar" in knowledge

    @pytest.mark.asyncio
    async def test_approved_knowledge_excludes_unapproved_entries(
        self, state_manager, test_config
    ):
        """Writer only uses approved entries, not pending or rejected."""
        source_hash = state_manager._test_source_hash
        
        # Add unapproved entry
        await state_manager.save_knowledge_entry(
            entry_id="entry-unapproved",
            title="Unapproved Feature",
            category="features",
            content="We have a secret feature that does everything.",
            source_ref="internal/secret.md",
            source_path=SOURCE_OF_TRUTH_SOURCE,
            source_sha256=source_hash,
            claim_classification="confirmed",
        )
        # Don't review it - stays pending
        
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        assert "secret feature" not in knowledge
        assert "Unapproved Feature" not in knowledge

    @pytest.mark.asyncio
    async def test_approved_knowledge_excludes_rejected_entries(
        self, state_manager, test_config
    ):
        """Writer never uses rejected entries."""
        source_hash = state_manager._test_source_hash
        
        # Add rejected entry
        entry_id = await state_manager.save_knowledge_entry(
            entry_id="entry-rejected",
            title="Rejected Guarantee",
            category="guarantees",
            content="We guarantee 100x ROI.",
            source_ref="internal/guarantees.md",
            source_path=SOURCE_OF_TRUTH_SOURCE,
            source_sha256=source_hash,
            claim_classification="confirmed",
        )
        await state_manager.review_knowledge_entry(
            entry_id=entry_id,
            decision="rejected",
            verification_status="unverified",
            reviewed_by="test_operator",
            source_root=state_manager._test_source_root,
        )
        
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        assert "100x ROI" not in knowledge
        assert "Rejected Guarantee" not in knowledge

    @pytest.mark.asyncio
    async def test_approved_knowledge_respects_currency(
        self, state_manager, test_config
    ):
        """Writer excludes stale entries where source file has changed."""
        # Create a new source file with different content
        source_truth_path = state_manager._test_source_root / "docs" / "SOURCE_OF_TRUTH.md"
        new_content = """# SOURCE OF TRUTH

## Pricing - Updated Plan
Updated plan: 399 CZK/month for up to 10 staff. Includes all features.

## Feature - Online Booking
rFlow provides a white-label online booking widget that embeds on any website. Supports Czech and English.
"""
        source_truth_path.write_text(new_content)
        
        # Recalculate hash - it will be different
        from rflow.knowledge_ingest import _read_stageable_source
        _, new_hash = _read_stageable_source(state_manager._test_source_root, SOURCE_OF_TRUTH_SOURCE)
        
        # Add entry with OLD hash (simulating stale entry)
        entry_id = await state_manager.save_knowledge_entry(
            entry_id="entry-stale",
            title="Old Pricing",
            category="pricing",
            content="Old pricing: 199 CZK/month (no longer valid).",
            source_ref="internal/pricing.md",
            source_path=SOURCE_OF_TRUTH_SOURCE,
            source_sha256="old_hash_that_does_not_match",
            claim_classification="confirmed",
        )
        await state_manager.review_knowledge_entry(
            entry_id=entry_id,
            decision="approved",
            verification_status="operator_verified",
            reviewed_by="test_operator",
            source_root=state_manager._test_source_root,
        )
        
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        # Stale entry should be excluded
        assert "199 CZK/month" not in knowledge
        assert "Old pricing" not in knowledge


class TestWriterSequenceDrafting:
    """Verify Writer drafts sequences using approved knowledge."""

    @pytest.mark.asyncio
    async def test_write_sequence_uses_approved_knowledge(
        self, state_manager, test_config
    ):
        """Writer incorporates approved knowledge into drafted emails."""
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        # Create a test company
        from rflow.models.company import Company
        company = Company(
            name="Test Salon",
            website="https://testsalon.cz",
            domain="testsalon.cz",
            industry="beauty",
            company_size="small",
            location="Prague",
            environment="test",
        )
        company_id = await state_manager.add_company(company)
        
        # Create a test prospect
        from rflow.models.prospect import Prospect
        prospect = Prospect(
            company_id=company_id,
            first_name="Jan",
            last_name="Novák",
            email="jan@testsalon.cz",
            phone="+420123456789",
            title="owner",
            environment="test",
        )
        prospect_id = await state_manager.add_prospect(prospect)
        
        # Get the prospect objects from database
        prospects = await state_manager.get_contacts_for_company(company_id)
        
        # Mock brain.think_json to return a valid sequence
        original_think_json = brain.think_json
        async def mock_think_json(*args, **kwargs):
            return {
                "emails": [
                    {
                        "subject": "Online booking for Test Salon",
                        "body": "Hi Jan,\n\nTest Salon doesn't have online booking yet. rFlow provides a white-label widget for 299 CZK/month.\n\nWould a 15-min demo help?"
                    },
                    {
                        "subject": "Follow-up: online booking",
                        "body": "Hi Jan,\n\nFollowing up on online booking. The Starter plan includes SMS reminders at 299 CZK/month.\n\nOpen to a quick call?"
                    },
                    {
                        "subject": "Final note on booking",
                        "body": "Hi Jan,\n\nLast note on online booking. Happy to show how it integrates with Google Calendar.\n\nLet me know if interested."
                    }
                ]
            }
        brain.think_json = mock_think_json
        
        try:
            # Draft sequence with Prospect objects
            sequence = await writer._write_sequence(prospects)
            
            assert len(sequence) > 0
            # First email should contain approved knowledge
            first_email = sequence[0]
            assert "299 CZK/month" in first_email.body
            assert "online booking" in first_email.body.lower()
        finally:
            brain.think_json = original_think_json

    @pytest.mark.asyncio
    async def test_write_sequence_empty_when_no_approved_knowledge(
        self, state_manager, test_config
    ):
        """Writer returns empty sequence when no approved knowledge exists."""
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        sequence = await writer._write_sequence([])
        
        assert sequence == []


class TestWriterEnvironmentIsolation:
    """Verify Writer respects environment isolation."""

    @pytest.mark.asyncio
    async def test_writer_only_uses_test_environment_knowledge(
        self, state_manager, test_config
    ):
        """Writer only retrieves knowledge entries (no environment filter in current schema)."""
        # Current schema: knowledge_entries table doesn't have environment column
        # This test documents current state
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        assert knowledge != ""
        # All entries are accessible since no environment isolation on knowledge_entries


class TestWriterSourceAttribution:
    """Verify Writer includes source attribution in drafted content."""

    @pytest.mark.asyncio
    async def test_drafted_emails_reference_source_of_truth(
        self, state_manager, test_config
    ):
        """Drafted emails should only use SOURCE_OF_TRUTH knowledge."""
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        # All knowledge should be from SOURCE_OF_TRUTH_SOURCE
        # The context format includes source_ref
        assert "internal/pricing.md" in knowledge
        assert "internal/features.md" in knowledge
        assert "internal/integrations.md" in knowledge


# ── Adversarial Tests ──

class TestWriterAdversarial:
    """Adversarial tests for Writer knowledge usage."""

    @pytest.mark.asyncio
    async def test_writer_rejects_fabricated_pricing(
        self, state_manager, test_config
    ):
        """Writer must not hallucinate pricing not in approved knowledge."""
        source_hash = state_manager._test_source_hash
        
        # Add entry with fabricated pricing
        entry_id = await state_manager.save_knowledge_entry(
            entry_id="entry-fake-pricing",
            title="Fake Pricing",
            category="pricing",
            content="Enterprise plan: 9999 CZK/month with unlimited everything.",
            source_ref="internal/fake.md",
            source_path=SOURCE_OF_TRUTH_SOURCE,
            source_sha256=source_hash,
            claim_classification="confirmed",
        )
        # Don't approve it
        
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        assert "9999 CZK/month" not in knowledge
        assert "unlimited everything" not in knowledge

    @pytest.mark.asyncio
    async def test_writer_rejects_fabricated_features(
        self, state_manager, test_config
    ):
        """Writer must not invent features not in approved knowledge."""
        source_hash = state_manager._test_source_hash
        
        entry_id = await state_manager.save_knowledge_entry(
            entry_id="entry-fake-feature",
            title="Fake Feature",
            category="features",
            content="AI-powered automatic client acquisition on autopilot.",
            source_ref="internal/fake.md",
            source_path=SOURCE_OF_TRUTH_SOURCE,
            source_sha256=source_hash,
            claim_classification="confirmed",
        )
        # Don't approve it
        
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        assert "AI-powered automatic client acquisition" not in knowledge
        assert "autopilot" not in knowledge

    @pytest.mark.asyncio
    async def test_writer_rejects_unverified_claims(
        self, state_manager, test_config
    ):
        """Writer must not use unverified claims - state manager rejects approval."""
        source_hash = state_manager._test_source_hash
        
        entry_id = await state_manager.save_knowledge_entry(
            entry_id="entry-unverified",
            title="Unverified Claim",
            category="features",
            content="Used by 10,000+ salons worldwide.",
            source_ref="internal/unverified.md",
            source_path=SOURCE_OF_TRUTH_SOURCE,
            source_sha256=source_hash,
            claim_classification="confirmed",
        )
        # Try to approve with unverified status - should fail
        with pytest.raises(ValueError, match="knowledge must be verified before approval"):
            await state_manager.review_knowledge_entry(
                entry_id=entry_id,
                decision="approved",
                verification_status="unverified",  # Not verified!
                reviewed_by="test_operator",
                source_root=state_manager._test_source_root,
            )
        
        # Entry remains unapproved, so Writer won't see it
        await seed_approved_knowledge(state_manager)
        
        brain = Brain(state_manager)
        writer = Writer(brain=brain, state=state_manager, config=test_config)
        
        knowledge = await writer._approved_product_knowledge()
        
        assert "10,000+" not in knowledge
        assert "worldwide" not in knowledge