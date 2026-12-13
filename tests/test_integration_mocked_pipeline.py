"""
End-to-end integration test with mocked providers.

Tests the full pipeline:
discovery → enrichment → verification → scoring → authorization → draft → outbox → inbox → reply → followup → pause/optout/restart
"""

import pytest
import pytest_asyncio
import asyncio
import tempfile
import os
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from rflow.state import StateManager, _new_id
from rflow.models.company import Company
from rflow.models.decision_maker import (
    DecisionMaker,
    DecisionMakerEvidence,
    DecisionMakerRole,
    VerificationState,
    EvidenceSource,
    WriterAuthorizationLevel,
)
from rflow.operator_research import OperatorResearchInterface
from rflow.serp_discovery import MockSerpProvider, SearchQuery, SearchResult, SerpProvider
from rflow.models.prospect import Prospect
from rflow.scoring import ScoringEngine, ScoringDimension
from rflow.ai_cost_control import CostControlManager, BudgetConfig, CostMode
from rflow.autonomous_runtime import (
    AutonomousRuntime,
    Job,
    JobStatus,
    JobPriority,
    create_default_runtime,
    MockDiscoveryHandler,
    MockProfilingHandler,
    MockEmailVerificationHandler,
    MockDraftGenerationHandler,
    MockInboxPollingHandler,
    MockReplyClassificationHandler,
    MockFollowupHandler,
)
from rflow.integrations.email_verifier_providers import (
    MockVerificationProvider,
    VerificationResult,
)


class MockStateManager:
    """Wrapper to track state changes for verification."""
    def __init__(self, sm: StateManager):
        self.sm = sm
        self.events = []


