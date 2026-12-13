"""Fictional data only: legal/public-evidence gates and mock SMTP/IMAP."""

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from rflow import outreach
from rflow.agents.sender import Sender
from rflow.config import CzechOutreachConfig, EnvConfig, load_config
from rflow.models import Company
from rflow.models.campaign import Campaign, EmailStep
from rflow.models.prospect import COMPANY_INBOX_SOURCE, Prospect
from rflow.signals import seed_signal_catalog
from rflow.state import MIGRATIONS, StateManager


@pytest_asyncio.fixture
async def state(tmp_path):
    state = StateManager(str(tmp_path / "scratch.db"))
    await state.init_db()
    await seed_signal_catalog(state)
    await state.set_signal_status("BUSINESS_CONTACT", "confirmed")
    return state


@pytest.fixture
def config():
    config = load_config()
    config.icp.local_business = True
    config.icp.country_code = "CZ"
    config.icp.language_code = "cs"
    config.icp.industries = ["zubni ordinace", "fyzioterapie"]
    config.icp.geography = ["Praha, Czech Republic"]
    config.icp.keyword_variants = {}
    config.channels.email.provider = "smtp"
    config.channels.email.enabled = True
    config.channels.email.require_approval = False
    config.channels.email.max_daily_sends = 5
    config.channels.email.send_to_risky = False
    config.channels.email.follow_ups = False
    config.channels.email.link_domains = ["sender.example"]
    config.channels.linkedin.enabled = False
    config.persona.name = "Example"
    config.persona.email = "sender@sender.example"
    config.compliance.postal_address = "Example street 1, Example city"
    config.compliance.opt_out_line = "Pro odhlášení odpovězte STOP."
    config.compliance.czech_outreach = CzechOutreachConfig(
        enabled=True, legal_name="Example Company", registration_id="12345678",
        identification_reviewed=True, privacy_url="https://sender.example/privacy",
        verifier="reoon", processor_reviewed=True, processor_evidence_ref="private://processor-review",
        value_proposition="Nabízíme virtuální telefonní recepci pro příchozí hovory.")
    return config


async def activate(state, config):
    now = datetime.now(UTC)
    await state.activate_czech_outreach(config, outreach.Activation(
        config_digest=outreach.config_digest(config), evidence_ref="private://activation",
        reviewed_by="operator", remote_campaigns_stopped=True,
        granted_at=now-timedelta(minutes=1), expires_at=now+timedelta(days=1)))


@pytest.fixture
def env():
    return EnvConfig(smtp_host="smtp.example", smtp_username="sender@sender.example",
                     smtp_password="fictional", imap_host="imap.example",
                     reoon_api_key="fictional", serper_api_key="fictional")


def test_proposed_config_parses_with_czech_opt_out(config):
    parsed = type(config).model_validate(config.model_dump())
    assert parsed.compliance.czech_outreach.enabled
    assert not outreach.configuration_problems(parsed)


def test_empty_registration_id_does_not_create_empty_footer_label(config):
    from rflow.config import compliance_footer_lines

    assert "IČO: 12345678" in compliance_footer_lines(config)
    config.compliance.czech_outreach.registration_id = ""
    assert not any(line.startswith("IČO:") for line in compliance_footer_lines(config))


@pytest.mark.parametrize("provider", ["gmail", "microsoft", "instantly"])
def test_strict_outreach_requires_the_permitted_smtp_transport(config, provider):
    config.channels.email.provider = provider
    assert any("SMTP/IMAP send permit" in problem
               for problem in outreach.configuration_problems(config))


@pytest.mark.asyncio
async def test_postal_override_preserves_activation_and_recipient_gates(state, config):
    config.compliance.postal_address = ""
    config.compliance.czech_outreach.allow_missing_postal_address = True
    _, prospect, grant = await seed(state, config)
    assert await outreach.eligibility_problems(state, config, prospect) == []

    grant.revoked = True
    await state.store_outreach_authorization(grant)
    assert any("revoked" in problem.lower()
               for problem in await outreach.eligibility_problems(state, config, prospect))

    config.compliance.czech_outreach.allow_missing_postal_address = False
    assert await outreach.activation_problem(state, config) is not None
    assert any("postal address" in problem.lower()
               for problem in await outreach.eligibility_problems(state, config, prospect))


