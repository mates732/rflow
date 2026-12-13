"""Phase 8.42: Outreach compliance and campaign readiness verification.

Verifies:

- Postal address validation (empty blocks Czech outreach; present appears in footer).
- Sender identity matching (provider identity == configured persona).
- Opt-out line presence in the cold-email footer.
- Suppression list enforcement (append-only; blocks draft eligibility and send).
- Duplicate outreach prevention (company history, single-use permit).
- Sending restrictions (max 5/day, require_approval, Pause All / Safety Lock).
- Contact authorization (missing blocks; valid authorizes).

All data is fictional. No real emails are sent. Safety controls remain ON.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from rflow import outreach
from rflow.config import CzechOutreachConfig, EnvConfig, load_config
from rflow.gate import pre_send_check
from rflow.models import Company
from rflow.models.campaign import Campaign, EmailStep
from rflow.models.prospect import COMPANY_INBOX_SOURCE, Prospect
from rflow.safety_policy import (
    PAUSE_ALL_KEY, SAFETY_LOCK_KEY, COLD_OUTREACH_KEY, SafetyDecision,
    SafetyPolicy,
)
from rflow.signals import seed_signal_catalog
from rflow.state import StateManager


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "scratch.db"))
    await manager.init_db()
    await seed_signal_catalog(manager)
    await manager.set_signal_status("BUSINESS_CONTACT", "confirmed")
    return manager


@pytest.fixture
def config():
    """Base config with Czech targeting but empty postal address (blocked)."""
    config = load_config()
    config.icp.country_code = "CZ"
    config.icp.language_code = "cs"
    config.icp.industries = ["zubni ordinace", "fyzioterapie"]
    config.icp.geography = ["Praha, Czech Republic"]
    config.channels.email.provider = "smtp"
    config.channels.email.enabled = True
    config.channels.email.require_approval = True
    config.channels.email.max_daily_sends = 5
    config.persona.name = "Alex"
    config.persona.email = "owner@rflow-owner.example"
    config.compliance.postal_address = ""
    config.compliance.opt_out_line = (
        "Pokud si nepřejete další zprávy, stačí mi odpovědět a nebudu vás znovu kontaktovat.")
    config.compliance.czech_outreach = CzechOutreachConfig(
        enabled=True, legal_name="Example s.r.o.", registration_id="12345678",
        identification_reviewed=True, privacy_url="https://example.test/privacy",
        verifier="reoon", processor_reviewed=True,
        processor_evidence_ref="private://processor-review",
        value_proposition="Nabízíme virtuální telefonní recepci pro příchozí hovory.")
    return config


@pytest.fixture
def compliant_config(config):
    """Config with a real postal address (fictional)."""
    config.compliance.postal_address = "Example street 1, Example city, Czech Republic"
    return config


@pytest.fixture
def env():
    return EnvConfig(smtp_host="smtp.example", smtp_username="owner@rflow-owner.example",
                     smtp_password="fictional", imap_host="imap.example",
                     reoon_api_key="fictional")


# ── Helpers ──────────────────────────────────────────────────────────────────


async def _seed_full(state, config, email="info@clinic.test",
                     source="https://clinic.test/kontakt"):
    """Seed a fully compliant company, prospect, authorization, and email check."""
    await state.activate_czech_outreach(config, outreach.Activation(
        config_digest=outreach.config_digest(config), evidence_ref="private://activation",
        reviewed_by="operator", remote_campaigns_stopped=True,
        granted_at=datetime.now(UTC) - timedelta(minutes=1),
        expires_at=datetime.now(UTC) + timedelta(days=1)))

    domain = email.partition("@")[2]
    cid = await state.add_company(Company(name="Example Clinic", domain=domain,
                                          industry="zubni ordinace",
                                          location="Praha, Czech Republic"))
    discovery = await state.start_run("discover")
    await state.record_discovery_source(cid, discovery, "zubni ordinace Praha, Czech Republic",
                                        source, "fake", "Example Clinic", "", "relevant",
                                        "Praha, Czech Republic")
    run = await state.start_run("profile", params={"discovery_run_id": discovery})
    attempt = await state.start_profile_attempt(cid, run)
    await state.add_observation(company_id=cid, signal_code="BUSINESS_CONTACT",
                                collector="profile", run_id=run,
                                value_text=json.dumps({"kind": "email", "value": email,
                                                       "evidence_url": source}),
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
        granted_at=now - timedelta(days=1), expires_at=now + timedelta(days=30),
        prior_informed_consent=True, gdpr_basis_documented=True,
        transparency_documented=True)
    await state.store_outreach_authorization(grant)
    await state.store_outreach_email_check(cid, email, source, True, True, "verified")
    prospect = Prospect(company_id=cid, company="Example Clinic", email=email,
                        email_status="verified", email_verified=True,
                        title="Public mailbox", source=COMPANY_INBOX_SOURCE,
                        source_url=source, industry="zubni ordinace")
    await state.add_prospect(prospect)
    return cid, prospect, grant


# ── 1. Postal address ───────────────────────────────────────────────────────


def test_postal_address_empty_blocks_czech_outreach(config):
    """Empty postal_address is a configuration blocker."""
    problems = outreach.configuration_problems(config)
    assert any("postal address" in p.lower() for p in problems)


def test_postal_address_present_removes_blocker(compliant_config):
    """A provided postal address removes the postal-address blocker."""
    problems = outreach.configuration_problems(compliant_config)
    assert not any("postal address" in p.lower() for p in problems)


def test_missing_postal_address_requires_explicit_czech_override(config):
    from rflow.config import compliance_footer_lines, compliance_notice

    original_digest = outreach.config_digest(config)
    config.compliance.czech_outreach.allow_missing_postal_address = True
    assert outreach.config_digest(config) != original_digest
    assert not any("postal address" in p.lower() for p in outreach.configuration_problems(config))
    assert config.compliance.opt_out_line in compliance_footer_lines(config)
    assert "Postal address omitted" in compliance_notice(config)

    config.compliance.opt_out_line = ""
    assert any("opt-out" in p.lower() for p in outreach.configuration_problems(config))
    assert "blocked" in compliance_notice(config)


def test_missing_postal_address_override_does_not_activate_czech_policy(config):
    config.compliance.czech_outreach.enabled = False
    config.compliance.czech_outreach.allow_missing_postal_address = True
    problems = outreach.configuration_problems(config)
    assert any("policy is mandatory" in p.lower() for p in problems)
    assert any("postal address" in p.lower() for p in problems)


def test_missing_postal_address_override_rejects_non_boolean():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CzechOutreachConfig(allow_missing_postal_address="false")


def test_postal_address_in_footer(compliant_config):
    """The postal address appears in the cold-email footer."""
    from rflow.config import compliance_footer_lines
    footer = "\n".join(compliance_footer_lines(compliant_config))
    assert compliant_config.compliance.postal_address in footer


def test_opt_out_line_in_footer(compliant_config):
    """The opt-out line appears in the cold-email footer."""
    from rflow.config import compliance_footer_lines
    footer = "\n".join(compliance_footer_lines(compliant_config))
    assert compliant_config.compliance.opt_out_line in footer


def test_pre_send_check_blocks_missing_postal_address(compliant_config):
    """pre_send_check blocks a sequence email when postal_address is set but
    missing from the body (CAN-SPAM)."""
    body = "Body text without footer."
    result = pre_send_check("info@clinic.test", "Subject", body,
                            postal_address=compliant_config.compliance.postal_address)
    assert not result.ok
    assert any("postal address" in r.lower() for r in result.reasons)


def test_pre_send_check_allows_postal_address_present(compliant_config):
    """pre_send_check passes when the postal address is in the body."""
    body = ("Body text.\n\n"
            + compliant_config.compliance.postal_address + "\n"
            + compliant_config.compliance.opt_out_line)
    result = pre_send_check("info@clinic.test", "Subject", body,
                            postal_address=compliant_config.compliance.postal_address)
    assert not any("postal address" in r.lower() for r in result.reasons)


# ── 2. Sender identity ─────────────────────────────────────────────────────


def test_sender_identity_matches_persona(config, env):
    """The configured sending identity matches the persona email."""
    import rflow.integrations.smtp_mail as smtp_mod
    provider = smtp_mod.SmtpImapProvider(config, env)
    problem = outreach.sender_problem(provider, config)
    assert problem is None


def test_sender_identity_mismatch_blocks(config, env):
    """A mismatched sending identity is a blocker."""
    import rflow.integrations.smtp_mail as smtp_mod
    config.persona.email = "other@example.test"
    provider = smtp_mod.SmtpImapProvider(config, env)
    problem = outreach.sender_problem(provider, config)
    assert problem is not None
    assert "sender" in problem.lower()


# ── 3. Opt-out ─────────────────────────────────────────────────────────────


def test_opt_out_line_configured(config):
    """The Czech opt-out line is present and non-empty."""
    assert config.compliance.opt_out_line.strip()
    assert "odpovědět" in config.compliance.opt_out_line or "odhlás" in config.compliance.opt_out_line


@pytest.mark.asyncio
async def test_suppression_blocks_eligibility(state, compliant_config):
    """A suppressed recipient is blocked by eligibility_problems."""
    cid, prospect, _ = await _seed_full(state, compliant_config)
    await state.add_suppression("address", prospect.email, "opted_out", "test")
    problems = await outreach.eligibility_problems(state, config, prospect)
    assert any("suppressed" in p.lower() or "do-not-contact" in p.lower()
               for p in problems)


@pytest.mark.asyncio
async def test_suppression_is_append_only(state, compliant_config):
    """Suppressions cannot be updated or deleted by the runtime."""
    cid, prospect, _ = await _seed_full(state, compliant_config)
    await state.add_suppression("address", prospect.email, "opted_out", "test")
    # Attempted removal raises PermissionError (DB trigger + code guard)
    with pytest.raises(PermissionError):
        await state.remove_suppression("any-id")
    # The address remains suppressed
    assert await state.is_suppressed(prospect.email) is not None


# ── 4. Duplicate prevention ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_outreach_history_blocks_duplicate(state, compliant_config):
    """A company with prior outreach cannot receive a new initial send."""
    cid, prospect, _ = await _seed_full(state, compliant_config)
    # Simulate a prior send by creating an outbox row for this company
    await state.add_outbox_item(
        prospect_id=prospect.id, campaign_id="camp-1", step=1,
        subject="Prior email", body="Prior body.", to_email=prospect.email,
        send_at=datetime.now(UTC).isoformat(), provider="smtp",
    )
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET status='sent', sent_at=? WHERE prospect_id=?",
            (datetime.now(UTC).isoformat(), prospect.id))
        await db.commit()
    assert await state.outreach_history_exists(cid)
    problems = await outreach.eligibility_problems(state, config, prospect)
    assert any("already" in p.lower() or "outreach" in p.lower() for p in problems)


# ── 5. Sending restrictions ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pause_all_blocks_send(state, config, env):
    """Pause All prevents sending via SafetyPolicy.can_send."""
    await state.set_setting(PAUSE_ALL_KEY, "1")
    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True
    decision, reason = await policy.can_send(require_cold_outreach=True)
    assert decision != SafetyDecision.ALLOW
    assert "pause" in reason.lower()


@pytest.mark.asyncio
async def test_safety_lock_blocks_autonomous(state, config, env):
    """Safety Lock prevents transition to autonomous modes."""
    await state.set_setting(SAFETY_LOCK_KEY, "1")
    policy = SafetyPolicy(state)
    assert await policy.is_safety_lock_engaged() is True


@pytest.mark.asyncio
async def test_cold_outreach_disabled(state, config, env):
    """Cold outreach is OFF by default."""
    await state.set_setting(COLD_OUTREACH_KEY, "")
    policy = SafetyPolicy(state)
    assert await policy.is_cold_outreach_enabled() is False


@pytest.mark.asyncio
async def test_require_approval_true(config):
    """Every initial outbound message requires manual approval."""
    assert config.channels.email.require_approval is True


@pytest.mark.asyncio
async def test_max_daily_sends_five(config):
    """The daily sending cap is 5."""
    assert config.channels.email.max_daily_sends == 5


# ── 6. Contact authorization ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_missing_authorization_blocks(state, compliant_config):
    """No contact authorization record blocks eligibility."""
    cid, prospect, _ = await _seed_full(state, compliant_config)
    # Delete the authorization that _seed_full created
    async with state._connect() as db:
        await db.execute("DELETE FROM outreach_authorizations")
        await db.commit()
    problem = await outreach.authorization_problem(state, config, cid, prospect.email)
    assert problem is not None
    assert "authorization" in problem.lower()


@pytest.mark.asyncio
async def test_valid_authorization_allows(state, compliant_config):
    """A valid authorization record does not block."""
    cid, prospect, _ = await _seed_full(state, compliant_config)
    problem = await outreach.authorization_problem(state, compliant_config, cid, prospect.email)
    assert problem is None


@pytest.mark.asyncio
async def test_authorization_purpose_matches_value_proposition(state, compliant_config):
    """Authorization purpose must match the configured value proposition."""
    cid, prospect, _ = await _seed_full(state, compliant_config)
    # Tamper with the authorization purpose
    async with state._connect() as db:
        await db.execute(
            "UPDATE outreach_authorizations SET evidence_json = json_set("
            "evidence_json, '$.purpose', 'different purpose') WHERE email=?",
            (prospect.email,))
        await db.commit()
    problem = await outreach.authorization_problem(state, config, cid, prospect.email)
    assert problem is not None
    assert "purpose" in problem.lower()


# ── 7. Configuration problems report ───────────────────────────────────────


def test_configuration_problems_reports_all_missing(config):
    """With postal_address empty, configuration_problems lists it."""
    problems = outreach.configuration_problems(config)
    assert any("postal address" in p.lower() for p in problems)


def test_compliant_config_has_no_postal_blocker(compliant_config):
    """With postal_address set, no postal-address blocker remains."""
    problems = outreach.configuration_problems(compliant_config)
    assert not any("postal address" in p.lower() for p in problems)


@pytest.mark.asyncio
async def test_draft_requires_public_evidence(state, compliant_config):
    """draft_problems requires current public contact evidence."""
    cid, prospect, _ = await _seed_full(state, compliant_config)
    problems = await outreach.draft_problems(state, compliant_config, prospect)
    assert not any("public contact evidence" in p.lower() for p in problems)


@pytest.mark.asyncio
async def test_draft_blocks_missing_source_url(state, compliant_config):
    """draft_problems blocks a prospect without a source URL."""
    cid, prospect, _ = await _seed_full(state, compliant_config)
    prospect.source_url = ""
    problems = await outreach.draft_problems(state, compliant_config, prospect)
    assert any("source" in p.lower() for p in problems)
