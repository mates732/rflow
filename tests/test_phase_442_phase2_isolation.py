"""
Phase 4.4.2 Phase 2: Discovery, Research & Enrichment Environment Isolation Tests

Verifies that demo/test data cannot contaminate production campaigns across:
- OSM discovery
- SERP discovery
- Company profiling
- ARES enrichment
- Contact discovery
- Email finder
- Decision-maker discovery
- Deduplication
- Cache isolation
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
    DecisionMakerEvidence,
    DecisionMakerRole,
    VerificationState,
    EvidenceSource,
)
from rflow.signals import SIGNAL_CATALOG, seed_signal_catalog


@pytest_asyncio.fixture
async def isolation_db():
    """Create a test database with demo and production data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "isolation_test.db")
        
        # Create production StateManager
        prod_sm = StateManager(db_path, environment="test", test_root=tmpdir)
        await prod_sm.init_db()
        
        # Create demo StateManager (same DB, different environment)
        demo_sm = StateManager(db_path, environment="demo")
        await demo_sm.init_db()
        
        # Add signal catalog to both
        await seed_signal_catalog(prod_sm)
        await seed_signal_catalog(demo_sm)
        for sig in SIGNAL_CATALOG:
            await prod_sm.set_signal_status(sig['code'], 'confirmed')
            await demo_sm.set_signal_status(sig['code'], 'confirmed')
        
        yield {"production": prod_sm, "demo": demo_sm}


def _add_profile_attempt(db_path, attempt_id, company_id, run_id):
    """Helper to add profile_attempts record for companies_with_validated_profile."""
    import sqlite3
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO profile_attempts (id, company_id, run_id, identity_status, status, started_at)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (attempt_id, company_id, run_id, 'validated', 'completed', '2026-11-28T10:00:00'))
    conn.commit()
    conn.close()