async def seed(state, config, email="info@clinic.test", source="https://clinic.test/kontakt",
               industry="zubni ordinace", location="Praha, Czech Republic"):
    await activate(state, config)
    city = location.partition(",")[0]
    cid = await state.add_company(Company(name="Example Clinic", domain=email.partition("@")[2],
                                          industry=industry, location=city))
    discovery = await state.start_run("discover")
    await state.record_discovery_source(cid, discovery, f"{industry} {location}", source, "fake",
                                        "Example Clinic", "", "relevant", location)
    run = await state.start_run("profile", params={"discovery_run_id": discovery})
    attempt = await state.start_profile_attempt(cid, run)
    await state.add_observation(company_id=cid, signal_code="BUSINESS_CONTACT", collector="profile",
                                run_id=run, value_text=json.dumps({
                                    "kind": "email", "value": email, "evidence_url": source}),
                                evidence_url=source)
    await state.complete_profile_attempt(attempt, status="completed", observations=1,
                                         reachable=True, identity_status="validated",
                                         contact_count=1, source_url=source, error="")
    now = datetime.now(UTC)
    grant = outreach.Authorization(
        email=email, company_id=cid, contact_source=source,
        sender_legal_name=config.compliance.czech_outreach.legal_name,
        purpose=config.compliance.czech_outreach.value_proposition,
        basis="prior_consent", basis_reason="Fictional test evidence",
        contact_type="business", evidence_ref="private://consent-record",
        reviewed_by="fictional reviewer", verified_at=now,
        granted_at=now-timedelta(days=1), expires_at=now+timedelta(days=30),
        prior_informed_consent=True, gdpr_basis_documented=True, transparency_documented=True)
    await state.store_outreach_authorization(grant)
    await state.store_outreach_email_check(cid, email, source, True, True, "verified")
    prospect = Prospect(company_id=cid, company="Example Clinic", email=email,
                        email_status="verified", email_verified=True, title="Public mailbox",
                        source=COMPANY_INBOX_SOURCE, source_url=source, industry=industry)
    return cid, prospect, grant


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", [
    "missing_email", "invented_email", "missing_source", "suppressed", "risky",
    "missing_grant", "expired", "revoked", "wrong_purpose", "postal", "identification",
    "domain", "stale", "prague", "already_contacted",
])
async def test_fail_closed_conditions(state, config, condition):
    cid, prospect, grant = await seed(state, config)
    if condition == "missing_email": prospect.email = ""
    elif condition == "invented_email": prospect.email = "invented@clinic.test"
    elif condition == "missing_source": prospect.source_url = ""
    elif condition == "suppressed": await state.add_suppression("address", prospect.email, "opted_out", "test")
    elif condition == "risky": prospect.email_status = "risky"
    elif condition == "missing_grant":
        async with state._connect() as db:
            await db.execute("DELETE FROM outreach_authorizations"); await db.commit()
    elif condition == "expired":
        grant.expires_at = datetime.now(UTC)-timedelta(hours=1)
        await state.store_outreach_authorization(grant)
    elif condition == "revoked":
        grant.revoked = True; await state.store_outreach_authorization(grant)
    elif condition == "wrong_purpose": config.compliance.czech_outreach.value_proposition = "Different service"
    elif condition == "postal": config.compliance.postal_address = ""
    elif condition == "identification": config.compliance.czech_outreach.identification_reviewed = False
    elif condition == "domain":
        await state.store_outreach_email_check(cid, prospect.email, prospect.source_url, True, False, "verified")
    elif condition == "stale":
        async with state._connect() as db:
            await db.execute("UPDATE outreach_email_checks SET checked_at='2000-01-01'"); await db.commit()
    elif condition == "prague": config.icp.geography = ["Brno, Czech Republic"]
    elif condition == "already_contacted": prospect.status = "contacted"
    assert await outreach.eligibility_problems(state, config, prospect)


