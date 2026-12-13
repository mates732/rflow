"""Isolated workflow: real discovery core, seeded profile evidence, mocked mail."""

import json
from datetime import UTC

import httpx
import pytest

from rflow import outreach
from rflow.agents.handler import Handler
from rflow.collectors import discover
from rflow.collectors import profile as profile_collector
from rflow.config import CzechOutreachConfig, EnvConfig, rFlowConfig
from rflow.integrations import email_finder
from rflow.integrations.mail_provider import InboundMessage, SendResult
from rflow.integrations.smtp_mail import SmtpImapProvider
from rflow.models.prospect import Prospect
from rflow.operator_center import (
    analyze_inbox_message,
    controls,
    stage_inbox_reply,
)
from rflow.operator_identity import operator_config_path
from rflow.personalized import generate_previews
from rflow.pipeline import create_profile_contacts, run_profile_stage
from rflow.qualification import qualify_discovery
from rflow.reviewed_sending import stage_preview
from rflow.signals import seed_signal_catalog
from rflow.state import StateManager
from tests.test_dashboard_signals import client  # noqa: F401
from tests.test_outbox_native import (
    Env,
    FakeProvider,
    _config_instance,
    make_sender,
)


class DraftOnlyBrain:
    def __init__(self):
        self.draft = ""
        self.category = "service_question"
        self.source_ids = []
        self.calls = []

    def use_draft(self, draft, category, source_ids):
        self.draft = draft
        self.category = category
        self.source_ids = (
            [source_ids] if isinstance(source_ids, str) else list(source_ids)
        )

    async def think(self, prompt, **kwargs):
        task = kwargs.get("task")
        self.calls.append(task)
        if task == "operator_response_generation":
            return json.dumps({
                "category": self.category,
                "confidence": 0.99,
                "summary": "Answers using only the approved service description.",
                "escalation_reason": "",
                "draft_reply": self.draft,
                "source_ids": self.source_ids,
            })
        if task == "operator_response_review":
            return json.dumps({
                "decision": "PASS",
                "confidence": 0.99,
                "checks": {
                    "factual_accuracy": "pass",
                    "relevance": "pass",
                    "language": "pass",
                    "completeness": "pass",
                    "security": "pass",
                    "policy_compliance": "pass",
                    "customer_intent": "pass",
                },
                "issues": [],
                "required_changes": [],
                "reasoning_summary": "The draft is supported and addresses the question.",
                "approved_response": self.draft,
            })
        raise AssertionError(f"Unexpected model task: {task}")


async def _inbox_row_id(state, provider_id):
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT id FROM inbox_messages WHERE provider_id=?", (provider_id,)
        )).fetchone()
    assert row is not None
    return row[0]


async def _store_question(state, provider_id, body):
    message_id, created = await state.store_inbox_message({
        "mailbox_id": "isolated-test-mailbox",
        "provider_id": provider_id,
        "from_email": "owner@example.test",
        "to_email": "team@example.test",
        "subject": "Question",
        "body": body,
    })
    assert created
    return message_id