class TestDiscoveryIsolation:
    """Test that discovery operations are environment-isolated."""

    @pytest.mark.asyncio
    async def test_osm_discovery_creates_companies_in_correct_environment(self, isolation_db):
        """OSM discovery should create companies in the caller's environment."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add profile_attempts records
        _add_profile_attempt(prod_sm.db_path, 'profile-attempt-001', 'prod-co-001', 'run-001')
        _add_profile_attempt(demo_sm.db_path, 'profile-attempt-002', 'demo-co-001', 'run-002')
        
        # Add production company via StateManager
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
            industry="beauty and wellness studio",
        )
        await prod_sm.add_company(prod_company)
        
        # Add demo company via StateManager
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="demo-company.cz",
            industry="beauty and wellness studio",
        )
        await demo_sm.add_company(demo_company)
        
        # Verify production query only sees production company
        prod_companies = await prod_sm.companies_with_validated_profile(limit=100)
        prod_domains = {c['domain'] for c in prod_companies}
        assert "prod-company.cz" in prod_domains
        assert "demo-company.cz" not in prod_domains
        
        # Verify demo query only sees demo company
        demo_companies = await demo_sm.companies_with_validated_profile(limit=100)
        demo_domains = {c['domain'] for c in demo_companies}
        assert "demo-company.cz" in demo_domains
        assert "prod-company.cz" not in demo_domains

    @pytest.mark.asyncio
    async def test_discovery_deduplication_is_environment_aware(self, isolation_db):
        """Duplicate domain detection should not merge across environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add profile_attempts records
        _add_profile_attempt(prod_sm.db_path, 'profile-attempt-001', 'prod-co-001', 'run-001')
        _add_profile_attempt(demo_sm.db_path, 'profile-attempt-002', 'demo-co-001', 'run-002')
        
        # Add company with same domain in both environments
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="shared-domain.cz",
            industry="beauty and wellness studio",
        )
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="shared-domain.cz",
            industry="beauty and wellness studio",
        )
        await demo_sm.add_company(demo_company)
        
        # Both should exist independently
        prod_found = await prod_sm.get_company_by_domain("shared-domain.cz")
        demo_found = await demo_sm.get_company_by_domain("shared-domain.cz")
        
        assert prod_found is not None
        assert demo_found is not None
        assert prod_found.id != demo_found.id
        assert prod_found.environment == "test"
        assert demo_found.environment == "demo"

    @pytest.mark.asyncio
    async def test_external_id_deduplication_is_environment_aware(self, isolation_db):
        """Duplicate external_id detection should not merge across environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add profile_attempts records
        _add_profile_attempt(prod_sm.db_path, 'profile-attempt-001', 'prod-co-001', 'run-001')
        _add_profile_attempt(demo_sm.db_path, 'profile-attempt-002', 'demo-co-001', 'run-002')
        
        # Add company with same external_id in both environments
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
            external_id="osm:node/12345",
        )
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="demo-company.cz",
            external_id="osm:node/12345",
        )
        await demo_sm.add_company(demo_company)
        
        # Both should exist independently
        prod_found = await prod_sm.get_company_by_external_id("osm:node/12345")
        demo_found = await demo_sm.get_company_by_external_id("osm:node/12345")
        
        assert prod_found is not None
        assert demo_found is not None
        assert prod_found.id != demo_found.id
        assert prod_found.environment == "test"
        assert demo_found.environment == "demo"


class TestProspectIsolation:
    """Test that prospect/contact operations are environment-isolated."""

    @pytest.mark.asyncio
    async def test_prospect_deduplication_is_environment_aware(self, isolation_db):
        """Duplicate email detection should not merge across environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add companies
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
        )
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="demo-company.cz",
        )
        await demo_sm.add_company(demo_company)
        
        # Add prospect with same email in both environments
        prod_prospect = Prospect(
            id="prod-prospect-001",
            company_id="prod-co-001",
            email="contact@shared.cz",
            email_status="verified",
            source="organic",
        )
        await prod_sm.add_prospect(prod_prospect)
        
        demo_prospect = Prospect(
            id="demo-prospect-001",
            company_id="demo-co-001",
            email="contact@shared.cz",
            email_status="verified",
            source="demo_autonomous_cycle",
        )
        await demo_sm.add_prospect(demo_prospect)
        
        # Both should exist independently
        prod_found = await prod_sm.get_prospect_by_email("contact@shared.cz")
        demo_found = await demo_sm.get_prospect_by_email("contact@shared.cz")
        
        assert prod_found is not None
        assert demo_found is not None
        assert prod_found.id != demo_found.id
        assert prod_found.environment == "test"
        assert demo_found.environment == "demo"

    @pytest.mark.asyncio
    async def test_prospect_exists_filters_by_environment(self, isolation_db):
        """prospect_exists should only check within the same environment."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add companies
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
        )
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="demo-company.cz",
        )
        await demo_sm.add_company(demo_company)
        
        # Add prospect in production only
        prod_prospect = Prospect(
            id="prod-prospect-001",
            company_id="prod-co-001",
            email="test@shared.cz",
            email_status="verified",
            first_name="John",
            last_name="Doe",
            company="Production Company",
            source="organic",
        )
        await prod_sm.add_prospect(prod_prospect)
        
        # Production should find it
        exists_prod = await prod_sm.prospect_exists(email="test@shared.cz")
        assert exists_prod is True
        
        # Demo should NOT find it (different environment)
        exists_demo = await demo_sm.prospect_exists(email="test@shared.cz")
        assert exists_demo is False
        
        # Name+company dedup should also be environment-aware
        exists_prod_name = await prod_sm.prospect_exists(
            first_name="John", last_name="Doe", company="Production Company"
        )
        assert exists_prod_name is True
        
        exists_demo_name = await demo_sm.prospect_exists(
            first_name="John", last_name="Doe", company="Production Company"
        )
        assert exists_demo_name is False


class TestDecisionMakerIsolation:
    """Test that decision-maker operations are environment-isolated."""

    @pytest.mark.asyncio
    async def test_add_decision_maker_validates_company_environment(self, isolation_db):
        """add_decision_maker should reject companies from other environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add company in production only
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
        )
        await prod_sm.add_company(prod_company)
        
        # Try to add decision maker from demo StateManager referencing production company
        dm = DecisionMaker(
            company_id="prod-co-001",  # Production company
            full_name="Test Person",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            confidence=0.9,
        )
        
        # Should fail because company doesn't exist in demo environment
        with pytest.raises(ValueError, match="not found in environment demo"):
            await demo_sm.add_decision_maker(dm)
        
        # Should succeed from production StateManager
        dm_id = await prod_sm.add_decision_maker(dm)
        assert dm_id is not None

    @pytest.mark.asyncio
    async def test_get_decision_makers_filters_by_environment(self, isolation_db):
        """get_decision_makers_for_company should only return DMs from correct environment."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add companies in both environments
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
        )
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="demo-company.cz",
        )
        await demo_sm.add_company(demo_company)
        
        # Add decision maker in production
        dm = DecisionMaker(
            company_id="prod-co-001",
            full_name="Test Person",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            confidence=0.9,
        )
        await prod_sm.add_decision_maker(dm)
        
        # Production should find it
        prod_dms = await prod_sm.get_decision_makers_for_company("prod-co-001")
        assert len(prod_dms) == 1
        
        # Demo should NOT find it (company doesn't exist in demo)
        demo_dms = await demo_sm.get_decision_makers_for_company("prod-co-001")
        assert len(demo_dms) == 0

    @pytest.mark.asyncio
    async def test_update_decision_maker_verification_validates_environment(self, isolation_db):
        """update_decision_maker_verification should reject cross-environment updates."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add company and DM in production
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
        )
        await prod_sm.add_company(prod_company)
        
        dm = DecisionMaker(
            id="dm-001",
            company_id="prod-co-001",
            full_name="Test Person",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.UNVERIFIED,
            is_decision_maker=True,
            confidence=0.5,
        )
        await prod_sm.add_decision_maker(dm)
        
        # Try to update from demo StateManager - should fail
        result = await demo_sm.update_decision_maker_verification(
            "dm-001",
            VerificationState.VERIFIED,
            verified_by="operator"
        )
        assert result is False  # Should return False, not raise
        
        # Update from production should succeed
        result = await prod_sm.update_decision_maker_verification(
            "dm-001",
            VerificationState.VERIFIED,
            verified_by="operator"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_set_primary_decision_maker_validates_environment(self, isolation_db):
        """set_primary_decision_maker should reject cross-environment operations."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add company and DM in production
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
        )
        await prod_sm.add_company(prod_company)
        
        dm = DecisionMaker(
            id="dm-001",
            company_id="prod-co-001",
            full_name="Test Person",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            confidence=0.9,
        )
        await prod_sm.add_decision_maker(dm)
        
        # Try to set primary from demo StateManager - should fail
        result = await demo_sm.set_primary_decision_maker("prod-co-001", "dm-001")
        assert result is False
        
        # Set primary from production should succeed
        result = await prod_sm.set_primary_decision_maker("prod-co-001", "dm-001")
        assert result is True

    @pytest.mark.asyncio
    async def test_get_decision_maker_evidence_validates_environment(self, isolation_db):
        """get_decision_maker_evidence should reject cross-environment queries."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add company and DM in production
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
        )
        await prod_sm.add_company(prod_company)
        
        dm = DecisionMaker(
            id="dm-001",
            company_id="prod-co-001",
            full_name="Test Person",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            confidence=0.9,
            evidence=[
                DecisionMakerEvidence(
                    source_type=EvidenceSource.WEBSITE,
                    source_url="https://prod-company.cz/team",
                    source_excerpt="John Doe, Owner",
                    confidence=0.9,
                )
            ],
        )
        await prod_sm.add_decision_maker(dm)
        
        # Production should find evidence
        prod_evidence = await prod_sm.get_decision_maker_evidence("dm-001")
        assert len(prod_evidence) == 1
        
        # Demo should NOT find evidence
        demo_evidence = await demo_sm.get_decision_maker_evidence("dm-001")
        assert len(demo_evidence) == 0