@pytest.mark.asyncio
async def test_customer_exception_all_conditions_required(state, config):
    _, _, grant = await seed(state, config)
    raw = grant.model_dump()
    raw.update(basis="existing_customer", prior_informed_consent=False)
    with pytest.raises(ValueError, match="customer"):
        outreach.Authorization.model_validate(raw)
    raw.update(obtained_during_sale=True, own_similar_service=True, opt_out_at_collection=True)
    assert outreach.Authorization.model_validate(raw).basis == "existing_customer"
    raw["gdpr_basis_documented"] = False
    with pytest.raises(ValueError, match="GDPR"):
        outreach.Authorization.model_validate(raw)


@pytest.mark.asyncio
async def test_email_status_separates_syntax_from_deliverability(state, config):
    cid, prospect, _ = await seed(state, config)
    await state.store_outreach_email_check(cid, prospect.email, prospect.source_url, True, True, "guess")
    result = await outreach.email_check_status(state, config, cid, prospect.email)
    assert result["public_email_found"] and result["email_syntax_valid"] and result["email_domain_valid"]
    assert result["email_unverified"] and not result["email_deliverability_verified"]


@pytest.mark.asyncio
async def test_configured_czech_scope_can_expand_to_industries_and_locations(state, config):
    config.icp.industries.append("example specialty")
    config.icp.geography.append("Example City, Czech Republic")
    assert not outreach.configuration_problems(config)
    from rflow.collectors.discover import build_queries
    queries = build_queries(config, depth=10, limit=10)
    assert len(queries) == 6
    assert any(q.keyword() == "example specialty Example City, Czech Republic" for q in queries)

    cid, prospect, _ = await seed(
        state, config, email="contact@specialty.test", source="https://specialty.test/kontakt",
        industry="example specialty", location="Example City, Czech Republic")
    assert not await outreach.eligibility_problems(state, config, prospect)
    assert await outreach.public_evidence(state, config, cid, prospect.email) == prospect.source_url


@pytest.mark.asyncio
async def test_expired_check_is_refreshed_without_duplicate_prospect(state, config, env, monkeypatch):
    cid, prospect, _ = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    async with state._connect() as db:
        await db.execute("UPDATE outreach_email_checks SET checked_at='2000-01-01'")
        await db.commit()
    await outreach.write_campaigns(state, config)
    assert (await state.get_prospect(prospect.id)).status == "queued"
    assert any("older than seven days" in reason
               for reason in await outreach.eligibility_problems(state, config, prospect))
    async def mx(*args): return "mx.example"
    async def verify(*args): return {"status": "valid"}
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", mx)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", verify)
    await outreach.collect_public_contacts(state, config, env, verify=True)
    refreshed = await state.get_prospect(prospect.id)
    assert refreshed.status == "queued" and not await outreach.eligibility_problems(state, config, refreshed)
    assert len(await state.get_contacts_for_company(cid)) == 1


@pytest.mark.asyncio
async def test_no_email_or_no_source_never_runs_verifier(state, config, env, monkeypatch):
    cid, _, _ = await seed(state, config)
    async def forbidden(*args): raise AssertionError("No verification without publication evidence")
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", forbidden)
    async with state._connect() as db:
        await db.execute("UPDATE observations SET evidence_url='' WHERE company_id=?", (cid,))
        await db.commit()
    assert await outreach.collect_public_contacts(state, config, env) == 0
    async with state._connect() as db:
        await db.execute("DELETE FROM observations WHERE company_id=?", (cid,))
        await db.commit()
    assert await outreach.collect_public_contacts(state, config, env) == 0


