"""Fully mocked SMTP/IMAP pilot using fictional scratch evidence."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from sellbird import outreach
from sellbird.agents.handler import Handler
from sellbird.agents.sender import Sender
from sellbird.collectors import discover as D
from sellbird.config import DailyWorkflowConfig
from sellbird.daily import DailyWorkflow
from sellbird.integrations.mail_provider import InboundMessage
from sellbird.integrations.smtp_mail import SmtpImapProvider
from sellbird.pilot import check_reply, prepare, preview, send_one
from tests.test_czech_outreach import activate, config, env, seed, state  # noqa: F401
from tests.test_local_business_pipeline import install_client


@pytest.fixture
def brain():
    return SimpleNamespace(load_skills_for_agent=lambda _: {},
                           load_prompt=lambda *_a, **_k: "",
                           think_json=AsyncMock(return_value={
                               "subject": "Example", "body": "Hi there, Example."
                           }),
                           preflight=AsyncMock(return_value=""),
                           is_within_budget=AsyncMock(return_value=True))


@pytest.fixture
def fake_mail(monkeypatch):
    mail = SimpleNamespace(inbound=[], sent=[], ack=[], fail=False)
    async def replies(provider, *a, **k):
        if mail.fail:
            raise OSError("mock IMAP outage")
        provider.reply_batch_complete = True
        return list(mail.inbound)
    async def ack(provider, uid):
        mail.ack.append(uid)
    async def smtp(message, **kwargs):
        mail.sent.append(message)
        return {}, "mock accepted"
    monkeypatch.setattr(SmtpImapProvider, "get_replies", replies)
    monkeypatch.setattr(SmtpImapProvider, "acknowledge_reply", ack)
    monkeypatch.setattr("aiosmtplib.send", smtp)
    monkeypatch.setattr("sellbird.main.in_quiet_hours", lambda _: False)
    return mail


async def stage(state, config, env):
    config.channels.email.require_approval = True
    _, prospect, _ = await seed(state, config)
    await state.add_prospect(prospect)
    await outreach.write_campaigns(state, config)
    await Sender(None, state, config, env).run()
    items = await state.get_outbox(status="pending_review")
    assert len(items) == 1
    item = items[0]["id"]
    return prospect, item


@pytest.mark.asyncio
async def test_pilot_exact_wire_one_selected_and_reply_campaign(state, config, env, brain, fake_mail, monkeypatch):
    prospect, item = await stage(state, config, env)
    extra = await state.add_outbox_item(prospect_id="other", to_email="other@example.test",
        subject="Example", body="Example", status="approved", send_at="2000-01-01")
    review = await preview(state, config, env, item)
    assert not review["blocks"]
    assert "Reply-To: sender@sender.example" in review["message"]
    from email import message_from_string, policy
    rendered = message_from_string(review["message"], policy=policy.default)
    assert "Example street" in rendered.get_body(preferencelist=("plain",)).get_content()
    await state.approve_outbox(item)
    result = await send_one(state, config, env, brain, item, review["review_sha256"], item)
    assert result["status"] == "sent" and len(fake_mail.sent) == 1
    assert result["smtp_code"] == 250 and result["smtp_attempts"] == 1
    assert fake_mail.sent[0].as_bytes().decode() == review["message"]
    assert (await state.get_outbox_item(extra))["status"] == "approved"
    fake_mail.inbound = [InboundMessage(provider_id="reply1", from_email=prospect.email,
        in_reply_to=result["message_id"], body="Prosím již nekontaktovat. STOP.")]
    checked = await check_reply(state, config, env, brain, item)
    assert not checked["smtp_attempted"] and checked["conversations"] == 1
    assert (await state.get_prospect(prospect.id)).status == "opted_out"
    assert await state.is_suppressed(prospect.email)
    convos = await state.get_conversations_by_status("closed")
    assert convos[0].campaign_id == (await state.get_outbox_item(item))["campaign_id"]
    assert await Handler(brain, state, config, env).run() is True
    assert len(await state.get_conversations_by_status("closed")) == 1
    assert len(fake_mail.sent) == 1
    with pytest.raises(ValueError):
        await send_one(state, config, env, brain, item, review["review_sha256"], item)


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["unapproved", "changed", "paused", "imap", "confirmation", "scheduler", "unsubscribe"])
async def test_pilot_fails_closed_before_smtp(state, config, env, brain, fake_mail, problem):
    prospect, item = await stage(state, config, env)
    review = await preview(state, config, env, item)
    if problem != "unapproved":
        await state.approve_outbox(item)
    if problem == "changed":
        await state.update_outbox_item(item, body="Edited")
    elif problem == "paused":
        await state.set_setting("sending_paused", "operator")
    elif problem == "imap":
        fake_mail.fail = True
    elif problem == "scheduler":
        config.daily_workflow.enabled = True
    elif problem == "unsubscribe":
        fake_mail.inbound = [InboundMessage(provider_id="stop", from_email=prospect.email, body="STOP")]
    with pytest.raises(ValueError):
        await send_one(state, config, env, brain, item, review["review_sha256"],
                       "wrong" if problem == "confirmation" else item)
    assert not fake_mail.sent


@pytest.mark.asyncio
async def test_uncertain_pilot_never_repeats(state, config, env, brain, fake_mail, monkeypatch):
    _, item = await stage(state, config, env)
    review = await preview(state, config, env, item)
    await state.approve_outbox(item)
    smtp = AsyncMock(side_effect=TimeoutError("mock ambiguous"))
    monkeypatch.setattr("aiosmtplib.send", smtp)
    result = await send_one(state, config, env, brain, item, review["review_sha256"], item)
    assert result["status"] == "unknown_delivery"
    with pytest.raises(ValueError):
        await send_one(state, config, env, brain, item, review["review_sha256"], item)
    assert smtp.await_count == 1


@pytest.mark.asyncio
async def test_real_daily_acquisition_to_approved_pilot_and_bounce(
        state, config, env, brain, fake_mail, monkeypatch, approved_product_knowledge):
    config.icp.industries = ["zubní ordinace", "fyzioterapie"]
    config.daily_workflow = DailyWorkflowConfig(enabled=True, mode="outreach")
    config.channels.email.require_approval = True
    config.compliance.czech_outreach.auto_discover = True
    config.usage.quiet_hours.timezone = "Europe/Prague"
    await activate(state, config)
    class Provider(D.DiscoveryProvider):
        key = "serper"
        def estimate(self, queries):
            return 0.002
        async def fetch(self, client, env, query):
            if "fyzioterapie" in query.keyword():
                return []
            return [D.Business(name="Example Clinic", raw_title="Zubni ordinace Praha",
                domain="clinic.test", website="https://clinic.test",
                source_url="https://clinic.test", provider="serper")] * 2
    monkeypatch.setitem(D.PROVIDERS, "serper", Provider())
    monkeypatch.setattr("sellbird.config.load_env", lambda: env)
    def http(request):
        return httpx.Response(200, text='<h1>Zubni ordinace Praha</h1><a href="mailto:info@clinic.test">Email</a>',
                              headers={"content-type": "text/html"})
    install_client(monkeypatch, http)
    from sellbird.pipeline import run_profile_stage
    async def profile(state, **kwargs):
        result = await run_profile_stage(state, **kwargs)
        companies = await state.companies_with_validated_profile(kwargs["discovery_run_id"])
        assert len(companies) == 1
        now = datetime.now(UTC)
        await state.store_outreach_authorization(outreach.Authorization(
            email="info@clinic.test", company_id=companies[0]["id"],
            contact_source="https://clinic.test/contact",
            sender_legal_name=config.compliance.czech_outreach.legal_name,
            purpose=config.compliance.czech_outreach.value_proposition, basis="prior_consent",
            basis_reason="Fictional test consent record",
            contact_type="business", evidence_ref="private://fictional-test-consent", reviewed_by="operator",
            verified_at=now,
            granted_at=now-timedelta(days=1), expires_at=now+timedelta(days=1),
            prior_informed_consent=True, gdpr_basis_documented=True, transparency_documented=True))
        return result
    monkeypatch.setattr("sellbird.pipeline.run_profile_stage", profile)
    monkeypatch.setattr("sellbird.integrations.email_finder.get_mx_host", AsyncMock(return_value="mx.example"))
    monkeypatch.setattr("sellbird.integrations.email_finder.verify_reoon",
                        AsyncMock(return_value={"status": "valid"}))
    workflow = DailyWorkflow(state, config, env, brain)
    now = datetime(2026, 11, 13, 9, tzinfo=UTC)
    result = await workflow.run_due(now=now)
    assert result["status"] == "completed"
    assert result["counts"]["qualification"]["1"] == 1
    assert result["counts"]["contacts_created"] == 1
    assert len(await state.get_prospects_by_status("queued")) == 1
    assert await DailyWorkflow(state, config, env, brain).run_due(now=now) is None
    assert len(await state.get_campaigns_by_status("draft")) == 1
    await Sender(brain, state, config, env).run()
    pending = await state.get_outbox(status="pending_review")
    assert len(pending) == 1 and not fake_mail.sent
    config.daily_workflow.enabled = False
    await activate(state, config)
    item = pending[0]["id"]
    review = await preview(state, config, env, item)
    assert any("selected message differs from reviewed Czech template" in block
               for block in review["blocks"])
    prospect = await state.get_prospect(pending[0]["prospect_id"])
    await state.update_outbox_item(
        item, subject=outreach.SUBJECT, body=outreach.draft(config, prospect))
    review = await preview(state, config, env, item)
    assert not review["blocks"]
    assert await state.approve_outbox(item) == 1
    assert (await state.get_outbox_item(item))["status"] == "approved"
    sent = await send_one(state, config, env, brain, item, review["review_sha256"], item)
    assert sent["status"] == "sent" and len(fake_mail.sent) == 1
    fake_mail.inbound = [InboundMessage(provider_id="dsn", from_email="postmaster@example.test",
        in_reply_to=sent["message_id"], is_bounce=True)]
    assert await Handler(brain, state, config, env).run()
    assert (await state.get_prospects_by_status("contacted"))[0].email_status == "invalid"
    assert await state.is_suppressed("info@clinic.test")


def test_bounce_uses_attached_original_message_id_not_a_guessed_recipient():
    raw = (
        b"From: postmaster@example.test\r\nSubject: Delivery status notification\r\n"
        b"Message-ID: <dsn@example.test>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/report; boundary=example\r\n\r\n"
        b"--example\r\nContent-Type: text/plain\r\n\r\nUndeliverable\r\n"
        b"--example\r\nContent-Type: message/rfc822\r\n\r\n"
        b"From: sender@sender.example\r\nTo: info@clinic.test\r\n"
        b"Message-ID: <original@sender.example>\r\n\r\nExample\r\n--example--\r\n"
    )
    parsed = SmtpImapProvider._parse_rfc822(raw, strict=True)
    assert parsed.is_bounce and parsed.in_reply_to == "<original@sender.example>"


@pytest.mark.asyncio
async def test_concurrent_pilots_only_one_smtp(state, config, env, brain, fake_mail):
    _, item = await stage(state, config, env)
    review = await preview(state, config, env, item)
    await state.approve_outbox(item)
    results = await asyncio.gather(
        *(send_one(state, config, env, brain, item, review["review_sha256"], item) for _ in range(2)),
        return_exceptions=True)
    assert sum(isinstance(r, dict) and r["status"] == "sent" for r in results) == 1
    assert len(fake_mail.sent) == 1


@pytest.mark.asyncio
async def test_prepare_one_selected_contact_with_kill_switch_and_email_disabled(state, config, env, fake_mail, monkeypatch):
    import json
    config.channels.email.require_approval = True
    company, prospect, _ = await seed(state, config)
    config.channels.email.enabled = False
    runs = await state.get_runs()
    discovery = next(r["id"] for r in runs if r["stage"] == "discover")
    profile = next(r["id"] for r in runs if r["stage"] == "profile")
    async with state._connect() as db:
        await db.execute("UPDATE runs SET params_json=? WHERE id=?",
                         (json.dumps({"discovery_run_id": discovery}), profile))
        await db.commit()
    await state.add_observation(company_id=company, signal_code="BUSINESS_CONTACT", collector="profile",
        run_id=profile, value_text=json.dumps({"kind": "email", "value": "unselected@clinic.test",
            "evidence_url": prospect.source_url}), evidence_url=prospect.source_url)
    await state.set_setting("sending_paused", "operator")
    mx = AsyncMock(return_value="mx.example")
    verifier = AsyncMock(return_value={"status": "valid"})
    monkeypatch.setattr("sellbird.integrations.email_finder.get_mx_host", mx)
    monkeypatch.setattr("sellbird.integrations.email_finder.verify_reoon", verifier)
    review = await prepare(state, config, env, company, prospect.email, discovery)
    assert review["status"] == "pending_review" and review["to"] == prospect.email
    assert "Example street" in review["text"]
    assert await state.get_setting("sending_paused") == "operator"
    assert not config.channels.email.enabled and not fake_mail.sent
    assert len(await state.get_prospects_by_status("queued")) == 1
    verifier.assert_awaited_once_with(prospect.email, env.reoon_api_key)
    repeated = await prepare(state, config, env, company, prospect.email, discovery)
    assert repeated["outbox_id"] == review["outbox_id"]
    assert verifier.await_count == 1 and len(await state.get_outbox()) == 1