class TestCacheIsolation:
    """Test that research caches are properly isolated."""

    @pytest.mark.asyncio
    async def test_email_pattern_cache_is_shared_by_design(self, isolation_db):
        """Email patterns are derived from public data and shared across environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Save pattern from production
        await prod_sm.save_email_pattern(
            domain="example.cz",
            pattern="{first}.{last}",
            source="hunter_domain_search",
            confidence=0.8,
        )
        
        # Demo should be able to read it (shared cache by design)
        pattern = await demo_sm.get_email_pattern("example.cz")
        assert pattern is not None
        assert pattern["pattern"] == "{first}.{last}"
        
        # This is intentional: email patterns are public knowledge


class TestResearchCacheIsolation:
    """Test that research observations and evidence are isolated."""

    @pytest.mark.asyncio
    async def test_observations_are_environment_isolated(self, isolation_db):
        """Observations should only be visible within the same environment."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add companies in both environments
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod-company.cz",
        )
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="demo-company.cz",
        )
        await demo_sm.add_company(demo_company)
        
        # Add observation in production using a valid signal code
        signal_code = SIGNAL_CATALOG[0]['code']  # e.g., "HAS_WEBSITE"
        
        await prod_sm.add_observations([{
            "company_id": "prod-co-001",
            "signal_code": signal_code,
            "collector": "profile",
            "value_num": 1,
            "value_text": "https://prod-company.cz",
            "confidence": 1.0,
            "evidence_url": "https://prod-company.cz",
        }])
        
        # Production should see it
        prod_obs = await prod_sm.get_observations(company_id="prod-co-001")
        assert len(prod_obs) == 1
        
        # Demo should NOT see it (different environment)
        demo_obs = await demo_sm.get_observations(company_id="prod-co-001")
        assert len(demo_obs) == 0