@pytest.mark.asyncio
async def test_auto_discovery_once_per_day_with_strict_budget(state, config, env, monkeypatch):
    config.compliance.czech_outreach.auto_discover = True
    calls = []
    async def discovery(state, config, provider, queries, **kwargs):
        from types import SimpleNamespace
        calls.append((provider, len(queries), kwargs["max_spend"]))
        run_id = await state.start_run("discover")
        await state.finish_run(run_id, status="completed")
        return SimpleNamespace(run_id=run_id, errors=[], queries_succeeded=1)
    async def profile(state, limit, config, discovery_run_id):
        assert (await state.get_run(discovery_run_id))["status"] == "completed"
        return 0, 0, ""
    monkeypatch.setattr("rflow.collectors.discover.run_discovery", discovery)
    monkeypatch.setattr("rflow.pipeline.run_profile_stage", profile)
    await outreach.prospect_cycle(state, config, env)
    await outreach.prospect_cycle(state, config, env)
    assert calls == [("serper", 2, 0.10)]


@pytest.mark.asyncio
async def test_auto_discovery_without_run_does_not_profile_existing_companies(
        state, config, env, monkeypatch):
    from types import SimpleNamespace

    config.compliance.czech_outreach.auto_discover = True
    async def discovery(*args, **kwargs):
        return SimpleNamespace(run_id="", errors=[], stopped="no confirmed signals")
    async def profile(*args, **kwargs):
        raise AssertionError("A discovery run is required before profiling")

    monkeypatch.setattr("rflow.collectors.discover.run_discovery", discovery)
    monkeypatch.setattr("rflow.pipeline.run_profile_stage", profile)
    result = await outreach.prospect_cycle(state, config, env)
    assert result.stopped == "no confirmed signals"


@pytest.mark.asyncio
@pytest.mark.parametrize("run_status,successful,expected_profile", [
    ("completed", 1, True),
    ("completed", 0, False),
    ("failed", 1, False),
])
async def test_auto_discovery_profiles_only_successful_completed_run(
        state, config, env, monkeypatch, run_status, successful, expected_profile):
    from types import SimpleNamespace

    config.compliance.czech_outreach.auto_discover = True
    observed = []
    async def discovery(state, config, provider, queries, **kwargs):
        run_id = await state.start_run("discover")
        await state.finish_run(run_id, status=run_status)
        return SimpleNamespace(run_id=run_id, errors=["unsupported category"],
                               queries_succeeded=successful)
    async def profile(state, limit, config, discovery_run_id):
        observed.append(discovery_run_id)
        return 0, 0, ""

    monkeypatch.setattr("rflow.collectors.discover.run_discovery", discovery)
    monkeypatch.setattr("rflow.pipeline.run_profile_stage", profile)
    result = await outreach.prospect_cycle(state, config, env)
    if expected_profile:
        assert observed == [result["discovery"].run_id]
        assert result["discovery"].errors == ["unsupported category"]
    else:
        assert observed == []
        assert result.errors == ["unsupported category"]


@pytest.mark.asyncio
async def test_public_contact_and_private_preview_need_no_authorization_or_verification(
        state, config, env):
    from rflow import reviewed_sending
    cid, _, _ = await seed(state, config)
    async with state._connect() as db:
        await db.execute("DELETE FROM outreach_authorizations")
        await db.execute("DELETE FROM outreach_email_checks")
        await db.commit()
    assert await outreach.collect_public_contacts(state, config, env) == 1
    prospect = (await state.get_prospects_by_status("new"))[0]
    assert prospect.email_status == "guess" and not prospect.email_verified
    assert await outreach.draft_problems(state, config, prospect) == []
    assert await state.get_outreach_authorization(prospect.email) is None

    config.channels.email.require_approval = True
    preview = {
        "prospect_id": prospect.id, "company_id": cid, "company": prospect.company,
        "status": "draft_review_only", "sending_enabled": False, "kind": "initial",
        "subject": "example question",
        "body": "Hello, I noticed an example detail. Would you like a short overview?",
    }
    staged = await reviewed_sending.stage_preview(state, config, preview, prospect.id)
    item = await state.get_outbox_item(staged["outbox_id"])
    assert staged["status"] == item["status"] == "pending_review"
    acquisition = await outreach.acquisition_state(state, config, prospect, item=item)
    assert acquisition.contact_found
    assert acquisition.email_verification == "unverified"
    assert acquisition.contact_authorization == "missing"
    assert acquisition.content_review == "pending"
    assert acquisition.dispatch == "not_ready"
    reasons = await outreach.eligibility_problems(state, config, prospect, item=item)
    assert any("authorization" in reason.lower() for reason in reasons)
    assert any("verification" in reason.lower() for reason in reasons)