@pytest.mark.asyncio
async def test_discovered_company_to_approved_email_and_human_handoff(
    client, tmp_path, monkeypatch,
):
    from tests.conftest import approve_fictional_source_knowledge

    state = StateManager(str(client.db_path))
    await state.init_db()
    await approve_fictional_source_knowledge(
        state, tmp_path / "approved-source-home", monkeypatch,
    )
    await seed_signal_catalog(state)
    await state.set_signal_status("BUSINESS_CONTACT", "confirmed")
    preview_config = rFlowConfig(
        persona={
            "name": "Example Operator", "company": "Example Sender",
            "role": "Owner", "email": "sender@example.test",
            "linkedin": "", "tone": "professional",
        },
        product={
            "name": "Virtual receptionist",
            "description": "A virtual receptionist.",
            "pricing": "", "key_benefits": [], "objection_responses": {},
        },
        icp={
            "industries": ["dentists"], "company_size": "any",
            "titles": ["Owner"], "geography": ["Praha"],
            "local_business": True, "country_code": "CZ",
        },
    )
    preview_config.channels.email.enabled = True
    preview_config.channels.email.provider = "smtp"
    preview_config.channels.email.require_approval = True
    preview_config.channels.email.max_daily_sends = 5
    preview_config.channels.email.min_send_interval_minutes = 0
    preview_config.compliance.postal_address = "Example Street 1, Example City"
    preview_config.compliance.opt_out_line = "For removal, reply STOP."
    preview_config.compliance.czech_outreach = CzechOutreachConfig(
        enabled=True, legal_name="Example Sender", registration_id="TEST-ONLY",
        identification_reviewed=True, privacy_url="https://sender.example/privacy",
        value_proposition="Fictional virtual receptionist for incoming calls.",
        verifier="reoon", processor_reviewed=True,
        processor_evidence_ref="private://isolated-test-processor-review",
    )
    monkeypatch.setattr(
        "rflow.config.load_config",
        lambda *_args, **_kwargs: preview_config,
    )

    class FixtureProvider(discover.DiscoveryProvider):
        key = "isolated_e2e"
        label = "Isolated E2E fixture"

        async def fetch(self, _client, _env, _query):
            return [discover.Business(
                name="Example Clinic", domain="clinic.test",
                website="https://clinic.test", location="Praha",
                source_url="https://clinic.test/about", provider=self.key,
                raw_title="Zubni ordinace Praha", snippet="Example business profile.",
            )]

    monkeypatch.setitem(discover.PROVIDERS, FixtureProvider.key, FixtureProvider())
    email_env = EnvConfig(reoon_api_key="fixture-only")
    monkeypatch.setattr("rflow.config.load_env", lambda: email_env)
    discovery_report = await discover.run_discovery(
        state, preview_config, FixtureProvider.key,
        [discover.DiscoveryQuery(term="dentists", location="Praha", limit=1)],
    )
    assert discovery_report.new_companies == 1
    discovery_run = discovery_report.run_id
    async with state._connect() as db:
        company_row = await (await db.execute(
            "SELECT id FROM companies WHERE domain='clinic.test'"
        )).fetchone()
    assert company_row
    company_id = company_row[0]
    pages = {
        "/": '<h1>Zubni ordinace Praha</h1><a href="/kontakt">Kontakt</a>',
        "/kontakt": (
            '<h1>Kontakt</h1><p>Zubni ordinace v Praze.</p>'
            '<a href="mailto:info@clinic.test">Email</a>'
        ),
    }

    def respond(request):
        body = pages.get(request.url.path, "")
        return httpx.Response(
            200 if body else 404, text=body,
            headers={"content-type": "text/html"},
        )

    monkeypatch.setattr(
        profile_collector, "public_http_client",
        lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(respond), **kwargs,
        ),
    )
    profiled, observations_count, profile_run = await run_profile_stage(
        state, config=preview_config, discovery_run_id=discovery_run,
    )
    assert profiled == 1 and observations_count > 0
    [profile_attempt] = await state.get_profile_attempts(run_id=profile_run)
    assert profile_attempt["status"] == "completed"
    assert profile_attempt["identity_status"] == "validated"
    assert any(
        "info@clinic.test" in observation["value_text"]
        for observation in await state.get_observations(
            company_id=company_id, signal_code="BUSINESS_CONTACT",
        )
    )

    async def verified_mx(_domain):
        return "mx.fixture"

    async def verified_address(_email, _api_key):
        return {"status": "deliverable"}

    monkeypatch.setattr(email_finder, "get_mx_host", verified_mx)
    monkeypatch.setattr(email_finder, "verify_reoon", verified_address)
    assert await create_profile_contacts(
        state, preview_config, discovery_run_id=discovery_run,
    ) == 1
    prospect = await state.get_prospect_by_email("info@clinic.test")
    assert prospect and not prospect.email_verified
    assert json.loads(prospect.personalization_notes)["discovery_run_id"] == discovery_run
    assert await outreach.collect_public_contacts(
        state, preview_config, email_env, discovery_run_id=discovery_run,
        verify=True,
    ) == 0
    prospect = await state.get_prospect_by_email("info@clinic.test")
    assert prospect and prospect.email_verified
    prospect_id = prospect.id
    contact_url = "https://clinic.test/kontakt"
    prospect = await state.get_prospect(prospect_id)
    assert prospect

    [qualified] = qualify_discovery(state.db_path, discovery_run)
    assert qualified["category"] == 1
    email_contact = next(
        contact for contact in qualified["contacts"] if contact["kind"] == "email"
    )
    assert email_contact["email_deliverability_verified"]
    assert qualified["marketing_permission"] == "not_assessed"

    rules = tmp_path / "email-rules.md"
    rules.write_text(
        "---\nsignature: Example Operator\n---\n"
        "Use only cited facts. Keep the message short and factual.\n",
        encoding="utf-8",
    )

    class PreviewBrain:
        async def think_json(self, *_args, **_kwargs):
            return {
                "subject": "A question about your clinic",
                "body": (
                    "Hello, I saw your clinic in Praha. Would a virtual receptionist "
                    "be useful for your team?"
                ),
                "evidence_ids": ["service", "location"],
            }

    preview = await generate_previews(
        state, preview_config, PreviewBrain(), [prospect], str(rules),
    )
    assert preview[0]["status"] == "draft_review_only"
    assert preview[0]["sending_enabled"] is False
    staged = await stage_preview(
        state, preview_config, preview[0], prospect_id,
    )
    initial_id = staged["outbox_id"]
    assert len(await state.get_outbox()) == 1
    assert (await state.get_outbox_item(initial_id))["status"] == "pending_review"

    operator_path = operator_config_path(state.db_path)
    operator_path.write_text(
        json.dumps({"name": "Example Operator"}), encoding="utf-8",
    )
    operator_path.chmod(0o600)
    pending = client.get("/api/outbox").json()["pending"][0]
    assert pending["context"]["authorization"]["approval_problem"]
    blocked = client.post(f"/api/outbox/{initial_id}/approve")
    assert blocked.status_code == 409
    assert (await state.get_outbox_item(initial_id))["status"] == "pending_review"

    from datetime import datetime, timedelta

    now = datetime.now(UTC)
    recorded = client.post(
        f"/api/outbox/{initial_id}/authorization",
        json={
            "contact_source": contact_url,
            "sender_legal_name": preview_config.compliance.czech_outreach.legal_name,
            "purpose": preview_config.compliance.czech_outreach.value_proposition,
            "basis": "prior_consent",
            "basis_reason": "Fictional test evidence",
            "contact_type": "business",
            "evidence_ref": "private://isolated-test-consent",
            "granted_at": (now - timedelta(days=1)).isoformat(),
            "expires_at": (now + timedelta(days=30)).isoformat(),
            "prior_informed_consent": True,
            "gdpr_basis_documented": True,
            "transparency_documented": True,
        },
    )
    assert recorded.status_code == 200 and recorded.json()["success"]
    assert recorded.json()["approval_problem"] is None
    assert (await state.get_outbox_item(initial_id))["status"] == "pending_review"

    provider = FakeProvider()
    approval = client.post(f"/api/outbox/{initial_id}/approve")
    assert approval.status_code == 200
    assert (await state.get_outbox_item(initial_id))["approved_by"] == "Example Operator"
    await make_sender(state, provider)._run_native()
    assert (await state.get_outbox_item(initial_id))["status"] == "sent"
    assert len(provider.sent) == 1

    customer_reply = (
        "Hello, we are interested. How much would this cost? "
        "Please send a specific offer."
    )
    provider.inbound = [InboundMessage(
        provider_id="isolated-interest",
        from_email="info@clinic.test",
        to_email="team@example.test",
        subject="Re: A question about your clinic",
        body=customer_reply,
        message_id="<reply@example.test>",
        in_reply_to="<m1@x>",
        thread_ref="t1",
        headers={"references": "<m1@x>"},
    )]
    brain = DraftOnlyBrain()
    handler = Handler(brain, state, _config_instance(), Env())
    handler.provider = provider
    assert await handler._run_native(safety_only=True)

    reply_id = await _inbox_row_id(state, "isolated-interest")
    message = await state.get_inbox_message(reply_id)
    assert message["folder"] == "needs_attention"
    assert message["analysis"]["generation_status"] == "policy_handoff"
    assert message["analysis"]["handoff_summary"]["request"] == customer_reply
    [conversation] = await state.get_conversations_by_status("needs_human")
    assert conversation.prospect_id == prospect_id
    assert conversation.thread[-1].content == customer_reply
    handoff = await state.get_sales_handoff(conversation.id)
    assert handoff["summary"]["reason_code"] == "individual_pricing"
    dashboard = client.get("/api/conversations").json()
    visible = next(item for item in dashboard if item["id"] == conversation.id)
    assert visible["status"] == "needs_human"
    assert visible["primary_operator"] == "Example Operator"
    assert visible["thread"][-1]["content"] == customer_reply
    await handler._run_native(safety_only=True)
    [persisted] = await state.get_conversations_by_status("needs_human")
    assert persisted.id == conversation.id
    assert len(persisted.thread) == 1
    async with state._connect() as db:
        duplicate_count = (await (await db.execute(
            "SELECT COUNT(*) FROM inbox_messages WHERE provider_id='isolated-interest'"
        )).fetchone())[0]
    assert duplicate_count == 1
    assert brain.calls == []
    assert len(provider.sent) == 1
    assert await state.get_outbox(status="pending_review", kind="reply") == []

    class FakeSMTPProvider(SmtpImapProvider):
        def __init__(self):
            super().__init__(preview_config, EnvConfig(
                smtp_host="smtp.example.test", smtp_port=587,
                smtp_username="sender@example.test", smtp_password="fake-password",
                imap_host="imap.example.test", imap_port=993,
                imap_username="sender@example.test", imap_password="fake-password",
            ))
            self.sent = []

        async def send_email(
            self, to_email, subject, body, thread_ref="", in_reply_to="",
            headers=(), outreach_permit=None, references="",
        ):
            self.sent.append({
                "to": to_email, "subject": subject, "body": body,
                "thread_ref": thread_ref, "in_reply_to": in_reply_to,
                "references": references,
            })
            return SendResult(
                ok=True, message_id="<operator-reply@example.test>",
                thread_ref="<operator-reply@example.test>",
            )

    smtp_provider = FakeSMTPProvider()
    monkeypatch.setattr(
        "rflow.integrations.mail_provider.get_mail_provider",
        lambda *_args, **_kwargs: smtp_provider,
    )
    monkeypatch.setattr(
        "rflow.agents.sender.get_mail_provider",
        lambda *_args, **_kwargs: smtp_provider,
    )
    email_env = EnvConfig(
        reoon_api_key="fixture-only", smtp_host="smtp.example.test",
        smtp_port=587, smtp_username="sender@example.test",
        smtp_password="fake-password", imap_host="imap.example.test",
        imap_port=993, imap_username="sender@example.test",
        imap_password="fake-password",
    )
    monkeypatch.setattr("rflow.config.load_env", lambda: email_env)
    from datetime import datetime, timedelta
    checked_at = datetime.now(UTC)
    await state.activate_czech_outreach(preview_config, {
        "config_digest": outreach.config_digest(preview_config),
        "evidence_ref": "private://isolated-test-activation",
        "reviewed_by": "Example Operator",
        "remote_campaigns_stopped": True,
        "granted_at": checked_at.isoformat(),
        "expires_at": (checked_at + timedelta(days=30)).isoformat(),
    })
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": preview_config.persona.email, "at": checked_at.isoformat(),
    }))
    reply_draft = "Thank you for your message. I will follow up with you."
    preview_response = client.post(
        f"/api/inbox/{reply_id}/reply/preview", json={"body": reply_draft})
    assert preview_response.status_code == 200
    reply_preview = preview_response.json()
    assert reply_preview["can_send"] is True
    assert reply_preview["in_reply_to"] == "<reply@example.test>"
    assert reply_preview["references"] == "<m1@x> <reply@example.test>"
    reply_outbox_id = reply_preview["outbox_id"]

    await state.set_setting("sending_paused", "1")
    kill_switch = client.post(
        f"/api/outbox/{reply_outbox_id}/send",
        json={"expected_updated_at": reply_preview["updated_at"]},
    )
    assert kill_switch.status_code == 409
    assert (await state.get_outbox_item(reply_outbox_id))["status"] == "pending_review"
    await state.set_setting("sending_paused", "")

    from rflow.operator_center import set_global_pause
    await set_global_pause(state, True)
    pause_all = client.post(
        f"/api/outbox/{reply_outbox_id}/send",
        json={"expected_updated_at": reply_preview["updated_at"]},
    )
    assert pause_all.status_code == 409
    await set_global_pause(state, False)

    with monkeypatch.context() as broken_limiter:
        def unavailable(*_args, **_kwargs):
            raise RuntimeError("synthetic rate limiter failure")
        broken_limiter.setattr("rflow.rate_limiter.RateLimiter", unavailable)
        held_reply = client.post(
            f"/api/outbox/{reply_outbox_id}/send",
            json={"expected_updated_at": reply_preview["updated_at"]},
        )
    assert held_reply.status_code == 503
    assert (await state.get_outbox_item(reply_outbox_id))["status"] == "pending_review"
    assert not smtp_provider.sent

    sent_reply = client.post(
        f"/api/outbox/{reply_outbox_id}/send",
        json={"expected_updated_at": reply_preview["updated_at"]},
    )
    assert sent_reply.status_code == 200, (
        sent_reply.text,
        (await state.get_outbox_item(reply_outbox_id))["error"],
    )
    assert sent_reply.json()["success"] is True
    assert smtp_provider.sent[0]["in_reply_to"] == "<reply@example.test>"
    assert smtp_provider.sent[0]["references"] == "<m1@x> <reply@example.test>"
    sent_item = await state.get_outbox_item(reply_outbox_id)
    assert sent_item["status"] == "sent"
    conversation = await state.get_conversation(conversation.id)
    assert conversation.status == "open"
    assert conversation.thread[-1].content == reply_draft
    assert conversation.thread[-1].sender == "Example Operator"
    duplicate_send = client.post(
        f"/api/outbox/{reply_outbox_id}/send",
        json={"expected_updated_at": reply_preview["updated_at"]},
    )
    assert duplicate_send.status_code == 409
    async with state._connect() as db:
        audit_rows = await (await db.execute(
            "SELECT action_type, details_json FROM actions WHERE action_type IN "
            "('outbox_approved', 'email_sent') ORDER BY rowid DESC LIMIT 2"
        )).fetchall()
    audit = {row[0]: json.loads(row[1]) for row in audit_rows}
    assert audit["outbox_approved"]["reviewed_by"] == "Example Operator"
    assert audit["email_sent"]["approved_by"] == "Example Operator"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "has_attachments", "attachment_present"),
    [
        ("Please see the attached file.", True, True),
        ("Please see the attached file.", False, False),
        ("Prosím, podívejte se do přílohy.", False, False),
    ],
)
async def test_inbound_attachments_stop_ai_and_route_for_human_review(
    client, body, has_attachments, attachment_present,
):
    state = StateManager(str(client.db_path))
    await state.init_db()
    prospect_id = await state.add_prospect(Prospect(
        first_name="Alex", last_name="Example", company="Example Salon",
        email="owner@example.test", status="contacted",
    ))
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id=f"attachment-{has_attachments}-{attachment_present}",
        from_email="owner@example.test",
        to_email="team@example.test",
        subject="Document for review",
        body=body,
        message_id="<attachment@example.test>",
        has_attachments=has_attachments,
    )]
    brain = DraftOnlyBrain()
    handler = Handler(brain, state, _config_instance(), Env())
    handler.provider = provider

    assert await handler._run_native(safety_only=True)

    message = await state.get_inbox_message(
        await _inbox_row_id(
            state, f"attachment-{has_attachments}-{attachment_present}",
        )
    )
    assert message["prospect_id"] == prospect_id
    assert message["folder"] == "needs_attention"
    assert message["analysis"]["attachment_review_required"] is True
    assert message["analysis"]["attachment_present"] is attachment_present
    assert message["analysis"]["draft_reply"] == ""
    assert message["analysis"]["generation_status"] == "policy_handoff"
    assert await state.list_inbox_analysis_candidates() == []
    [conversation] = await state.get_conversations_by_status("needs_human")
    assert conversation.prospect_id == prospect_id
    handoff = await state.get_sales_handoff(conversation.id)
    assert handoff["summary"]["reason_code"] == "attachment_review"
    assert handoff["summary"]["attachment_present"] is attachment_present
    assert brain.calls == []
    assert provider.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("Could we schedule a meeting?", "meeting_requested"),
        ("I'm interested in learning more.", "positive_interest"),
        ("I want to make a complaint about how this was handled.", "customer_complaint"),
    ],
)
async def test_positive_sales_replies_create_dashboard_handoffs(client, body, reason):
    state = StateManager(str(client.db_path))
    await state.init_db()
    prospect_id = await state.add_prospect(Prospect(
        first_name="Alex", last_name="Example", company="Example Salon",
        email="owner@example.test", status="contacted",
    ))
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="positive-" + reason,
        from_email="owner@example.test",
        to_email="team@example.test",
        subject="Re: Example service",
        body=body,
        message_id=f"<positive-{reason}@example.test>",
    )]
    brain = DraftOnlyBrain()
    handler = Handler(brain, state, _config_instance(), Env())
    handler.provider = provider

    assert await handler._run_native(safety_only=True)

    message = await state.get_inbox_message(
        await _inbox_row_id(state, "positive-" + reason)
    )
    conversation = await state.get_conversation(message["conversation_id"])
    handoff = await state.get_sales_handoff(conversation.id)
    dashboard = client.get("/api/conversations").json()
    visible = next(item for item in dashboard if item["id"] == conversation.id)

    assert prospect_id == conversation.prospect_id
    assert conversation.status == "needs_human"
    assert handoff["summary"]["reason_code"] == reason
    assert handoff["summary"]["history_available"] is False
    assert visible["handoff"]["reason_code"] == reason
    assert visible["thread"][-1]["content"] == body
    assert brain.calls == []
    assert provider.sent == []


