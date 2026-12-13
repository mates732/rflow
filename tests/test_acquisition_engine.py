import json

import pytest
import pytest_asyncio

from rflow import outreach
from rflow.acquisition_engine import AcquisitionControlError, AcquisitionEngine
from rflow.config import EnvConfig, load_config
from rflow.models.campaign import Campaign, EmailStep
from rflow.models.company import Company
from rflow.models.prospect import Prospect
from rflow.signals import seed_signal_catalog
from rflow.state import StateManager


@pytest_asyncio.fixture
async def engine_setup(tmp_path):
    db_path = tmp_path / "data" / "rflow.db"
    config_path = tmp_path / "rflow.local.yaml"
    config_path.write_text(
        "persona:\n  name: Example Operator\n  company: Example Company\n"
        "  role: Owner\n  email: operator@example.com\n  linkedin: ''\n  tone: Professional\n"
        "product:\n  name: Example product\n  description: Example service\n"
        "  pricing: Example pricing\n  key_benefits: [Example benefit]\n"
        "  objection_responses: {example: Example response}\n"
        "icp:\n  industries: [example services]\n  company_size: any\n"
        "  geography: [Example City]\n  titles: [Owner]\n",
        encoding="utf-8",
    )
    state = StateManager(db_path=str(db_path))
    await state.init_db()
    config = load_config(str(config_path))
    config.compliance.czech_outreach.verifier = "reoon"
    config.compliance.czech_outreach.processor_reviewed = True
    config.compliance.czech_outreach.processor_evidence_ref = "https://example.com/review"
    return state, AcquisitionEngine(state, config, EnvConfig(reoon_api_key="test-key")), config_path


async def _profiled_company(state):
    company_id = await state.add_company(Company(
        name="Example Services", domain="business.example",
        website="https://business.example", industry="example services",
    ))
    async with state._connect() as db:
        await db.execute(
            """UPDATE companies SET profile_checked_at=CURRENT_TIMESTAMP,
               prospects_checked_at=NULL WHERE id=?""",
            (company_id,),
        )
        await db.execute(
            """INSERT INTO profile_attempts
               (id, company_id, run_id, status, identity_status)
               VALUES ('attempt-example', ?, 'profile-example', 'completed', 'validated')""",
            (company_id,),
        )
        await db.commit()
    await seed_signal_catalog(state)
    await state.set_signal_status("BUSINESS_CONTACT", "confirmed")
    return company_id


@pytest.mark.asyncio
async def test_processor_review_override_still_requires_selected_verifier_key(engine_setup):
    _, engine, _ = engine_setup
    strict = engine.config.compliance.czech_outreach
    strict.processor_reviewed = False
    strict.processor_evidence_ref = ""
    assert not engine._verification_ready()
    strict.require_processor_review = False
    assert engine._verification_ready()
    engine.env.reoon_api_key = ""
    assert not engine._verification_ready()
    assert "not configured" in engine._verification_requirement()


@pytest.mark.asyncio
async def test_next_stage_follows_existing_pipeline_without_skipping_safety_states(engine_setup):
    state, engine, _ = engine_setup
    company_id = await state.add_company(Company(
        name="Example Services", domain="business.example",
        website="https://business.example", industry="example services",
    ))
    assert (await engine._next_stage())[0] == "profile"

    await state.mark_company_profiled(company_id)
    await _profiled_company(state)
    assert (await engine._next_stage())[0] == "find_emails"

    await state.mark_prospects_checked(company_id)
    prospect_id = await state.add_prospect(Prospect(
        company_id=company_id, email="owner@business.example",
        email_status="guess", source="company_inbox",
        source_url="https://business.example/contact",
        company="Example Services", title="Public mailbox",
    ))
    assert (await engine._next_stage())[0] == "verify_emails"

    await state.store_outreach_email_check(
        company_id, "owner@business.example", "https://business.example/contact",
        True, True, "verified", verifier="mock",
    )
    await state.update_prospect_email(prospect_id, "owner@business.example", "verified")
    assert (await engine._next_stage())[0] == "draft"