@pytest.mark.asyncio
async def test_writer_zero_daily_target_creates_no_draft(state, config, env):
    from types import SimpleNamespace

    from rflow.agents.writer import Writer

    brain = SimpleNamespace(load_skills_for_agent=lambda _: "")
    writer = Writer(brain, state, config, env)
    assert await writer._write_private_drafts(max_prospects=0) == 0
    async with state._connect() as db:
        outbox = await (await db.execute("SELECT COUNT(*) FROM outbox")).fetchone()
    assert outbox[0] == 0


@pytest.mark.asyncio
async def test_writer_respects_daily_draft_cap_across_cycles(state, config, env):
    from types import SimpleNamespace

    from rflow.agents.writer import Writer

    config.daily_workflow.enabled = True
    config.daily_workflow.draft_target = 10
    for index in range(config.daily_workflow.draft_target):
        await state.add_outbox_item(
            prospect_id=f"prospect-{index}", campaign_id=f"campaign-{index}",
            to_email=f"person{index}@example.test", subject="Example",
            body="Example", send_at=datetime.now(UTC).isoformat())
    brain = SimpleNamespace(load_skills_for_agent=lambda _: "")
    writer = Writer(brain, state, config, env)

    assert await writer._write_private_drafts() == 0
    assert len(await state.get_outbox()) == config.daily_workflow.draft_target


@pytest.mark.asyncio
async def test_acquisition_mode_rejects_followup_preview_until_separately_approved(
        state, config, env):
    from rflow import reviewed_sending
    _, prospect, _ = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    config.channels.email.require_approval = True
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "outreach"
    preview = {
        "prospect_id": prospect.id, "company_id": prospect.company_id,
        "company": prospect.company, "status": "draft_review_only",
        "sending_enabled": False, "kind": "followup",
        "subject": "example follow-up", "body": "A short follow-up example.",
    }
    with pytest.raises(ValueError, match="Follow-ups are disabled"):
        await reviewed_sending.stage_preview(state, config, preview, prospect.id)


@pytest.mark.asyncio
async def test_automatic_mode_does_not_add_an_unconditional_acquisition_approval_gate(
        state, config, env, monkeypatch):
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "outreach"
    config.channels.email.require_approval = False
    config.compliance.czech_outreach.enabled = False
    config.icp.country_code = "US"
    config.icp.language_code = "en"
    config.icp.geography = ["Example City"]
    company_id = await state.add_company(Company(
        name="Example Clinic", domain="clinic.test", industry="clinic", location="Example City"))
    prospect = Prospect(
        company_id=company_id, email="info@clinic.test", company="Example Clinic",
        title="Office team", source=COMPANY_INBOX_SOURCE)
    prospect.id = await state.add_prospect(prospect)
    async def sync(*args):
        return False
    monkeypatch.setattr("rflow.agents.sender.sync_sending_mode", sync)
    item = {
        "id": "fictional-item", "to_email": prospect.email, "kind": "sequence",
        "step": 1, "subject": outreach.SUBJECT, "body": outreach.draft(config, prospect),
        "approved_by": "autopilot", "status": "approved",
    }
    sender = Sender(None, state, config, env)
    result = await sender._blocked(item, prospect, allow_risky=False)
    assert not result or "manual approval" not in result[1]