@pytest.mark.asyncio
async def test_sales_flow_e2e_draft_only_handoff_and_context(client, tmp_path, monkeypatch):
    from rflow import workspace_home
    from rflow.workspace_home import Home

    monkeypatch.setattr(
        workspace_home, "current_home",
        lambda: Home.for_root(tmp_path / "isolated-workspace"),
    )
    state = StateManager(str(client.db_path))
    await state.init_db()
    prospect_id = await state.add_prospect(Prospect(
        first_name="Alex", last_name="Example", company="Salon Example",
        title="Owner", email="owner@example.test", status="contacted",
    ))
    knowledge_id = await state.save_knowledge_entry(
        "", "Virtual receptionist basics", "service_question",
        "Virtuální telefonická recepce může přijímat příchozí hovory, odpovídat "
        "na běžné dotazy a podle nakonfigurovaného nastavení předávat požadavky dál.",
        source_ref="Operator-reviewed isolated test fixture",
    )
    assert await state.review_knowledge_entry(
        knowledge_id, "approved", verification_status="operator_verified",
    )
    objection_knowledge_id = await state.save_knowledge_entry(
        "", "K ničemu? Proč platit za virtuální recepci", "general_information",
        "Pokud firma nestíhá zvedat příchozí hovory, podle nastavení může "
        "virtuální recepce hovory přijímat a odpovídat na běžné dotazy. "
        "Vhodnost závisí na konkrétním provozu; úspora ani výsledek nejsou garantované.",
        source_ref="Operator-reviewed isolated test fixture",
    )
    assert await state.review_knowledge_entry(
        objection_knowledge_id, "approved", verification_status="operator_verified",
    )
    config = _config_instance()
    config.product.name = "Virtual phone receptionist"
    config.product.description = "Answers incoming calls and common questions."
    config.product.pricing = ""
    config.channels.email.require_approval = True
    monkeypatch.setattr(
        "rflow.config.load_config",
        lambda *_args, **_kwargs: config,
    )
    provider = FakeProvider()
    handler = Handler(DraftOnlyBrain(), state, config, Env())
    handler.provider = provider
    brain = DraftOnlyBrain()

    current = await controls(state)
    assert current["auto_processing_enabled"] is False
    assert current["auto_reply_enabled"] is False

    async def receive(provider_id, body):
        provider.inbound = [InboundMessage(
            provider_id=provider_id,
            from_email="owner@example.test",
            to_email="team@example.test",
            subject="Question about virtual reception",
            body=body,
            message_id=f"<{provider_id}@example.test>",
        )]
        assert await handler._run_native(safety_only=True) is True
        return await _inbox_row_id(state, provider_id)

    first_text = (
        "Dobrý den, zajímalo by mě, jak funguje vaše virtuální telefonická "
        "recepce. Máme salon a často nestíháme zvedat telefony."
    )
    first_id = await receive("salon-first", first_text)
    first = await state.get_inbox_message(first_id)
    assert first["prospect_id"] == prospect_id
    assert first["folder"] == "inbox"

    first_draft = (
        "Rozumím. Virtuální recepce může přijímat příchozí hovory, odpovídat "
        "na běžné dotazy a podle nastavení předávat požadavky dál. Které hovory "
        "byste potřebovali zachytit nejčastěji?"
    )
    brain.use_draft(first_draft, "service_question", knowledge_id)
    first_analysis = await analyze_inbox_message(state, first_id, brain, config)
    assert first_analysis["review"]["decision"] == "PASS", first_analysis["review"]
    assert first_analysis["source_ids"] == [knowledge_id]
    assert "které hovory" in first_analysis["draft_reply"].lower()
    first_outbox_id = await stage_inbox_reply(
        state, first_id, first_analysis["draft_reply"],
        category=first_analysis["category"],
    )
    assert (await state.get_outbox_item(first_outbox_id))["status"] == "pending_review"
    assert provider.sent == []

    sim_text = (
        "A jak by to fungovalo s naším současným telefonním číslem? "
        "Museli bychom kupovat novou SIM kartu?"
    )
    sim_id = await receive("salon-sim", sim_text)
    sim_analysis = await analyze_inbox_message(state, sim_id, brain, config)
    assert sim_analysis["generation_status"] == "policy_handoff"
    assert sim_analysis["handoff_summary"]["reason_code"] == "sim_requirement"
    sim_outbox_id = await stage_inbox_reply(
        state, sim_id, sim_analysis["draft_reply"], category=sim_analysis["category"],
    )
    assert (await state.get_outbox_item(sim_outbox_id))["status"] == "pending_review"
    assert (await state.get_outbox_item(first_outbox_id))["status"] == "cancelled"
    assert provider.sent == []

    objection_text = (
        "Upřímně mi to přijde trochu k ničemu. Proč bych za to měl platit?"
    )
    objection_id = await receive("salon-objection", objection_text)
    calls_before_objection = len(brain.calls)
    objection_draft = (
        "Rozumím, že to pro vás musí dávat smysl. Podle nastavení může recepce "
        "přijímat hovory a odpovídat na běžné dotazy. Jak často se vám dnes "
        "stává, že nestíháte telefon zvednout?"
    )
    brain.use_draft(
        objection_draft, "general_information", objection_knowledge_id,
    )
    objection_analysis = await analyze_inbox_message(
        state, objection_id, brain, config,
    )
    assert objection_analysis["review"]["decision"] == "PASS"
    assert objection_analysis["source_ids"] == [objection_knowledge_id]
    assert objection_analysis["draft_reply"] == objection_draft
    assert len(brain.calls) > calls_before_objection
    objection_message = await state.get_inbox_message(objection_id)
    assert (await state.get_conversation(
        objection_message["conversation_id"]
    )).status == "open"
    objection_outbox_id = await stage_inbox_reply(
        state, objection_id, objection_analysis["draft_reply"],
        category=objection_analysis["category"],
    )
    assert (await state.get_outbox_item(objection_outbox_id))["status"] == "pending_review"
    assert (await state.get_outbox_item(sim_outbox_id))["status"] == "cancelled"

    price_text = "Dobře, a kolik by to celé stálo? Pošlete mi konkrétní nabídku."
    price_id = await receive("salon-price", price_text)
    calls_before_price = len(brain.calls)
    price_analysis = await analyze_inbox_message(state, price_id, brain, config)
    assert price_analysis["category"] == "pricing"
    assert price_analysis["generation_status"] == "policy_handoff"
    assert price_analysis["draft_reply"]
    assert not any(char.isdigit() for char in price_analysis["draft_reply"])
    assert len(brain.calls) == calls_before_price
    price_outbox_id = await stage_inbox_reply(
        state, price_id, price_analysis["draft_reply"],
        category=price_analysis["category"],
    )
    assert (await state.get_outbox_item(price_outbox_id))["status"] == "pending_review"
    assert (await state.get_outbox_item(objection_outbox_id))["status"] == "cancelled"
    assert provider.sent == []

    summary = price_analysis["handoff_summary"]
    [conversation] = await state.get_conversations_by_status("needs_human")
    assert summary["customer_name"] == "Alex Example"
    assert summary["company"] == "Salon Example"
    assert summary["business_type"] == "salon"
    assert summary["solution_interest"] == [
        "virtual_reception", "sim_connection_or_supply",
    ]
    assert summary["sim_connection_requested"] is True
    assert summary["sim_purchase_requested"] is True
    assert summary["request"] == price_text
    assert summary["objections"] == [objection_text]
    assert summary["customer_stated"]["virtual_reception_interest"]["value"] is True
    assert summary["customer_stated"]["current_phone_number_interest"]["value"] is True
    assert summary["pricing_requested"] is True
    assert summary["discount_requested"] is False
    assert summary["demo_requested"] is False
    assert any(item["reason_code"] == "individual_pricing"
               for item in summary["requirements"])
    assert summary["inferred"] == []
    assert summary["history_available"] is True
    assert summary["already_explained"] == []
    assert [item.content for item in conversation.thread] == [
        first_text, sim_text, objection_text, price_text,
    ]

    async with state._connect() as db:
        actions_before_duplicate = (await (await db.execute(
            "SELECT COUNT(*) FROM actions WHERE action_type='sales_handoff_requested'"
        )).fetchone())[0]
    inbox_count_before_duplicate = len(await state.list_inbox_messages(
        folder="needs_attention", limit=100,
    ))
    provider.inbound = [InboundMessage(
        provider_id="salon-price-redelivery",
        from_email="owner@example.test",
        to_email="team@example.test",
        subject="Question about virtual reception",
        body=price_text,
        message_id="<salon-price@example.test>",
    )]
    await handler._run_native(safety_only=True)
    async with state._connect() as db:
        actions_after_duplicate = (await (await db.execute(
            "SELECT COUNT(*) FROM actions WHERE action_type='sales_handoff_requested'"
        )).fetchone())[0]
    inbox_count_after_duplicate = len(await state.list_inbox_messages(
        folder="needs_attention", limit=100,
    ))
    assert actions_after_duplicate == actions_before_duplicate
    assert actions_after_duplicate == 1
    assert inbox_count_after_duplicate == inbox_count_before_duplicate
    [persisted_after_duplicate] = await state.get_conversations_by_status("needs_human")
    assert len(persisted_after_duplicate.thread) == 4
    assert provider.sent == []

    dashboard_conversations = client.get("/api/conversations").json()
    [dashboard_conversation] = [
        item for item in dashboard_conversations if item["id"] == conversation.id
    ]
    assert dashboard_conversation["handoff"]["reason_code"] == "individual_pricing"
    assert dashboard_conversation["handoff"]["business_type"] == "salon"
    assert dashboard_conversation["handoff"]["request"] == price_text
    assert len(dashboard_conversation["thread"]) == 4
    inbox = client.get("/api/inbox?folder=needs_attention").json()
    assert any(item["id"] == price_id for item in inbox["messages"])
    sim_inbox_detail = client.get(f"/api/inbox/{sim_id}").json()
    assert sim_inbox_detail["analysis"]["handoff_summary"]["reason_code"] == "sim_requirement"
    price_inbox_detail = client.get(f"/api/inbox/{price_id}").json()
    assert price_inbox_detail["analysis"]["handoff_summary"]["business_type"] == "salon"
    outbox = client.get("/api/outbox").json()
    assert [item["id"] for item in outbox["pending"]] == [price_outbox_id]
    operator = client.get("/api/operator/controls").json()
    assert operator["controls"]["auto_processing_enabled"] is False
    assert operator["controls"]["auto_reply_enabled"] is False
    assert client.get("/api/operator/status").json()["pause_all"] is False
    activity = client.get("/api/activity").json()
    assert any(item["action_type"] == "sales_handoff_requested" for item in activity)

    approval = client.post(f"/api/outbox/{price_outbox_id}/approve")
    assert approval.status_code == 200
    assert approval.json()["success"]
    sender = make_sender(state, provider)
    await sender._run_native()
    assert (await state.get_outbox_item(price_outbox_id))["status"] == "sent"
    assert len(provider.sent) == 1
    assert provider.sent[0]["to"] == "owner@example.test"

    customer_reply = "What happens if I do not use all of the prepaid credit?"
    provider.inbound = [InboundMessage(
        provider_id="salon-credit-terms",
        from_email="owner@example.test",
        to_email="team@example.test",
        subject="Re: Question about virtual reception",
        body=customer_reply,
        message_id="<salon-credit-terms@example.test>",
        in_reply_to="<m1@x>",
        thread_ref="t1",
    )]
    assert await handler._run_native(safety_only=True) is True
    reply_id = await _inbox_row_id(state, "salon-credit-terms")
    calls_before_terms = len(brain.calls)
    reply_analysis = await analyze_inbox_message(state, reply_id, brain, config)
    assert reply_analysis["generation_status"] == "policy_handoff"
    assert reply_analysis["handoff_summary"]["reason_code"] == "special_terms"
    assert len(brain.calls) == calls_before_terms
    reply_message = await state.get_inbox_message(reply_id)
    [updated_conversation] = await state.get_conversations_by_status("needs_human")
    assert reply_message["conversation_id"] == updated_conversation.id
    assert reply_message["folder"] == "needs_attention"
    assert updated_conversation.thread[-1].content == customer_reply
    assert reply_analysis["draft_reply"] == ""
    assert await state.get_outbox(status="pending_review", kind="reply") == []
    assert len(provider.sent) == 1