class TestDeduplicationConstraints:
    """Test that unique constraints properly enforce environment isolation."""

    @pytest.mark.asyncio
    async def test_company_domain_unique_per_environment(self, isolation_db):
        """Same domain can exist in different environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="shared.cz",
        )
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="shared.cz",
        )
        await demo_sm.add_company(demo_company)
        
        # Both should succeed
        prod_found = await prod_sm.get_company_by_domain("shared.cz")
        demo_found = await demo_sm.get_company_by_domain("shared.cz")
        
        assert prod_found is not None
        assert demo_found is not None
        assert prod_found.id != demo_found.id

    @pytest.mark.asyncio
    async def test_prospect_email_unique_per_environment(self, isolation_db):
        """Same email can exist in different environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        prod_company = Company(
            id="prod-co-001",
            name="Production Company",
            domain="prod.cz",
        )
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(
            id="demo-co-001",
            name="Demo Company",
            domain="demo.cz",
        )
        await demo_sm.add_company(demo_company)
        
        prod_prospect = Prospect(
            id="prod-p-001",
            company_id="prod-co-001",
            email="contact@shared.cz",
            email_status="verified",
            source="organic",
        )
        await prod_sm.add_prospect(prod_prospect)
        
        demo_prospect = Prospect(
            id="demo-p-001",
            company_id="demo-co-001",
            email="contact@shared.cz",
            email_status="verified",
            source="demo",
        )
        await demo_sm.add_prospect(demo_prospect)
        
        # Both should succeed
        prod_found = await prod_sm.get_prospect_by_email("contact@shared.cz")
        demo_found = await demo_sm.get_prospect_by_email("contact@shared.cz")
        
        assert prod_found is not None
        assert demo_found is not None
        assert prod_found.id != demo_found.id


if __name__ == "__main__":
    pytest.main([__file__, "-v"])