@pytest.mark.asyncio
async def test_go_runs_persisted_email_stage_and_marks_business_checked(engine_setup, monkeypatch):
    state, engine, _ = engine_setup
    company_id = await _profiled_company(state)
    calls = []

    async def collect(_state, _config, _env, **kwargs):
        calls.append(kwargs)
        await _state.add_prospect(Prospect(
            company_id=company_id, email="info@business.example",
            email_status="guess", source="company_inbox",
            source_url="https://business.example/contact",
            company="Example Services", title="Public mailbox",
        ))
        return 1

    monkeypatch.setattr("rflow.outreach.collect_public_contacts", collect)
    job = await engine.start_next()
    assert job["stage"] == "find_emails"
    await engine.run(job["job_id"])

    result = await engine.status()
    assert result["status"] == "completed"
    assert result["progress"]["processed"] == 1
    assert result["result"]["emails_found"] == 1
    assert calls == [{"limit": 1, "company_ids": {company_id}}]
    companies = await state.companies_needing_public_contacts()
    assert not companies
    assert result["metrics"]["emails_found"] == 1


@pytest.mark.asyncio
async def test_verification_stage_uses_configured_provider_path_and_records_result(
    engine_setup, monkeypatch
):
    state, engine, _ = engine_setup
    company_id = await _profiled_company(state)
    await state.mark_prospects_checked(company_id)
    prospect_id = await state.add_prospect(Prospect(
        company_id=company_id, email="info@business.example",
        email_status="guess", source="company_inbox",
        source_url="https://business.example/contact",
        company="Example Services", title="Public mailbox",
    ))
    calls = []

    async def verify(_state, _config, _env, **kwargs):
        calls.append(kwargs)
        await _state.store_outreach_email_check(
            company_id, "info@business.example",
            "https://business.example/contact", True, True, "verified", verifier="reoon",
        )
        await _state.update_prospect_email(prospect_id, "info@business.example", "verified")
        return 0

    monkeypatch.setattr("rflow.outreach.collect_public_contacts", verify)
    job = await engine.start_next()
    assert job["stage"] == "verify_emails"
    await engine.run(job["job_id"])

    assert calls == [{
        "limit": 1, "company_ids": {company_id},
        "email_address": "info@business.example", "verify": True,
    }]
    assert (await engine.status())["metrics"]["emails_verified"] == 1


@pytest.mark.asyncio
async def test_local_mx_check_never_calls_unreviewed_provider_or_marks_verified(
    engine_setup, monkeypatch
):
    state, engine, _ = engine_setup
    company_id = await _profiled_company(state)
    email = "info@business.example"
    source = "https://business.example/contact"
    await state.add_observation(
        "BUSINESS_CONTACT", company_id=company_id, collector="profile",
        value_text=json.dumps({"kind": "email", "value": email}),
        evidence_url=source, run_id="profile-example",
    )
    prospect_id = await state.add_prospect(Prospect(
        company_id=company_id, email=email, email_status="guess",
        source="company_inbox", source_url=source,
        company="Example Services", title="Public mailbox",
    ))
    engine.config.compliance.czech_outreach.processor_reviewed = True
    engine.config.compliance.czech_outreach.processor_evidence_ref = "reviewed.example/policy"
    engine.config.compliance.czech_outreach.verifier = ""
    engine.env = EnvConfig()
    async def mx(_domain):
        return "mx.business.example"
    async def forbidden(*_args):
        raise AssertionError("an unreviewed third-party verifier must not be called")

    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", mx)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", forbidden)
    assert await outreach.collect_public_contacts(
        state, engine.config, engine.env, company_ids={company_id},
        email_address=email, verify=True,
    ) == 0

    prospect = await state.get_prospect(prospect_id)
    check = await state.get_outreach_email_check(company_id, email)
    assert prospect.email_status == "guess"
    assert not prospect.email_verified
    assert check["domain_valid"]
    assert check["verdict"] == "guess"
    assert await engine._unverified_contacts(limit=5) == []


