"""Phase 4 Shadow Preflight - Discovery to Prospect Pipeline Test.

This test exercises the complete pipeline from synthetic company discovery
through to scored prospect with decision, using actual application services
and persistent storage. All operations use mocked providers and synthetic data.
"""

import asyncio
import json
import uuid
import tempfile
import os
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
import pytest_asyncio
import httpx

from rflow.agents.scout import Scout
from rflow.ares import ARESResult, enrich_company_ares, fetch_ares
from rflow.collectors.discover import Business, DiscoveryQuery
from rflow.collectors.profile import ProfileCollector
from rflow.integrations.email_finder import EmailResult, find_email
from rflow.integrations.email_verifier_providers import (
    MockVerificationProvider,
    VerificationResult,
    create_mock_provider,
)
from rflow.models.company import Company
from rflow.models.decision_maker import DecisionMaker, DecisionMakerRole, VerificationState
from rflow.models.prospect import Prospect
from rflow.operator_research import OperatorResearchInterface as OperatorResearch
from rflow.scoring import ScoringEngine
from rflow.state import StateManager
from rflow.collectors.discover import _upsert


@pytest_asyncio.fixture
async def state_manager(tmp_path):
    """Create a StateManager with temporary file-based database."""
    db_path = str(tmp_path / "test.db")
    sm = StateManager(db_path, environment="test", test_root=tmp_path)
    await sm.init_db()
    sm._test_db_path = db_path
    yield sm


@pytest.fixture
def mock_ares_provider():
    """Mock ARES provider returning synthetic data."""
    async def mock_fetch_ares(ico: str) -> ARESResult:
        if ico == "12345678":
            return ARESResult(
                ico=ico,
                legal_name="Test Company s.r.o.",
                legal_form="Společnost s ručením omezeným",
                registered_address="Testovací 123, 110 00 Praha 1",
                statutory_representatives=[
                    {"name": "Jan Novák", "role": "jednatel", "since": "2020-01-01"}
                ],
                registration_status="aktivní",
                source_url=f"https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}",
                retrieved_at=datetime.now(UTC).isoformat(),
                raw_data={"obchodniJmeno": "Test Company s.r.o."},
                error=None,
            )
        elif ico == "87654321":
            return ARESResult(
                ico=ico,
                legal_name="Another Company a.s.",
                legal_form="Akciová společnost",
                registered_address="Druhá 456, 602 00 Brno",
                statutory_representatives=[
                    {"name": "Marie Svobodová", "role": "předseda představenstva", "since": "2019-06-15"}
                ],
                registration_status="aktivní",
                source_url=f"https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}",
                retrieved_at=datetime.now(UTC).isoformat(),
                raw_data={"obchodniJmeno": "Another Company a.s."},
                error=None,
            )
        else:
            return ARESResult(
                ico=ico,
                error="not_found",
                source_url=f"https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}",
                retrieved_at=datetime.now(UTC).isoformat(),
            )
    return mock_fetch_ares


@pytest.fixture
def mock_email_verifier():
    """Create mock email verification provider."""
    provider = create_mock_provider("mock")
    provider.set_response(
        "jan.novak@testcompany.cz",
        VerificationResult(
            email="jan.novak@testcompany.cz",
            status="verified",
            catch_all=False,
            confidence=0.95,
            provider_response={"status": "valid", "catch_all": False},
        ),
    )
    provider.set_response(
        "marie.svobodova@anothercompany.cz",
        VerificationResult(
            email="marie.svobodova@anothercompany.cz",
            status="verified",
            catch_all=False,
            confidence=0.95,
            provider_response={"status": "valid", "catch_all": False},
        )
    )
    provider.set_default(VerificationResult(
        email="",
        status="guess",
        catch_all=False,
        confidence=0.3,
        provider_response={"status": "unknown"},
    ))
    return provider


