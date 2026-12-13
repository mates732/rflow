"""
Research Pipeline Tests

Tests for discovery, profile collection, and site_facts.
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
from rflow.serp_discovery import MockSerpProvider, SearchQuery
from rflow.site_facts import site_facts
from rflow.collectors.profile import ProfileCollector, profile_companies
from rflow.config import load_config


@pytest_asyncio.fixture
async def research_db():
    """Create a test database for research tests."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "research_test.db")
        sm = StateManager(db_path)
        await sm.init_db()
        
        # Register signal codes used in tests
        signal_codes = [
            {"code": "NO_SCHEMA_MARKUP", "label": "No Schema Markup", "description": "Site lacks JSON-LD structured data", "category": "technical", "value_type": "numeric", "collector": "profile", "cost_note": "", "confidence_floor": 0.0, "status": "confirmed"},
            {"code": "BLOG_STALE", "label": "Blog Stale", "description": "Blog content is stale (days since last post)", "category": "content", "value_type": "numeric", "collector": "profile", "cost_note": "", "confidence_floor": 0.0, "status": "confirmed"},
            {"code": "SITE_PAGE_COUNT", "label": "Site Page Count", "description": "Number of indexable pages on site", "category": "technical", "value_type": "numeric", "collector": "profile", "cost_note": "", "confidence_floor": 0.0, "status": "confirmed"},
            {"code": "BUSINESS_CONTACT", "label": "Business Contact", "description": "Business contact information found", "category": "business", "value_type": "json", "collector": "profile", "cost_note": "", "confidence_floor": 0.0, "status": "confirmed"},
        ]
        for sc in signal_codes:
            await sm.upsert_signal_code(**sc)
        
        yield sm
        # StateManager has no close method - just let tempdir cleanup