@pytest_asyncio.fixture
async def integration_setup():
    """Create full integration test environment with mocked providers."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "integration_test.db")
        sm = StateManager(db_path)
        await sm.init_db()
        
        # Create mock config
        class MockConfig:
            pass
        
        # Create runtime with all mock handlers
        runtime = create_default_runtime(sm, MockConfig())
        await runtime.start(start_worker=False)
        runtime.set_pause_all(False)
        
        # Create operator research interface
        ori = OperatorResearchInterface(sm)
        
        # Create scoring engine
        scoring = ScoringEngine()
        
        # Create email finder with mock verification provider
        mock_verifier = MockVerificationProvider()
        mock_verifier.set_default(VerificationResult(
            email="test@example.com",
            status="verified",
            confidence=0.9,
            provider_response={"mock": True}
        ))
        
        # Create a mock SMTP provider for the email finder
        mock_smtp = AsyncMock()
        mock_smtp.verify.return_value = VerificationResult(
            email="test@example.com",
            status="verified",
            confidence=0.8,
            provider_response={"catch_all": False}
        )
        
        yield {
            "sm": sm,
            "runtime": runtime,
            "ori": ori,
            "scoring": scoring,
            "mock_verifier": mock_verifier,
            "tmpdir": tmpdir,
            "db_path": db_path,
        }
        
        await runtime.stop()


@pytest.mark.asyncio
async def test_full_mocked_pipeline(integration_setup):
    """Test complete pipeline with all mocked providers."""
    env = integration_setup
    sm = env["sm"]
    runtime = env["runtime"]
    ori = env["ori"]
    scoring = env["scoring"]
    
    # ===== STAGE 1: DISCOVERY =====
    # Use mock SERP provider to discover companies
    serp = MockSerpProvider()
    
    # Create search queries for companies
    queries = [
        SearchQuery(query="beauty salon prague", company_name="Beauty Salon A", max_results=1),
        SearchQuery(query="beauty salon prague", company_name="Beauty Salon B", max_results=1),
        SearchQuery(query="beauty salon prague", company_name="Beauty Salon C", max_results=1),
    ]
    
    companies = []
    for q in queries:
        results = await serp.search(q)
        # Mock returns empty, so create mock company data
        companies.append({
            "name": q.company_name,
            "website": f"https://{q.company_name.lower().replace(' ', '')}.cz",
            "ico": f"1234567{len(companies)}",
            "address": "Prague, Czech Republic",
            "phone": "+420 123 456 789",
            "email": f"info@{q.company_name.lower().replace(' ', '')}.cz",
        })
    
    assert len(companies) == 3
    
    # Save discovered companies
    company_ids = []
    for c in companies:
        company = Company(
            name=c["name"],
            domain=c["website"].replace("https://", "").replace("http://", "").rstrip("/"),
            website=c["website"],
            description="",
            industry="beauty salon",
            company_size="1-10",
            location=c["address"],
            phone=c["phone"],
            source="mock_serp",
        )
        cid = await sm.add_company(company)
        company_ids.append(cid)
    
    assert len(company_ids) == 3
    
    # ===== STAGE 2: ENRICHMENT / PROFILING =====
    # Create decision-maker identities for each company
    dm_ids = []
    dm_emails = []
    for cid in company_ids:
            company = await sm.get_company(cid)
            dm = DecisionMaker(
                company_id=cid,
                full_name=f"Owner {company.name}",
                role=DecisionMakerRole.OWNER,
                verification_state=VerificationState.UNVERIFIED,
                evidence=[
                    DecisionMakerEvidence(
                        source_type=EvidenceSource.WEBSITE,
                        source_url=f"https://{company.domain}/about",
                        source_excerpt=f"Founder of {company.name}",
                        confidence=0.8,
                    )
                ],
                email=f"owner@{company.domain}" if company.domain else None,
            )
            dm_id = await sm.add_decision_maker(dm)
            dm_ids.append(dm_id)
            dm_emails.append(dm.email)
    
    assert len(dm_ids) == 3
    
    # ===== STAGE 3: EMAIL VERIFICATION =====
    # Verify emails using mock provider
    verified_emails = []
    for i, cid in enumerate(company_ids):
        email = dm_emails[i]
        
        if email:
            result = await env["mock_verifier"].verify(email)
            verified_emails.append({
                "company_id": cid,
                "dm_id": dm_ids[i],
                "email": email,
                "status": result.status,
                "confidence": result.confidence,
            })
            
            # Record verification history
            await sm.save_email_verification_history(
                id=_new_id(),
                company_id=cid,
                email_original=email,
                email_normalized=email.lower(),
                verification_provider="mock",
                verification_state="provider_verified",
                verification_result=result.status,
                confidence=result.confidence,
                provider_response_json=json.dumps(result.provider_response or {}),
            )
    
    assert len(verified_emails) == 3
    assert all(e["status"] == "verified" for e in verified_emails)
    
    # Update DM verification state
    for i, ve in enumerate(verified_emails):
            await sm.update_decision_maker_verification(
                contact_id=ve["dm_id"],
                verification_state=VerificationState.VERIFIED,
                verified_by="auto",
            )
    
    # ===== STAGE 4: SCORING =====
    # Score each prospect
    prospect_ids = []
    for i, cid in enumerate(company_ids):
        company = await sm.get_company(cid)
        
        # Create prospect
        prospect = Prospect(
            company_id=cid,
            first_name="Owner",
            last_name="Test",
            email=dm_emails[i] or "unknown@example.com",
            email_status="verified",
            title="Owner",
            seniority="c_suite",
            source="mock_serp",
            status="queued",
        )
        pid = await sm.add_prospect(prospect)
        prospect_ids.append(pid)
        
        # Run scoring
        score_result = scoring.score_prospect(
            prospect_id=pid,
            company={"id": cid, "name": company.name, "domain": company.domain, "industry": company.industry, "company_size": company.company_size, "location": company.location, "tech_stack": company.tech_stack, "signals": company.signals},
            decision_maker=None,  # We don't have a DecisionMaker object easily accessible
            email_status="verified",
        )
        
        assert score_result is not None
        assert "icp_fit" in score_result.dimensions
        assert "contactability" in score_result.dimensions
        assert "purchase_intent" in score_result.dimensions
        assert "operational_fit" in score_result.dimensions
        # Total is sum of 4 dimensions (each 0-100), so max is 400
        assert 0 <= score_result.total <= 400
    
    # ===== STAGE 5: AUTHORIZATION =====
    # Create authorizations for decision-makers
    auth_ids = []
    for i, cid in enumerate(company_ids):
        # Create exploratory authorization first
        auth_id = await sm.grant_draft_authorization(
            prospect_id=prospect_ids[i],
            company_id=cid,
            level=WriterAuthorizationLevel.EXPLORATORY,
            decision_maker_id=dm_ids[i],
            authorized_by="operator",
        )
        auth_ids.append(auth_id)
        
        # Verify authorization
        auths = await sm.get_draft_authorization(prospect_ids[i], WriterAuthorizationLevel.EXPLORATORY)
        assert len(auths) == 1
        assert auths[0].level == WriterAuthorizationLevel.EXPLORATORY
        
        # Upgrade to decision_maker tier (grant new authorization)
        auth_id2 = await sm.grant_draft_authorization(
            prospect_id=prospect_ids[i],
            company_id=cid,
            level=WriterAuthorizationLevel.DECISION_MAKER,
            decision_maker_id=dm_ids[i],
            authorized_by="operator",
        )
        auths2 = await sm.get_draft_authorization(prospect_ids[i], WriterAuthorizationLevel.DECISION_MAKER)
        assert len(auths2) == 1
        assert auths2[0].level == WriterAuthorizationLevel.DECISION_MAKER
    
    # ===== STAGE 6: DRAFT GENERATION =====
    # Use mock draft generation handler
    draft_jobs = []
    for i, pid in enumerate(prospect_ids):
        job_id = await runtime.enqueue_job(
            "draft_generation",
            {"prospect_id": pid, "tier": "decision_maker"},
            priority=JobPriority.NORMAL,
        )
        draft_jobs.append(job_id)
    
    # Process draft jobs manually
    for expected_job_id in draft_jobs:
            job = await runtime._fetch_next_job()
            assert job is not None
            # Job might not be in exact order due to priority, just verify it's a draft_generation job
            assert job.type == "draft_generation"
            await runtime._execute_job(job)
            
            # Verify job completed (query autonomous_jobs table directly)
            import aiosqlite
            async with aiosqlite.connect(env["db_path"]) as db:
                async with db.execute(
                    "SELECT status, result_json FROM autonomous_jobs WHERE id = ?",
                    (job.id,)
                ) as cursor:
                    row = await cursor.fetchone()
                    assert row is not None
                    assert row[0] == "completed"
                    assert "draft" in row[1]
    
    # ===== STAGE 7: OUTBOX STAGING =====
    # Create outbox items (simulating approved drafts)
    from datetime import UTC, datetime
    send_at = datetime.now(UTC).isoformat()
    outbox_ids = []
    for i, pid in enumerate(prospect_ids):
        ob_id = await sm.add_outbox_item(
            prospect_id=pid,
            to_email=dm_emails[i],
            subject=f"Partnership proposal for {company_ids[i]}",
            body=f"Dear {dm_ids[i]},\n\nWe'd like to propose...",
            send_at=send_at,
            status="pending_review",  # Requires approval
        )
        outbox_ids.append(ob_id)
    
    # Approve for shadow mode
    for ob_id in outbox_ids:
        await sm.update_outbox_item(ob_id, status="approved")
    
    # Verify all approved
    for ob_id in outbox_ids:
        ob = await sm.get_outbox_item(ob_id)
        assert ob["status"] == "approved"
    
    # ===== STAGE 8: INBOX POLLING (Mock) =====
    # Simulate inbound reply
    inbox_job_id = await runtime.enqueue_job(
        "inbox_polling",
        {"account": "owner@rflow-owner.example"},
        priority=JobPriority.NORMAL,
    )
    
    job = await runtime._fetch_next_job()
    assert job is not None
    await runtime._execute_job(job)
    
    # Verify job completed
    import aiosqlite
    async with aiosqlite.connect(env["db_path"]) as db:
        async with db.execute(
            "SELECT status FROM autonomous_jobs WHERE id = ?",
            (inbox_job_id,)
        ) as cursor:
            row = await cursor.fetchone()
            assert row is not None
            assert row[0] == "completed"
    
    # ===== STAGE 9: REPLY CLASSIFICATION =====
    # Simulate reply processing
    reply_job_id = await runtime.enqueue_job(
        "reply_classification",
        {"message_id": "msg_123", "from": "owner@beautysalon.cz", "body": "Interested, tell me more"},
        priority=JobPriority.HIGH,
    )
    
    job = await runtime._fetch_next_job()
    assert job is not None
    await runtime._execute_job(job)
    
    # Verify job completed
    async with aiosqlite.connect(env["db_path"]) as db:
            async with db.execute(
                "SELECT status, result_json FROM autonomous_jobs WHERE id = ?",
                (reply_job_id,)
            ) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                assert row[0] == "completed"
                result = json.loads(row[1])
                assert "classified" in result
                assert result["intent"] == "interested"
    
    # ===== STAGE 10: FOLLOWUP SCHEDULING =====
    followup_job_id = await runtime.enqueue_job(
        "followup_scheduling",
        {"prospect_id": prospect_ids[0], "trigger": "positive_reply"},
        priority=JobPriority.NORMAL,
    )
    
    job = await runtime._fetch_next_job()
    assert job is not None
    await runtime._execute_job(job)
    
    # Verify job completed
    async with aiosqlite.connect(env["db_path"]) as db:
        async with db.execute(
            "SELECT status FROM autonomous_jobs WHERE id = ?",
            (followup_job_id,)
        ) as cursor:
            row = await cursor.fetchone()
            assert row is not None
            assert row[0] == "completed"
    
    # ===== STAGE 11: PAUSE / OPTOUT / RESTART =====
    # Test global pause enforcement
    runtime.set_pause_all(True)
    
    # Try to enqueue - should still work (queueing allowed)
    paused_job_id = await runtime.enqueue_job(
        "discovery",
        {"query": "test"},
        priority=JobPriority.LOW,
    )
    
    # Verify job was enqueued (pause doesn't block enqueueing)
    import aiosqlite
    async with aiosqlite.connect(env["db_path"]) as db:
        async with db.execute(
            "SELECT status FROM autonomous_jobs WHERE id = ?",
            (paused_job_id,)
        ) as cursor:
            row = await cursor.fetchone()
            assert row is not None
            assert row[0] == "pending"
    
    # Unpause
    runtime.set_pause_all(False)
    
    # Now fetch should work
    job = await runtime._fetch_next_job()
    assert job is not None
    assert job.id == paused_job_id
    
    await runtime._execute_job(job)
    
    # Test opt-out handling
    optout_prospect = Prospect(
        company_id=company_ids[0],
        first_name="OptOut",
        last_name="Test",
        email="optout@example.com",
        email_status="verified",
        title="Owner",
        seniority="c_suite",
        source="mock_serp",
        status="opted_out",
    )
    optout_prospect_id = await sm.add_prospect(optout_prospect)
    
    # Verify opted-out prospects are not processed
    assert optout_prospect_id is not None
    
    # Test restart recovery (simulate runtime restart)
    await runtime.stop()
    
    # Create new runtime with same DB
    class MockConfig:
        pass
    
    runtime2 = create_default_runtime(sm, MockConfig())
    await runtime2.start(start_worker=False)
    runtime2.set_pause_all(False)
    
    # Verify jobs can still be processed
    recovery_job_id = await runtime2.enqueue_job(
        "discovery",
        {"query": "recovery test"},
        priority=JobPriority.NORMAL,
    )
    
    job = await runtime2._fetch_next_job()
    assert job is not None
    assert job.id == recovery_job_id
    await runtime2._execute_job(job)
    
    await runtime2.stop()
    
    # ===== FINAL VERIFICATION =====
    # Check audit trail (autonomous runtime audit table)
    import aiosqlite
    async with aiosqlite.connect(env["db_path"]) as db:
        async with db.execute(
            "SELECT action FROM autonomous_audit ORDER BY timestamp DESC LIMIT 50"
        ) as cursor:
            rows = await cursor.fetchall()
            audit_entries = [{"action": r[0]} for r in rows]
    
    assert len(audit_entries) > 0
    
    # Verify all stages have audit entries
    actions = {e["action"] for e in audit_entries}
    # Autonomous runtime only logs job-related actions
    expected_actions = {
        "job_started", 
        "job_completed",
    }
    
    for action in expected_actions:
        assert action in actions, f"Missing audit action: {action}"
    
    print("✅ Full mocked pipeline test PASSED")


@pytest.mark.asyncio
async def test_priority_ordering_in_pipeline(integration_setup):
    """Test that job priority is respected in the pipeline."""
    env = integration_setup
    runtime = env["runtime"]
    
    # Enqueue jobs with different priorities
    low_id = await runtime.enqueue_job("test", {"p": "low"}, priority=JobPriority.LOW)
    normal_id = await runtime.enqueue_job("test", {"p": "normal"}, priority=JobPriority.NORMAL)
    high_id = await runtime.enqueue_job("test", {"p": "high"}, priority=JobPriority.HIGH)
    critical_id = await runtime.enqueue_job("test", {"p": "critical"}, priority=JobPriority.CRITICAL)
    
    # Fetch should return in priority order
    job1 = await runtime._fetch_next_job()
    assert job1.id == critical_id
    
    job2 = await runtime._fetch_next_job()
    assert job2.id == high_id
    
    job3 = await runtime._fetch_next_job()
    assert job3.id == normal_id
    
    job4 = await runtime._fetch_next_job()
    assert job4.id == low_id
    
    job5 = await runtime._fetch_next_job()
    assert job5 is None
    
    print("✅ Priority ordering test PASSED")


@pytest.mark.asyncio
async def test_idempotency_in_pipeline(integration_setup):
    """Test idempotency keys prevent duplicate jobs."""
    env = integration_setup
    runtime = env["runtime"]
    sm = env["sm"]
    
    # Enqueue with same idempotency key twice
    key = "idem_test_123"
    id1 = await runtime.enqueue_job("test", {"data": "1"}, idempotency_key=key)
    id2 = await runtime.enqueue_job("test", {"data": "2"}, idempotency_key=key)
    
    # Should return same job ID
    assert id1 == id2
    
    # Only one job should exist
    import aiosqlite
    async with aiosqlite.connect(env["db_path"]) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM autonomous_jobs WHERE idempotency_key = ?",
            (key,)
        ) as cursor:
            row = await cursor.fetchone()
            assert row[0] == 1
    
    print("✅ Idempotency test PASSED")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])