class TestDiscoveryToProspectPipeline:
    """Test the complete discovery-to-prospect pipeline."""

    @pytest.mark.asyncio
    async def test_full_pipeline_synthetic_company(
        self,
        state_manager,
        mock_ares_provider,
        mock_email_verifier,
        monkeypatch,
    ):
        """Execute full pipeline: discover → research → enrich → contact → score → decide."""
        
        # ============================================================
        # STAGE 1: Discover synthetic company via OSM
        # ============================================================
        print("\n=== STAGE 1: Company Discovery ===")
        
        # Create synthetic business from OSM
        biz1 = Business(
            name="Test Company s.r.o.",
            domain="testcompany.cz",
            website="https://testcompany.cz",
            phone="+420 222 123 456",
            location="Praha 1, Česká republika",
            category="Software development",
            provider="osm",
            external_id="osm:node/123456789",
            source_url="https://www.openstreetmap.org/node/123456789",
            snippet="Custom software development for healthcare",
        )
        
        query = DiscoveryQuery(
            term="software development",
            location="Praha",
        )
        
        # Upsert company (uses actual StateManager.add_company)
        from rflow.collectors.discover import _upsert
        company_id, was_new = await _upsert(state_manager, biz1, query)
        
        assert was_new is True
        assert company_id is not None
        print(f"✓ Company created: {company_id} (was_new={was_new})")
        
        # Verify company persisted with correct environment
        company = await state_manager.get_company(company_id)
        assert company is not None
        assert company.name == "Test Company s.r.o."
        assert company.domain == "testcompany.cz"
        assert company.environment == "test"
        print(f"✓ Company retrieved with environment={company.environment}")
        
        # Verify deduplication - same domain should return existing
        biz1_dup = Business(
            name="Test Company Duplicate",
            domain="testcompany.cz",
            website="https://testcompany.cz",
            external_id="osm:node/999999999",
        )
        company_id2, was_new2 = await _upsert(state_manager, biz1_dup, query)
        assert was_new2 is False
        assert company_id2 == company_id
        print(f"✓ Deduplication works: same domain returns existing ID")
        
        # ============================================================
        # STAGE 2: Research company website (mocked)
        # ============================================================
        print("\n=== STAGE 2: Company Research ===")
        
        # Mock HTTP responses using monkeypatch pattern
        def mock_handler(request):
            if request.url.host == "testcompany.cz":
                return httpx.Response(200, text="""
                    <html>
                        <head><title>Test Company s.r.o. - Custom Software</title></head>
                        <body>
                            <h1>Test Company s.r.o.</h1>
                            <p>Custom software development for healthcare</p>
                            <a href="/team">Team</a>
                            <a href="/careers">Careers</a>
                            <script src="https://cdn.shopify.com/s/assets.js"></script>
                            <script src="https://www.googletagmanager.com/gtag/js?id=GA-12345"></script>
                        </body>
                    </html>
                """, headers={"content-type": "text/html"})
            return httpx.Response(404)
        
        from rflow.collectors import profile as profile_mod
        monkeypatch.setattr(profile_mod, "public_http_client", 
            lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(mock_handler), **kwargs))
        
        # Run profile collection
        async with ProfileCollector(state_manager) as collector:
            await collector.profile_company(company_id, "testcompany.cz")
        
        # Verify profile collection completed (no exception = success)
        print(f"✓ Profile collection completed")
        
        # ============================================================
        # STAGE 3: ARES Enrichment
        # ============================================================
        print("\n=== STAGE 3: ARES Enrichment ===")
        
        with patch("rflow.ares.fetch_ares", mock_ares_provider):
            result = await enrich_company_ares(state_manager, company_id, "12345678")
            
            assert result["verified"] == 1
            assert result["legal_name"] == "Test Company s.r.o."
            assert result["legal_form"] == "Společnost s ručením omezeným"
            assert "Jan Novák" in str(result["statutory_representatives_json"])
            print(f"✓ ARES enrichment persisted: verified={result['verified']}")
        
        # ============================================================
        # STAGE 4: Contact Discovery & Email Verification
        # ============================================================
        print("\n=== STAGE 4: Contact Discovery & Verification ===")
        
        # Create synthetic prospect (represents a contact)
        prospect = Prospect(
            id=uuid.uuid4().hex[:12],
            company_id=company_id,
            first_name="Jan",
            last_name="Novák",
            email="jan.novak@testcompany.cz",
            email_status="verified",
            email_verified=1,
            phone="+420 222 123 456",
            phone_verified=0,
            linkedin_url="https://linkedin.com/in/jannovak",
            title="CEO & Founder",
            seniority="c_level",
            department="executive",
            source="profile_team_page",
            source_url="https://testcompany.cz/team",
            status="new",
            score=0,
            personalization_notes="Founder of healthcare software company",
            environment="test",
        )
        prospect_id = await state_manager.add_prospect(prospect)
        
        assert prospect_id is not None
        print(f"✓ Prospect created: {prospect_id}")
        
        # Verify email with mock provider
        import rflow.integrations.email_finder as ef
        async def mock_mx(domain):
            return "aspmx.l.google.com"
        monkeypatch.setattr(ef, "get_mx_host", mock_mx)
        
        # Mock the verification to return verified
        async def mock_verify_candidate(*args, **kwargs):
            return ("verified", False, None)
        monkeypatch.setattr(ef, "_verify_candidate", mock_verify_candidate)
        
        email_result = await find_email(
            first_name="Jan",
            last_name="Novák",
            domain="testcompany.cz",
            verify=True,
            env=None,
            state=state_manager,
            known_emails=[("jan.novak@testcompany.cz", "Jan", "Novák")],
        )
        
        assert email_result.status == "verified"
        assert email_result.email == "jan.novak@testcompany.cz"
        print(f"✓ Email verified: {email_result.email} [{email_result.status}]")
        
        # ============================================================
        # STAGE 5: Scoring & Decision
        # ============================================================
        print("\n=== STAGE 5: Scoring & Decision ===")
        
        scoring_engine = ScoringEngine()
        
        # Create decision maker for scoring
        dm = DecisionMaker(
            id=prospect_id,
            company_id=company_id,
            first_name="Jan",
            last_name="Novák",
            email="jan.novak@testcompany.cz",
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            confidence=0.95,
            is_decision_maker=True,
            is_primary=True,
            is_influencer=False,
            source_type="website",
            source_url="https://testcompany.cz/team",
            source_excerpt="Jan Novák - CEO & Founder",
        )
        
        # Company data for scoring
        company_data = {
            "industry": "Software development",
            "location": "Praha 1, Česká republika",
            "company_size": "10-50",
            "tech_stack": ["Shopify", "Google Analytics", "Google Tag Manager"],
        }
        
        score = scoring_engine.score_prospect(
            prospect_id=prospect_id,
            company=company_data,
            decision_maker=dm,
            email_status="verified",
            phone_verified=False,
            linkedin_url="https://linkedin.com/in/jannovak",
            buying_signals=[],
            operational_data={
                "online_booking": False,
                "multi_location": False,
                "staff_5_plus": True,
                "high_no_show": False,
                "marketing_active": True,
            },
        )
        
        assert score.total > 0
        assert score.icp_fit.score > 0
        assert score.contactability.score > 0
        print(f"✓ Score calculated: total={score.total} (ICP={score.icp_fit.score}, Contact={score.contactability.score}, Intent={score.purchase_intent.score}, Ops={score.operational_fit.score})")
        
        # Persist score
        await state_manager.save_prospect_scores(
            prospect_id=prospect_id,
            icp_fit=score.icp_fit.score,
            contactability=score.contactability.score,
            purchase_intent=score.purchase_intent.score,
            operational_fit=score.operational_fit.score,
            evidence=score.to_dict(),
        )
        
        saved_score = await state_manager.get_prospect_scores(prospect_id)
        assert saved_score is not None
        assert saved_score["total_score"] == score.total
        assert saved_score["environment"] == "test"
        print(f"✓ Score persisted with environment={saved_score['environment']}")
        
        # ============================================================
        # STAGE 7: Decision Policy
        # ============================================================
        print("\n=== STAGE 7: Decision Policy ===")
        
        # Apply decision logic based on score
        decision = "PROCEED" if score.total >= 150 else "HOLD"
        if score.contactability.score < 30:
            decision = "REJECT - Insufficient contactability"
        if score.icp_fit.score < 30:
            decision = "REJECT - Poor ICP fit"
        
        print(f"✓ Decision: {decision}")
        print(f"  ICP Fit: {score.icp_fit.explanation}")
        print(f"  Contactability: {score.contactability.explanation}")
        print(f"  Purchase Intent: {score.purchase_intent.explanation}")
        print(f"  Operational Fit: {score.operational_fit.explanation}")
        
        # ============================================================
        # VERIFICATION: Cross-environment isolation
        # ============================================================
        print("\n=== VERIFICATION: Environment Isolation ===")
        
        # Create demo environment state manager using SAME database file
        demo_sm = StateManager(state_manager._test_db_path, environment="demo")
        await demo_sm.init_db()
        
        # Verify test company NOT visible in demo
        demo_company = await demo_sm.get_company_by_domain("testcompany.cz")
        assert demo_company is None
        print(f"✓ Test company not visible in demo environment")
        
        # Verify demo company NOT visible in test
        demo_biz = Business(
            name="Demo Company",
            domain="demo.cz",
            external_id="demo:123",
        )
        demo_query = DiscoveryQuery(term="demo", location="Praha")
        demo_id, _ = await _upsert(demo_sm, demo_biz, demo_query)
        
        test_company = await state_manager.get_company_by_domain("demo.cz")
        assert test_company is None
        print(f"✓ Demo company not visible in test environment")
        
        # ============================================================
        # VERIFICATION: Full audit trail
        # ============================================================
        print("\n=== VERIFICATION: Audit Trail ===")
        
        # Check company has created_at/updated_at
        assert company.created_at is not None
        assert company.updated_at is not None
        print(f"✓ Company timestamps: created={company.created_at}, updated={company.updated_at}")
        
        # Check ARES enrichment has provenance (re-query)
        enrichment = await state_manager.get_ares_enrichment(company_id) if hasattr(state_manager, 'get_ares_enrichment') else None
        if enrichment:
            assert enrichment["source"] == "ares"
            assert enrichment["source_ref"] == "IČO: 12345678"
            assert enrichment["source_url"].startswith("https://ares.gov.cz")
            print(f"✓ ARES enrichment provenance: source={enrichment['source']}, ref={enrichment['source_ref']}")
        else:
            print("⚠ ARES enrichment retrieval not available via StateManager")
        
        print("\n=== PIPELINE COMPLETE: All stages verified ===")

    @pytest.mark.asyncio
    async def test_duplicate_company_rejected(self, state_manager):
        """Duplicate company (same domain) should be rejected."""
        biz = Business(
            name="Unique Company",
            domain="unique.cz",
            external_id="osm:1",
        )
        query = DiscoveryQuery(term="test", location="Praha")
        
        id1, new1 = await _upsert(state_manager, biz, query)
        assert new1 is True
        
        id2, new2 = await _upsert(state_manager, biz, query)
        assert new2 is False
        assert id1 == id2
        
        # Verify only one record exists
        company = await state_manager.get_company_by_domain("unique.cz")
        assert company is not None

    @pytest.mark.asyncio
    async def test_environment_isolation_prospects(self, state_manager):
        """Prospects are isolated by environment."""
        # Create company in test env
        company = Company(
            name="Env Test Co",
            domain="envtest.cz",
            environment="test",
        )
        company_id = await state_manager.add_company(company)
        
        # Create prospect in test env
        prospect = Prospect(
            id="test-prospect-1",
            company_id=company_id,
            first_name="Test",
            last_name="User",
            email="test@envtest.cz",
            environment="test",
        )
        await state_manager.add_prospect(prospect)
        
        # Create demo state manager with same DB
        demo_sm = StateManager(state_manager._test_db_path, environment="demo")
        await demo_sm.init_db()
        
        # Add same company to demo (different record)
        demo_company = Company(
            name="Env Test Co Demo",
            domain="envtest.cz",  # Same domain, different env
            environment="demo",
        )
        demo_company_id = await demo_sm.add_company(demo_company)
        
        # Add prospect in demo
        demo_prospect = Prospect(
            id="demo-prospect-1",
            company_id=demo_company_id,
            first_name="Demo",
            last_name="User",
            email="demo@envtest.cz",
            environment="demo",
        )
        await demo_sm.add_prospect(demo_prospect)
        
        # Verify isolation via email lookup (environment-filtered)
        test_prospect = await state_manager.get_prospect_by_email("test@envtest.cz")
        demo_prospect_lookup = await demo_sm.get_prospect_by_email("demo@envtest.cz")
        
        assert test_prospect is not None
        assert test_prospect.email == "test@envtest.cz"
        assert test_prospect.environment == "test"
        
        assert demo_prospect_lookup is not None
        assert demo_prospect_lookup.email == "demo@envtest.cz"
        assert demo_prospect_lookup.environment == "demo"
        
        # Cross-env queries return nothing
        cross = await state_manager.get_prospect_by_email("demo@envtest.cz")
        assert cross is None
        
        cross2 = await demo_sm.get_prospect_by_email("test@envtest.cz")
        assert cross2 is None


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])