@pytest.mark.asyncio
async def test_acquisition_mode_never_deploys_legacy_autopilot(state, config, env, monkeypatch):
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "outreach"
    config.channels.email.provider = "instantly"
    config.channels.email.enabled = True
    config.channels.email.require_approval = False
    config.compliance.czech_outreach.enabled = False

    async def unexpected_campaign_lookup(*args):
        raise AssertionError("Acquisition mode must not deploy legacy campaigns")
    monkeypatch.setattr(state, "get_campaigns_by_status", unexpected_campaign_lookup)

    await Sender(None, state, config, env).run()


@pytest.mark.asyncio
async def test_automatic_acquisition_stages_only_after_the_operator_enabled_it(
        state, config, env, monkeypatch):
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "outreach"
    config.channels.email.require_approval = False
    config.icp.country_code = "US"
    config.icp.language_code = "en"
    config.icp.geography = ["Example City"]
    config.compliance.czech_outreach.enabled = False
    company_id = await state.add_company(Company(
        name="Example Clinic", domain="clinic.test", industry="clinic", location="Example City"))
    prospect = Prospect(
        company_id=company_id, email="info@clinic.test", company="Example Clinic",
        title="Office team", source=COMPANY_INBOX_SOURCE, email_verified=True,
        email_status="verified")
    prospect.id = await state.add_prospect(prospect)
    # Universal Quality Gate: seeded prospect represents a researched company.
    await state.save_company_quality_gate_history(
        id=f"gate-{prospect.id[:12]}", company_id=company_id,
        prospect_id=prospect.id, decision="APPROVED",
        checked_at=datetime.now(UTC).isoformat())
    campaign = Campaign(
        id="fictional-campaign", name="Example campaign", prospect_ids=[prospect.id],
        sequence=[EmailStep(step=1, subject="Example subject", body="Example body")])
    await state.add_campaign(campaign)
    async def sync(*args):
        return False
    monkeypatch.setattr("rflow.agents.sender.sync_sending_mode", sync)

    sender = Sender(None, state, config, env)
    await sender._stage_campaign_native(campaign)

    items = await state.get_outbox(status="approved")
    assert len(items) == 1
    assert items[0]["approved_by"] == "autopilot"


@pytest.mark.asyncio
async def test_only_exact_published_addresses_verified_no_pattern_guess(state, config, env, monkeypatch):
    cid, _, _ = await seed(state, config, "recepce@clinic.test")
    seen = []
    async def mx(domain): return "mx.example"
    async def verify(email, key):
        seen.append(email)
        return {"status": "valid"}
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", mx)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", verify)
    assert await outreach.collect_public_contacts(state, config, env, verify=True) == 1
    assert seen == ["recepce@clinic.test"]
    assert await outreach.collect_public_contacts(state, config, env) == 0
    assert len(await state.get_contacts_for_company(cid)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["catch_all", "unknown", "invalid"])
async def test_unverified_contact_is_retained_without_send_eligibility(
        state, config, env, monkeypatch, verdict):
    await seed(state, config)
    async def mx(domain): return "mx.example"
    async def verify(*args): return {"status": verdict}
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", mx)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", verify)
    assert await outreach.collect_public_contacts(state, config, env, verify=True) == 1
    prospect = (await state.get_prospects_by_status("new"))[0]
    assert prospect.email_status != "verified" and not prospect.email_verified