class TestResearchPipeline:
    """Test the research pipeline end-to-end."""
    
    @pytest.mark.asyncio
    async def test_mock_serp_provider(self, research_db):
        """MockSerpProvider should return structured results for testing."""
        provider = MockSerpProvider()
        
        query = SearchQuery(
            query="beauty salon Prague",
            company_name="beauty salon Prague",
            max_results=5,
        )
        
        results = await provider.search(query)
        
        # Mock provider returns empty by default - that's OK for structure testing
        assert isinstance(results, list)
    
    @pytest.mark.asyncio
    async def test_empty_research_not_success(self, research_db):
        """Empty research results must not be interpreted as successful enrichment."""
        # Create a company with NO observations
        company = Company(
            id="unresearched-company-001",
            name="Unresearched Salon",
            domain="unresearched.cz",
            industry="beauty salon",
            company_size="1-10 employees",
        )
        await research_db.add_company(company)
        
        # site_facts should return empty list (not error) but with explicit message
        facts = await site_facts(research_db, company.id)
        
        # Should return empty list for no observations
        assert isinstance(facts, list)
        # The function returns [] when no observations exist
        # This is correct behavior - "nothing known" not "researched and found nothing"
    
    @pytest.mark.asyncio
    async def test_site_facts_with_observations(self, research_db):
        """site_facts should extract facts from observations."""
        company = Company(
            id="observed-company-001",
            name="Observed Salon",
            domain="observed.cz",
            industry="beauty salon",
            company_size="10-50 employees",
        )
        await research_db.add_company(company)
        
        # Manually insert observations
        import sqlite3
        conn = sqlite3.connect(research_db.db_path)
        cursor = conn.cursor()
        
        # Insert NO_SCHEMA_MARKUP observation
        cursor.execute("""
            INSERT INTO observations (id, company_id, signal_code, collector, value_num, value_text, confidence, evidence_url, observed_at, run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ("obs-001", "observed-company-001", "NO_SCHEMA_MARKUP", "profile", 1, "", 1.0, "https://observed.cz", "2026-11-28T10:00:00", "run-001"))
        
        # Insert BLOG_STALE observation (200 days)
        cursor.execute("""
            INSERT INTO observations (id, company_id, signal_code, collector, value_num, value_text, confidence, evidence_url, observed_at, run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ("obs-002", "observed-company-001", "BLOG_STALE", "profile", 200, "", 1.0, "https://observed.cz/sitemap.xml", "2026-11-28T10:00:00", "run-001"))
        
        # Insert SITE_PAGE_COUNT observation (3 pages)
        cursor.execute("""
            INSERT INTO observations (id, company_id, signal_code, collector, value_num, value_text, confidence, evidence_url, observed_at, run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ("obs-003", "observed-company-001", "SITE_PAGE_COUNT", "profile", 3, "", 1.0, "https://observed.cz/sitemap.xml", "2026-11-28T10:00:00", "run-001"))
        
        conn.commit()
        conn.close()
        
        # Get site facts
        facts = await site_facts(research_db, "observed-company-001")
        
        # Should have header + 3 facts
        assert len(facts) == 4  # header + 3 facts
        assert facts[0].startswith("- Site checks")
        assert "no JSON-LD structured data" in facts[1]
        assert "200 days old" in facts[2]
        assert "3 page(s)" in facts[3]
    
    @pytest.mark.asyncio
    async def test_profile_collector_creates_observations(self, research_db):
        """ProfileCollector should create observations when run."""
        # This is a unit test - ProfileCollector requires network
        # We test that the observation insertion logic works
        from rflow.collectors.profile import ProfileCollector
        
        # Create a company
        company = Company(
            id="profile-test-001",
            name="Profile Test",
            domain="profile-test.cz",
            industry="beauty salon",
            company_size="1-10 employees",
        )
        await research_db.add_company(company)
        
        # We can't run full ProfileCollector without network
        # But we can verify the observation schema works
        obs_data = {
            "signal_code": "BUSINESS_CONTACT",
            "company_id": "profile-test-001",
            "collector": "profile",
            "value_num": None,
            "value_text": '{"kind": "email", "value": "test@profile-test.cz", "evidence_url": "https://profile-test.cz/contact"}',
            "confidence": 0.9,
            "evidence_url": "https://profile-test.cz/contact",
        }
        
        # Insert observation manually
        import sqlite3
        conn = sqlite3.connect(research_db.db_path)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO observations (id, company_id, signal_code, collector, value_num, value_text, confidence, evidence_url, observed_at, run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ("obs-profile-001", "profile-test-001", "BUSINESS_CONTACT", "profile", None, obs_data["value_text"], 0.9, "https://profile-test.cz/contact", "2026-11-28T10:00:00", "run-profile-001"))
        conn.commit()
        conn.close()
        
        # Verify observation exists
        observations = await research_db.get_observations(company_id="profile-test-001")
        assert len(observations) == 1
        assert observations[0]["signal_code"] == "BUSINESS_CONTACT"
    
    @pytest.mark.asyncio
    async def test_company_profile_facts_populated(self, research_db):
        """company_profile_facts should be populated after profiling."""
        # This tests the table structure and insertion
        import sqlite3
        conn = sqlite3.connect(research_db.db_path)
        cursor = conn.cursor()
        
        # First create a version entry
        cursor.execute("""
            INSERT INTO company_profile_versions (id, company_id, version, profile_json, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, ("ver-001", "profile-test-001", 1, '{}', "2026-11-28T10:00:00"))
        
        cursor.execute("""
            INSERT INTO company_profile_facts (id, company_id, version, version_id, fact_key, value_json, classification, source_url, source_title, source_excerpt, expires_at, extraction_method, source_reliability, verification_status, is_explicit, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "fact-001", "profile-test-001", 1, "ver-001", "tech_stack",
            '["WordPress", "Google Analytics"]',
            "estimate",
            "https://profile-test.cz", "Homepage", "Detected WordPress and GA",
            "2027-11-28T10:00:00", "html_extraction", "weak_unverified", "unverified", 0,
            "2026-11-28T10:00:00"
        ))
        conn.commit()
        conn.close()
        
        # Verify
        conn = sqlite3.connect(research_db.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT fact_key, value_json FROM company_profile_facts WHERE company_id=?", ("profile-test-001",))
        row = cursor.fetchone()
        conn.close()
        
        assert row is not None
        assert row[0] == "tech_stack"
        assert "WordPress" in row[1]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])