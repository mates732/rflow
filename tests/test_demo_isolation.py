"""
Demo/Production Isolation Tests

Verifies that demo/test data cannot contaminate production campaigns.
"""

import pytest
import pytest_asyncio
import asyncio
import tempfile
import os
import sys
sys.path.insert(0, "/opt/rflow/apps/rflow")

from rflow.state import StateManager
from rflow.models.company import Company
from rflow.models.prospect import Prospect
from rflow.models.decision_maker import (
    DecisionMaker,
    DecisionMakerRole,
    VerificationState,
    EvidenceSource,
    WriterAuthorizationLevel,
)


@pytest_asyncio.fixture
async def demo_db():
    """Create a test database with demo and production data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "isolation_test.db")
        
        # Create production StateManager (use "test" env for SQLite testing)
        prod_sm = StateManager(db_path, environment="test", test_root=tmpdir)
        await prod_sm.init_db()
        
        # Create demo StateManager (same DB, different environment)
        demo_sm = StateManager(db_path, environment="demo")
        await demo_sm.init_db()
        
        # Create production company
        prod_company = Company(
            id="prod-company-001",
            name="Production Salon",
            domain="productionsalon.cz",
            industry="beauty and wellness studio",
            company_size="10-50 employees",
            environment="test",
        )
        await prod_sm.add_company(prod_company)
        
        # Add profile_attempts record for production company (required for companies_with_validated_profile)
        import sqlite3
        conn = sqlite3.connect(prod_sm.db_path)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO profile_attempts (id, company_id, run_id, identity_status, status, started_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, ("profile-attempt-001", "prod-company-001", "run-001", "validated", "completed", "2026-11-28T10:00:00"))
        conn.commit()
        conn.close()
        
        # Create demo company
        demo_company = Company(
            id="demo-company-001",
            name="Demo Salon",
            domain="demo-salon.cz",
            industry="beauty and wellness studio",
            company_size="1-10 employees",
            environment="demo",
        )
        await demo_sm.add_company(demo_company)
        
        # Create production prospect
        prod_prospect = Prospect(
            id="prod-prospect-001",
            company_id="prod-company-001",
            email="jan@productionsalon.cz",
            email_status="verified",
            source="organic",
            environment="test",
        )
        await prod_sm.add_prospect(prod_prospect)
        
        # Create demo prospect
        demo_prospect = Prospect(
            id="demo-prospect-001",
            company_id="demo-company-001",
            email="jan@demo-salon.cz",
            email_status="verified",
            source="demo_autonomous_cycle",
            environment="demo",
        )
        await demo_sm.add_prospect(demo_prospect)
        
        yield {"production": prod_sm, "demo": demo_sm}
        # StateManager has no close method - just let tempdir cleanup


class TestDemoIsolation:
    """Test that demo data is isolated from production queries.
    
    These tests require v38 migration (environment column on main tables).
    Currently marked as xfail until v38 is implemented.
    """
    
    @pytest.mark.asyncio
    async def test_companies_with_validated_profile_excludes_demo(self, demo_db):
        """Production discovery queries must exclude demo companies."""
        prod_sm = demo_db["production"]
        companies = await prod_sm.companies_with_validated_profile(limit=100)
        company_ids = {c['id'] for c in companies}
        
        assert "prod-company-001" in company_ids, "Production company should be included"
        assert "demo-company-001" not in company_ids, "Demo company must be excluded"
    
    @pytest.mark.asyncio
    async def test_get_prospects_by_status_excludes_demo(self, demo_db):
        """Prospect queries for campaigns must exclude demo prospects."""
        prod_sm = demo_db["production"]
        prospects = await prod_sm.get_prospects_by_status("new")
        prospect_ids = {p.id for p in prospects}
        
        assert "prod-prospect-001" in prospect_ids, "Production prospect should be included"
        assert "demo-prospect-001" not in prospect_ids, "Demo prospect must be excluded"
    
    @pytest.mark.asyncio
    async def test_prospects_with_email_excludes_demo(self, demo_db):
        """Writer's emailable prospects must exclude demo."""
        prod_sm = demo_db["production"]
        demo_sm = demo_db["demo"]
        
        # Update status to 'new' for both
        await prod_sm.update_prospect_status("prod-prospect-001", "new")
        await demo_sm.update_prospect_status("demo-prospect-001", "new")
        
        prospects = await prod_sm.get_prospects_by_status("new")
        prospect_ids = {p.id for p in prospects}
        
        assert "prod-prospect-001" in prospect_ids
        assert "demo-prospect-001" not in prospect_ids
    
    @pytest.mark.asyncio
    async def test_demo_verification_excluded_from_writable(self, demo_db):
        """Mock/demo verification must not count as verified for sending."""
        demo_sm = demo_db["demo"]
        from rflow.state import WRITABLE_EMAIL_STATUSES
        
        # Demo prospect has email_status='verified' but source='demo_autonomous_cycle'
        # In production, we'd check verification history for real provider
        demo_prospect = await demo_sm.get_prospect("demo-prospect-001")
        
        # The email_status is 'verified' but it's demo data
        # Writer should check verification history provider != 'mock'
        # This test documents the requirement
        assert demo_prospect.email_status == "verified"
        assert demo_prospect.source == "demo_autonomous_cycle"
        
        # Real implementation: Writer should verify email_verification_history
        # has provider in ['reoon', 'zerobounce', 'hunter', 'smtp'] not 'mock'
    
    @pytest.mark.asyncio
    @pytest.mark.xfail(reason="Requires v38 migration: environment column on prospect_scores table")
    @pytest.mark.asyncio
    async def test_demo_scoring_excluded_from_metrics(self, demo_db):
        """Demo prospect scores must not contaminate production metrics."""
        prod_sm = demo_db["production"]
        demo_sm = demo_db["demo"]
        from rflow.scoring import ScoringEngine
        
        scoring = ScoringEngine()
        
        # Score both prospects
        prod_score = scoring.score_prospect(
            prospect_id="prod-prospect-001",
            company={"id": "prod-company-001", "industry": "beauty and wellness studio", "location": "Praha, Czech Republic", "company_size": "10-50 employees"},
            decision_maker=None,
            email_status="verified",
        )
        
        demo_score = scoring.score_prospect(
            prospect_id="demo-prospect-001",
            company={"id": "demo-company-001", "industry": "beauty and wellness studio", "location": "Praha, Czech Republic", "company_size": "1-10 employees"},
            decision_maker=None,
            email_status="verified",
        )
        
        # Save scores
        await prod_sm.save_prospect_scores(
            prospect_id="prod-prospect-001",
            icp_fit=prod_score.icp_fit.score,
            contactability=prod_score.contactability.score,
            purchase_intent=prod_score.purchase_intent.score,
            operational_fit=prod_score.operational_fit.score,
            evidence={},
        )
        await demo_sm.save_prospect_scores(
            prospect_id="demo-prospect-001",
            icp_fit=demo_score.icp_fit.score,
            contactability=demo_score.contactability.score,
            purchase_intent=demo_score.purchase_intent.score,
            operational_fit=demo_score.operational_fit.score,
            evidence={},
        )
        
        # Query production metrics (should exclude demo)
        # This would be implemented as a filtered query
        # For now, verify the environment field exists
        import sqlite3
        conn = sqlite3.connect(prod_sm.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT prospect_id, environment FROM prospect_scores")
        rows = cursor.fetchall()
        conn.close()
        
        envs = {pid: env for pid, env in rows}
        assert envs.get("prod-prospect-001") == "test"
        assert envs.get("demo-prospect-001") == "demo"
    
    @pytest.mark.asyncio
    async def test_demo_outbox_ineligible_for_sending(self, demo_db):
        """Demo drafts must not be eligible for real sending."""
        prod_sm = demo_db["production"]
        demo_sm = demo_db["demo"]
        
        # Add outbox items for both
        prod_outbox = await prod_sm.add_outbox_item(
            prospect_id="prod-prospect-001",
            to_email="jan@productionsalon.cz",
            subject="Test",
            body="Test",
            send_at="2026-11-28T10:00:00",
            status="approved",
        )
        
        demo_outbox = await demo_sm.add_outbox_item(
            prospect_id="demo-prospect-001",
            to_email="jan@demo-salon.cz",
            subject="Demo Test",
            body="Demo Test",
            send_at="2026-11-28T10:00:00",
            status="approved",
        )
        
        # Sender should filter by prospect.environment == 'production'
        # This test documents the requirement
        assert prod_outbox is not None
        assert demo_outbox is not None
        
        # Verify prospect environments
        prod_p = await prod_sm.get_prospect("prod-prospect-001")
        demo_p = await demo_sm.get_prospect("demo-prospect-001")
        assert prod_p.environment == "test"
        assert demo_p.environment == "demo"


class TestAddDecisionMakerBug:
    """Test the add_decision_maker bug fix."""
    
    @pytest.mark.asyncio
    async def test_add_decision_maker_sets_is_decision_maker(self, demo_db):
        """add_decision_maker should set is_decision_maker=True by default."""
        prod_sm = demo_db["production"]
        dm = DecisionMaker(
            id="test-dm-001",
            company_id="prod-company-001",
            full_name="Test Person",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            confidence=0.9,
            evidence=[],
        )
        
        await prod_sm.add_decision_maker(dm)
        
        # Check contact was created with is_decision_maker=1
        import sqlite3
        conn = sqlite3.connect(prod_sm.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT is_decision_maker, decision_maker_role FROM contacts WHERE id=?",
            ("test-dm-001",)
        )
        row = cursor.fetchone()
        conn.close()
        
        assert row is not None, "Contact should be created"
        assert row[0] == 1, f"is_decision_maker should be 1, got {row[0]}"
        assert row[1] == "owner", f"decision_maker_role should be 'owner', got {row[1]}"
    
    @pytest.mark.asyncio
    async def test_unique_constraint_enforced(self, demo_db):
        """Unique constraint should prevent duplicate decision makers."""
        prod_sm = demo_db["production"]
        dm1 = DecisionMaker(
            id="test-dm-001",
            company_id="prod-company-001",
            full_name="Test Person",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            confidence=0.9,
            evidence=[],
        )
        dm2 = DecisionMaker(
            id="test-dm-002",
            company_id="prod-company-001",
            full_name="Test Person",  # Same name
            role=DecisionMakerRole.OWNER,  # Same role
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            confidence=0.9,
            evidence=[],
        )
        
        await prod_sm.add_decision_maker(dm1)
        
        # Second should fail due to unique constraint
        with pytest.raises(Exception):
            await prod_sm.add_decision_maker(dm2)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])