@pytest.mark.asyncio
async def test_mock_smtp_end_to_end_autopilot(state, config, env, monkeypatch):
    from rflow.operator_center import set_automation

    await set_automation(state, "initial_cold_outreach", True)
    _, prospect, _ = await seed(state, config)
    pid = await state.add_prospect(prospect)
    # Universal Quality Gate: seeded prospect represents a researched company.
    await state.save_company_quality_gate_history(
        id=f"gate-{pid[:12]}", company_id=prospect.company_id or "",
        prospect_id=pid, decision="APPROVED",
        checked_at=datetime.now(UTC).isoformat())
    await outreach.write_campaigns(state, config)
    sent = []
    async def smtp(message, **kwargs): sent.append(message)
    async def sync(*args): return None
    monkeypatch.setattr("aiosmtplib.send", smtp)
    monkeypatch.setattr("rflow.agents.sender.sync_sending_mode", sync)
    monkeypatch.setattr("rflow.agents.handler.sync_sending_mode", sync)
    from rflow.agents.handler import Handler
    class Brain:
        def load_skills_for_agent(self, *args): return ""
    handler = Handler(Brain(), state, config, env)
    async def mailbox(limit=50): return []
    monkeypatch.setattr(handler.provider, "get_replies", mailbox)
    handler.provider.reply_batch_complete = True
    assert await handler.run()
    sender = Sender(None, state, config, env)
    sender.send_pacing = False
    await sender.run()
    assert len(sent) == 1
    assert sent[0]["Subject"] == outreach.SUBJECT
    assert sent[0]["List-Unsubscribe"] == "<mailto:sender@sender.example?subject=odhlasit>"
    content = sent[0].get_body(preferencelist=("plain",)).get_content()
    assert "Example Clinic" in content and "odhlášení" in content and "IČO" in content
    assert len(await state.get_outbox(status="sent")) == 1
    await sender.run()
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_atomic_attempt_cap_and_duplicate_company(state):
    results = await asyncio.gather(*[
        state.reserve_outreach_send({"id": f"item{i}"}, f"company{i}", "2026-01-01", 5)
        for i in range(8)])
    assert sum(results) == 5
    chosen = next(i for i, accepted in enumerate(results) if accepted)
    assert not await state.reserve_outreach_send({"id": "other"}, f"company{chosen}", "2026-01-02", 5)
    await state.set_setting("sending_paused", "test")
    assert not await state.reserve_outreach_send({"id": "paused"}, "different", "2026-01-02", 5)


@pytest.mark.asyncio
async def test_paused_disabled_or_modified_message_never_sends(state, config, env, monkeypatch):
    _, prospect, _ = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    sender = Sender(None, state, config, env)
    async def sync(*args): return None
    monkeypatch.setattr("rflow.agents.sender.sync_sending_mode", sync)
    item = {"kind": "sequence", "step": 1, "subject": outreach.SUBJECT,
            "body": outreach.draft(config, prospect), "to_email": prospect.email}
    await state.set_setting("sending_paused", "test")
    assert await sender._blocked(item, prospect, False)
    await state.set_setting("sending_paused", "")
    config.channels.email.enabled = False
    assert await sender._blocked(item, prospect, False)
    config.channels.email.enabled = True
    item["body"] += " Invented result."
    assert await sender._blocked(item, prospect, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    "ODHLÁSIT",
    "Odhlaste mě prosím.",
    "odhlaste me prosim.",
    "NEPOSÍLEJTE mi další obchodní e-maily.",
    "Nechci dostávat další obchodní sdělení.",
    "Nekontaktujte mě.",
])
async def test_czech_unsubscribe_suppresses_and_cancels_pending_messages(state, config, env, reply):
    from rflow.agents.handler import Handler
    _cid, prospect, _ = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    outbox_id = await state.add_outbox_item(
        prospect_id=prospect.id, to_email=prospect.email, subject="Example",
        body="Example", status="pending_review", campaign_id="example", step=1,
        send_at="2099-01-01T00:00:00+00:00")
    class Brain:
        async def think(self, *args, **kwargs): raise AssertionError("No model needed for opt-out")
    handler = Handler(Brain(), state, config, env)
    await handler._process_reply(prospect.email, reply, "")
    assert await state.is_suppressed(prospect.email)
    assert (await state.get_prospect(prospect.id)).status == "opted_out"
    assert (await state.get_outbox_item(outbox_id))["status"] == "cancelled"


def test_proposed_czech_reply_opt_out_line_passes_configuration_gate(config):
    config.compliance.opt_out_line = (
        "Pokud si nepřejete další obchodní e-maily, odpovězte prosím slovem ODHLÁSIT."
    )
    assert not outreach.configuration_problems(config)