@pytest.mark.asyncio
async def test_unmatched_pricing_message_keeps_identity_unknown_and_stays_in_inbox(client):
    state = StateManager(str(client.db_path))
    await state.init_db()
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="unmatched-price",
        from_email="unmatched@example.test",
        to_email="team@example.test",
        subject="Pricing question",
        body="Kolik by to celé stálo?",
        message_id="<unmatched-price@example.test>",
    )]
    handler = Handler(DraftOnlyBrain(), state, _config_instance(), Env())
    handler.provider = provider

    assert await handler._run_native(safety_only=True) is True
    message = await state.get_inbox_message(
        await _inbox_row_id(state, "unmatched-price")
    )
    summary = message["analysis"]["handoff_summary"]

    assert summary["customer_name"] == ""
    assert summary["company"] == ""
    assert summary["contact"] == "unmatched@example.test"
    assert summary["history_available"] is False
    assert await state.get_conversations_by_status("needs_human") == []
    assert provider.sent == []


@pytest.mark.asyncio
async def test_ai_failure_after_inbox_receipt_creates_no_reply(client):
    state = StateManager(str(client.db_path))
    await state.init_db()
    await state.add_prospect(Prospect(
        first_name="Taylor", last_name="Example", company="Example Salon",
        email="taylor@example.test", status="contacted",
    ))
    entry_id = await state.save_knowledge_entry(
        "", "Virtual receptionist basics", "service_question",
        "A virtual receptionist can answer incoming calls and common questions.",
        source_ref="Operator-reviewed isolated test fixture",
    )
    assert await state.review_knowledge_entry(
        entry_id, "approved", verification_status="operator_verified",
    )
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="provider-ai-failure",
        from_email="taylor@example.test",
        to_email="team@example.test",
        subject="Virtual reception",
        body="What does the virtual receptionist do?",
        message_id="<provider-ai-failure@example.test>",
    )]
    handler = Handler(DraftOnlyBrain(), state, _config_instance(), Env())
    handler.provider = provider
    assert await handler._run_native(safety_only=True) is True
    message_id = await _inbox_row_id(state, "provider-ai-failure")

    class FailedBrain:
        calls = 0

        async def think(self, *_args, **_kwargs):
            self.calls += 1
            raise OSError("deterministic test failure")

    brain = FailedBrain()
    result = await analyze_inbox_message(state, message_id, brain, _config_instance())

    assert brain.calls == 1
    assert result["generation_status"] == "error"
    assert result["draft_reply"] == ""
    assert result["review"]["decision"] == "REVIEW"
    assert await state.get_outbox(status="pending_review", kind="reply") == []
    assert provider.sent == []