@pytest.mark.asyncio
async def test_private_draft_is_atomic_review_only_and_idempotent(engine_setup):
    state, _, _ = engine_setup
    company_id = await _profiled_company(state)
    prospect_id = await state.add_prospect(Prospect(
        company_id=company_id, email="owner@business.example",
        email_status="verified", email_verified=True,
        source="company_inbox", source_url="https://business.example/contact",
        company="Example Services", title="Public mailbox",
    ))

    def campaign():
        return Campaign(
            id="",
            name="Example draft",
            prospect_ids=[prospect_id],
            sequence=[EmailStep(step=1, subject="Example subject", body="Example body")],
            status="draft",
        )

    saved = await state.add_private_draft_once(
        campaign(), await state.get_prospect(prospect_id),
        subject="Example subject", body="Example body",
        send_at="2025-01-01T00:00:00", provider="smtp",
    )
    repeated = await state.add_private_draft_once(
        campaign(), await state.get_prospect(prospect_id),
        subject="Example subject", body="Example body",
        send_at="2025-01-01T00:00:00", provider="smtp",
    )
    assert saved and not repeated
    async with state._connect() as db:
        rows = await (await db.execute(
            "SELECT status FROM outbox WHERE prospect_id=?", (prospect_id,)
        )).fetchall()
        campaigns = await (await db.execute(
            "SELECT COUNT(*) FROM campaigns WHERE prospect_ids_json LIKE ?",
            (f"%{prospect_id}%",),
        )).fetchone()
    assert [row[0] for row in rows] == ["pending_review"]
    assert campaigns[0] == 1


@pytest.mark.asyncio
async def test_pause_resume_and_stop_are_persistent_and_do_not_change_send_controls(engine_setup):
    state, engine, _ = engine_setup
    job = await engine.start_next()
    paused = await engine.control("pause")
    assert paused["status"] == "paused"
    await engine._release_worker(job["job_id"])
    resumed = await engine.resume()
    assert resumed["job_id"] == job["job_id"]
    await engine.control("stop")
    await engine.run(job["job_id"])

    final = await engine.status()
    assert final["status"] == "cancelled"
    assert not final["worker_active"]
    assert await state.get_setting("sending_paused") == ""
    assert await state.get_setting("discovery_paused") == ""
    assert await state.get_setting("operator_center.pause_all") == ""


@pytest.mark.asyncio
async def test_single_worker_lock_prevents_duplicate_jobs(engine_setup):
    _, engine, _ = engine_setup
    await engine.start_next()

    with pytest.raises(AcquisitionControlError, match="already active"):
        await engine.start_next()


@pytest.mark.asyncio
async def test_pause_all_and_module_permission_block_explicit_start(engine_setup):
    state, engine, _ = engine_setup
    await state.set_setting("operator_center.pause_all", "1")
    with pytest.raises(AcquisitionControlError, match="Pause All"):
        await engine.start_next()

    await state.set_setting("operator_center.pause_all", "")
    from rflow.operator_center import set_automation

    await set_automation(state, "lead_discovery", False)
    with pytest.raises(AcquisitionControlError, match="permission"):
        await engine.start_next()


@pytest.mark.asyncio
async def test_interrupted_job_requires_explicit_resume(engine_setup, tmp_path):
    state, engine, config_path = engine_setup
    job = await engine.start_next()
    async with state._connect() as db:
        await db.execute(
            "UPDATE acquisition_jobs SET worker_pid=99999999 WHERE id=?",
            (job["job_id"],),
        )
        await db.commit()

    restarted_state = StateManager(db_path=str(state.db_path))
    restarted_engine = AcquisitionEngine(
        restarted_state, load_config(str(config_path)), EnvConfig())
    restarted_engine.config.compliance.czech_outreach.verifier = "reoon"
    restarted_engine.config.compliance.czech_outreach.processor_reviewed = True
    restarted_engine.config.compliance.czech_outreach.processor_evidence_ref = (
        "https://example.com/review")
    status = await restarted_engine.status()
    assert status["status"] == "paused"
    assert status["error"].startswith("Interrupted")
    assert not status["worker_active"]

    resumed = await restarted_engine.resume()
    assert resumed["job_id"] == job["job_id"]