@pytest.mark.asyncio
async def test_imap_nonmarking_reads_and_ack_only_after_handling(config, env, monkeypatch):
    from rflow.integrations.smtp_mail import SmtpImapProvider
    calls = []
    raw = b"From: info@clinic.test\r\nTo: sender@sender.example\r\nSubject: Re: test\r\n\r\nOdhlaste me."
    class Connection:
        def __init__(self, *args, **kwargs): assert kwargs["timeout"] == 30
        def login(self, *args): pass
        def select(self, *args, **kwargs):
            calls.append(("select", kwargs.get("readonly", False)))
            return "OK", [b"1"]
        def response(self, *args): return "UIDVALIDITY", [b"10"]
        def uid(self, method, *args):
            calls.append((method, args))
            if method == "search": return "OK", [b"1"]
            if method == "fetch": return "OK", [(b"header", raw)]
            return "OK", [b""]
        def logout(self): pass
    monkeypatch.setattr("imaplib.IMAP4_SSL", Connection)
    provider = SmtpImapProvider(config, env)
    replies = await provider.get_replies()
    assert ("select", True) in calls
    assert any(c[0] == "fetch" and c[1][1] == "(BODY.PEEK[])" for c in calls)
    assert not any(c[0] == "store" for c in calls)
    await provider.acknowledge_reply(replies[0].provider_id)
    assert any(c[0] == "store" for c in calls)


@pytest.mark.asyncio
async def test_imap_error_does_not_look_like_empty_mailbox(config, env, monkeypatch):
    from rflow.integrations.smtp_mail import SmtpImapProvider
    provider = SmtpImapProvider(config, env)
    def fail(*args): raise RuntimeError("fictional mailbox failure")
    monkeypatch.setattr(provider, "_fetch_unseen", fail)
    with pytest.raises(RuntimeError, match="mailbox"):
        await provider.get_replies()


@pytest.mark.asyncio
async def test_failed_inbox_safety_processing_is_retried_not_acknowledged(
    state, config, env, monkeypatch,
):
    from rflow.agents.handler import Handler
    from rflow.integrations.mail_provider import InboundMessage
    handler = Handler(None, state, config, env)
    acks = []
    class Provider:
        name = "fake"
        async def get_replies(self):
            return [InboundMessage(provider_id="reply1", from_email="info@clinic.test", body="Example")]
        async def acknowledge_reply(self, uid): acks.append(uid)
    async def fail(*args, **kwargs): raise RuntimeError("fictional persistence failure")
    monkeypatch.setattr(handler, "_process_inbox_safety", fail)
    assert not await handler._read_inbox(Provider(), None)
    assert "fictional persistence failure" in handler.last_read_problem
    assert not await state.is_reply_processed("reply1") and acks == []


@pytest.mark.asyncio
async def test_auto_reply_headers_skip_model_and_send(state, config, env):
    from rflow.agents.handler import Handler
    _, prospect, _ = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    class Brain:
        async def think(self, *args, **kwargs): raise AssertionError("Automatic reply is not a human request")
    handler = Handler(Brain(), state, config, env)
    await handler._process_reply(prospect.email, "Away from the office.", "",
                                  reply_meta={"headers": {"auto-submitted": "auto-replied"}})
    assert await state.get_conversations_by_status("needs_human")
    assert await state.get_outbox() == []


def test_v18_scratch_upgrade_preserves_v17(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        for script in MIGRATIONS[:17]: db.executescript(script)
        db.execute("INSERT INTO companies(id,name,domain) VALUES('old','Example','old.test')")
        db.execute("PRAGMA user_version=17")
    async def upgrade():
        await StateManager(str(path)).init_db()
    asyncio.run(upgrade())
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("SELECT name FROM companies WHERE id='old'").fetchone()[0] == "Example"
        assert db.execute("SELECT COUNT(*) FROM outreach_authorizations").fetchone()[0] == 0