@pytest.mark.asyncio
async def test_collaboration_models_and_roadmap_require_approved_knowledge(
    client, tmp_path,
):
    from rflow.knowledge_ingest import (
        STAGEABLE_SOURCE,
        preview_knowledge_sources,
        stage_knowledge_candidates,
    )
    from rflow.workspace_home import Home, use_home

    state = StateManager(str(client.db_path))
    await state.init_db()
    root = tmp_path / "workspace"
    source = root / STAGEABLE_SOURCE
    source.parent.mkdir(parents=True)
    source.write_text(
        "# Spolupráce\n\n"
        "Fiktivní služba umožňuje průběžnou spolupráci a předplacený kredit. "
        "Konkrétní částky a podmínky musí potvrdit operátor.\n\n"
        "# Kredit\n\n"
        "Předplacený kredit se čerpá na dohodnutou práci. Minimální částka, sazba, "
        "platnost ani vrácení nejsou potvrzeny.\n\n"
        "# Roadmapa\n\n"
        "Plánované směry zahrnují stabilizaci, integrace, automatizaci a úpravy "
        "na míru. Nejde o potvrzené funkce ani termíny.\n",
        encoding="utf-8",
    )
    with use_home(Home.for_root(root)):
        preview = preview_knowledge_sources(root)
        pricing_candidates = [
            item for item in preview["candidates"]
            if item["source_path"] == STAGEABLE_SOURCE
            and item["source_section"] in {"Spolupráce", "Kredit"}
        ]
        roadmap_candidates = [
            item for item in preview["candidates"]
            if item["source_path"] == STAGEABLE_SOURCE
            and item["source_section"] == "Roadmapa"
        ]
        assert len(pricing_candidates) == 2 and roadmap_candidates

        candidates = pricing_candidates + roadmap_candidates
        staged = await stage_knowledge_candidates(
            state, [item["candidate_id"] for item in candidates], root,
        )
        assert staged == {"staged": len(candidates), "already_present": 0}
        entries = await state.list_knowledge_entries()
        entry_ids = ["source-" + item["candidate_id"] for item in candidates]
        assert {entry["id"] for entry in entries} == set(entry_ids)
        assert all(
            entry["approved"] == 0
            and entry["review_status"] == "pending"
            and entry["verification_status"] == "unverified"
            for entry in entries
        )
        for entry_id in entry_ids:
            assert await state.review_knowledge_entry(
                entry_id, "approved", verification_status="operator_verified",
            )

        config = _config_instance()
        brain = DraftOnlyBrain()

        options_text = "Jaké jsou možnosti spolupráce?"
        options_id = await _store_question(state, "collaboration-options", options_text)
        options_draft = (
            "Podklady popisují průběžnou spolupráci podle dosavadního modelu a "
            "předplacený kredit, ze kterého se čerpá na dohodnuté služby nebo práci. "
            "Konkrétní částky a podmínky je potřeba potvrdit. Který způsob vám "
            "lépe vyhovuje?"
        )
        brain.use_draft(
            options_draft, "general_information",
            ["source-" + item["candidate_id"] for item in pricing_candidates],
        )
        options = await analyze_inbox_message(state, options_id, brain, config)
        assert options["review"]["decision"] == "PASS"
        assert options["draft_reply"] == options_draft
        assert not any(char.isdigit() for char in options["draft_reply"])
        assert "průběžnou spolupráci" in options["draft_reply"]
        assert "předplacený kredit" in options["draft_reply"]
        assert "Který způsob vám lépe vyhovuje?" in options["draft_reply"]
        assert options["source_ids"]
        options_outbox = await stage_inbox_reply(
            state, options_id, options["draft_reply"], category=options["category"],
        )
        assert (await state.get_outbox_item(options_outbox))["status"] == "pending_review"

        credit_question = "Můžu si předplatit kredit?"
        credit_id = await _store_question(state, "prepaid-credit", credit_question)
        credit_draft = (
            "Schválené podklady popisují předplacený kredit, ze kterého se čerpá "
            "na dohodnuté služby nebo práci. Konkrétní výši a podmínky musí potvrdit "
            "člověk."
        )
        calls_before_credit = len(brain.calls)
        brain.use_draft(
            credit_draft, "general_information",
            ["source-" + item["candidate_id"] for item in pricing_candidates],
        )
        credit = await analyze_inbox_message(state, credit_id, brain, config)
        assert credit["generation_status"] == "ok"
        assert credit["review"]["decision"] == "PASS"
        assert "předplacený kredit" in credit["draft_reply"]
        assert "výši" in credit["draft_reply"]
        assert not any(char.isdigit() for char in credit["draft_reply"])
        assert len(brain.calls) == calls_before_credit + 2

        terms_text = "Co když nevyčerpám celý kredit?"
        terms_id = await _store_question(state, "unused-credit", terms_text)
        calls_before_terms = len(brain.calls)
        terms = await analyze_inbox_message(state, terms_id, brain, config)
        assert terms["generation_status"] == "policy_handoff"
        assert terms["handoff_summary"]["reason_code"] == "special_terms"
        assert terms["handoff_summary"]["credit_conditions_requested"] == [terms_text]
        assert not any(char.isdigit() for char in terms["draft_reply"])
        assert len(brain.calls) == calls_before_terms
        terms_outbox = await stage_inbox_reply(
            state, terms_id, terms["draft_reply"], category=terms["category"],
        )
        assert (await state.get_outbox_item(terms_outbox))["status"] == "pending_review"

        roadmap_text = "Jaké další funkce plánujete?"
        roadmap_id = await _store_question(state, "roadmap-question", roadmap_text)
        roadmap_draft = (
            "Roadmapa popisuje plánované směry, například stabilizaci, integrace, "
            "automatizaci a individuální řešení. Nejde o potvrzené dostupné funkce "
            "ani závazné termíny; konkrétní požadavek musí člověk posoudit."
        )
        brain.use_draft(
            roadmap_draft, "general_information",
            ["source-" + item["candidate_id"] for item in roadmap_candidates],
        )
        roadmap = await analyze_inbox_message(state, roadmap_id, brain, config)
        assert roadmap["review"]["decision"] == "PASS"
        assert roadmap["draft_reply"] == roadmap_draft
        assert "plánované směry" in roadmap["draft_reply"]
        assert "potvrzené dostupné funkce" in roadmap["draft_reply"]
        assert "závazné termíny" in roadmap["draft_reply"]
        assert roadmap["source_ids"]
        assert await state.get_outbox(status="pending_review", kind="reply")
