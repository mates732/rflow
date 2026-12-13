import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from rflow import dashboard
from rflow.dashboard_auth import load_or_create_token
from rflow.integrations.mail_provider import InboundMessage
from rflow.models.company import Company
from rflow.models.conversation import Conversation
from rflow.models.prospect import Prospect
from rflow.operator_center import (
    analyze_inbox_message,
    automation_allowed,
    automation_status,
    controls,
    policy_revision,
    set_automation,
    set_global_pause,
    set_scope_pause,
    stage_inbox_reply,
    sync_provider,
    update_controls,
)
from rflow.state import StateManager


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "operator.db"))
    await manager.init_db()
    return manager


class MockProvider:
    def __init__(self, inbound):
        self.inbound = inbound
        self.acknowledged = []
        self.confirmed = False

    async def get_replies(self):
        return self.inbound

    async def acknowledge_reply(self, provider_id):
        self.acknowledged.append(provider_id)

    def confirm_read(self):
        self.confirmed = True


class FakeImapProvider(MockProvider):
    def __init__(self, inbound, uidvalidity="7"):
        super().__init__(inbound)
        self.last_uidvalidity = uidvalidity
        self.uidvalidity = uidvalidity
        self.checkpoint = None

    def set_sync_checkpoint(self, checkpoint):
        self.checkpoint = checkpoint

    async def get_replies(self):
        last_uid = 0
        if self.checkpoint and self.checkpoint["uidvalidity"] == self.uidvalidity:
            last_uid = int(self.checkpoint["last_uid"])
        return [
            item for item in self.inbound
            if item.uidvalidity == self.uidvalidity and int(item.uid) > last_uid
        ]


@pytest.mark.asyncio
async def test_default_controls_are_off_and_automatic_replies_need_processing(state):
    current = await controls(state)
    assert current["auto_processing_enabled"] is False
    assert current["auto_reply_enabled"] is False

    with pytest.raises(ValueError, match="require automatic processing"):
        await update_controls(state, {"auto_reply_enabled": True})

    enabled = await update_controls(state, {
        "auto_processing_enabled": True,
        "allowed_categories": ["new_lead"],
        "auto_reply_enabled": True,
    })
    assert enabled["auto_reply_enabled"] is True
    assert "complaint" in enabled["approval_categories"]

    with pytest.raises(ValueError, match="sensitive categories"):
        await update_controls(state, {"approval_categories": []})


@pytest.mark.asyncio
async def test_global_pause_persists_and_preserves_independent_automation_permissions(state):
    await set_automation(state, "lead_discovery", False)
    await set_global_pause(state, True)
    assert not await automation_allowed(state, "lead_discovery")
    assert not await automation_allowed(state, "outbound_email_sending")

    restarted = StateManager(state.db_path)
    await restarted.init_db()
    status = await automation_status(restarted)
    assert status["pause_all"] is True
    assert status["automations"]["lead_discovery"]["enabled"] is False
    assert status["automations"]["lead_discovery"]["effective"] is False

    await set_global_pause(restarted, False)
    status = await automation_status(restarted)
    assert status["pause_all"] is False
    assert status["automations"]["lead_discovery"]["enabled"] is False
    assert status["automations"]["lead_discovery"]["effective"] is False
    assert status["automations"]["follow_up_automation"]["enabled"] is False


@pytest.mark.asyncio
async def test_automation_switches_are_independent(state):
    await set_automation(state, "lead_discovery", False)
    await set_automation(state, "website_profiling", True)
    status = await automation_status(state)
    assert status["automations"]["lead_discovery"]["enabled"] is False
    assert status["automations"]["website_profiling"]["enabled"] is True
    assert status["automations"]["outbound_email_sending"]["enabled"] is True
    assert status["automations"]["project_file_access"]["enabled"] is False


@pytest.mark.asyncio
async def test_policy_revision_is_stable_and_tracks_operator_changes(state):
    initial = await policy_revision(state)
    assert await policy_revision(state) == initial
    await update_controls(state, {"tone": "Brief and clear"})
    assert await policy_revision(state) != initial


@pytest.mark.asyncio
async def test_company_and_contact_pauses_block_conversation_claims(state):
    company_id = await state.add_company(Company(
        name="Example Company", domain="example.test",
    ))
    prospect_id = await state.add_prospect(Prospect(
        first_name="Alex", email="alex@example.test", company_id=company_id,
    ))
    conversation_id = await state.add_conversation(Conversation(
        id="", prospect_id=prospect_id, status="open",
    ))

    await set_scope_pause(
        state, "company", company_id, True, reason="operator review",
    )
    assert not await state.claim_conversation_automation(conversation_id, "message-1")
    await set_scope_pause(state, "company", company_id, False)
    await set_scope_pause(
        state, "contact", prospect_id, True, reason="contact requested a pause",
    )
    assert not await state.claim_conversation_automation(conversation_id, "message-1")
    await set_scope_pause(state, "contact", prospect_id, False)
    assert await state.claim_conversation_automation(conversation_id, "message-1")


@pytest.mark.asyncio
async def test_sync_persists_deduplicates_and_processes_before_ack(state):
    provider = MockProvider([InboundMessage(
        provider_id="provider-msg-1", from_email="lead@example.com",
        to_email="team@example.com",
        subject="Question", body="Can you tell me more?",
        has_attachments=True,
    )])
    processed = []

    async def on_message(message, message_id):
        processed.append((message.provider_id, message_id))

    first = await sync_provider(state, provider, "mailbox-1", on_message=on_message)
    second = await sync_provider(state, provider, "mailbox-1", on_message=on_message)

    assert first["received"] == 1
    assert second["received"] == 0
    assert len(processed) == 1
    assert provider.acknowledged == ["provider-msg-1", "provider-msg-1"]
    assert provider.confirmed
    saved = await state.get_inbox_message(first["message_ids"][0])
    assert saved["processed"] == 1
    assert saved["from_email"] == "lead@example.com"
    assert saved["to_email"] == "team@example.com"
    assert saved["folder"] == "inbox"
    assert (await state.list_inbox_messages())[0]["id"] == first["message_ids"][0]
    assert saved["attachment_status"] == "detected_not_stored"
    assert "original mailbox" in saved["attachment_notice"]


@pytest.mark.asyncio
async def test_message_id_dedup_requires_matching_payload(state):
    original = InboundMessage(
        provider_id="redelivery-1", from_email="lead@example.test",
        to_email="team@example.test", subject="Question", body="Same content",
        message_id="<Stable-ID@example.test>",
    )
    provider = MockProvider([original])

    async def on_message(*_):
        return None

    first = await sync_provider(state, provider, "mailbox-1", on_message=on_message)
    provider.inbound = [InboundMessage(
        provider_id="redelivery-2", from_email="lead@example.test",
        to_email="team@example.test", subject="Question", body="Same content",
        message_id="stable-id@EXAMPLE.TEST",
    )]
    duplicate = await sync_provider(state, provider, "mailbox-1", on_message=on_message)
    assert first["received"] == 1
    assert duplicate["received"] == 0

    provider.inbound = [InboundMessage(
        provider_id="conflicting-id", from_email="lead@example.test",
        to_email="team@example.test", subject="Question", body="Different content",
        message_id="<stable-id@example.test>",
    )]
    conflict = await sync_provider(state, provider, "mailbox-1", on_message=on_message)
    assert conflict["received"] == 1
    assert len(await state.list_inbox_messages(limit=10)) == 2


@pytest.mark.asyncio
async def test_imap_sync_checkpoint_survives_restart_and_resets_on_uidvalidity_change(
    state,
):
    message = InboundMessage(
        provider_id="imap:INBOX:7:41", from_email="lead@example.test",
        message_id="<first@example.test>", body="First",
        uidvalidity="7", uid="41",
    )
    provider = FakeImapProvider([message])
    on_message = lambda *_: asyncio.sleep(0)

    first = await sync_provider(state, provider, "mailbox-imap", on_message=on_message)
    repeated = await sync_provider(state, provider, "mailbox-imap", on_message=on_message)
    assert first["received"] == 1
    assert repeated["received"] == 0
    checkpoint = await state.get_imap_sync_state("mailbox-imap")
    assert (checkpoint["uidvalidity"], checkpoint["last_uid"]) == ("7", "41")

    restarted = StateManager(state.db_path)
    await restarted.init_db()
    later = InboundMessage(
        provider_id="imap:INBOX:7:42", from_email="lead@example.test",
        message_id="<second@example.test>", body="Second",
        uidvalidity="7", uid="42",
    )
    provider.inbound = [message, later]
    after_restart = await sync_provider(
        restarted, provider, "mailbox-imap", on_message=on_message,
    )
    assert after_restart["received"] == 1
    assert (await restarted.get_imap_sync_state("mailbox-imap"))["last_uid"] == "42"

    changed_validity = InboundMessage(
        provider_id="imap:INBOX:8:41", from_email="lead@example.test",
        message_id="<new-validity@example.test>", body="New mailbox epoch",
        uidvalidity="8", uid="41",
    )
    provider.uidvalidity = "8"
    provider.last_uidvalidity = "8"
    provider.inbound = [changed_validity]
    after_reset = await sync_provider(
        restarted, provider, "mailbox-imap", on_message=on_message,
    )
    assert after_reset["received"] == 1
    checkpoint = await restarted.get_imap_sync_state("mailbox-imap")
    assert checkpoint["uidvalidity"] == "8"
    assert checkpoint["last_uid"] == "41"
    assert len(await restarted.list_inbox_messages()) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("brain_failure", [False, True])
async def test_sync_retries_failed_safety_processing_without_acknowledging(state, brain_failure):
    from rflow.brain import BrainUnavailable

    provider = MockProvider([InboundMessage(
        provider_id="provider-msg-2", from_email="lead@example.com",
        subject="Question", body="Can you tell me more?",
    )])

    async def fail(message, message_id):
        error = BrainUnavailable if brain_failure else RuntimeError
        raise error("local processing failed")

    first = await sync_provider(state, provider, "mailbox-1", on_message=fail)
    assert first["status"] == "failed"
    assert provider.acknowledged == []
    saved = await state.get_inbox_message(first["message_ids"][0])
    assert saved["processed"] == 0
    assert "local processing failed" in saved["process_error"]

    retried = []

    async def succeed(message, message_id):
        retried.append(message_id)

    second = await sync_provider(state, provider, "mailbox-1", on_message=succeed)
    assert second["status"] == "completed"
    assert retried == [first["message_ids"][0]]
    assert provider.acknowledged == ["provider-msg-2"]


@pytest.mark.asyncio
async def test_sync_retries_ledger_reply_failure_before_acknowledging(state, tmp_path, monkeypatch):
    from rflow.imap_reply import ReplyProcessor
    from rflow.outreach_ledger import OutreachLedger

    ledger = OutreachLedger(str(tmp_path / "reply-ledger.sqlite"))
    reservation = ledger.reserve_first_email("contact@example.test")
    provider = MockProvider([InboundMessage(
        provider_id="provider-reply", message_id="<reply@example.test>",
        from_email="contact@example.test", subject="Re: Fixture", body="Reply",
    )])
    record = ledger.record_reply
    monkeypatch.setattr(ledger, "record_reply", lambda **kwargs: False)

    async def on_message(message, _message_id):
        ReplyProcessor(ledger).process_reply(
            imap_message_id=message.message_id, in_reply_to="", references="",
            sender_header=message.from_email, subject=message.subject, body=message.body,
        )

    first = await sync_provider(state, provider, "mailbox-1", on_message=on_message)
    assert first["status"] == "failed"
    assert provider.acknowledged == []
    assert (await state.get_inbox_message(first["message_ids"][0]))["processed"] == 0
    monkeypatch.setattr(ledger, "record_reply", record)
    second = await sync_provider(state, provider, "mailbox-1", on_message=on_message)
    assert second["status"] == "completed"
    assert provider.acknowledged == ["provider-reply"]
    assert ledger.find_contact_by_email("contact@example.test").current_status == "replied"
    with ledger._connect() as conn:
        assert conn.execute(
            "SELECT count(*) FROM outreach_events WHERE contact_id=? AND event_type='reply_received'",
            (reservation.contact_id,),
        ).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_dashboard_sync_matches_outreach_reply_and_does_not_treat_bounce_as_reply(
    state, monkeypatch,
):
    from rflow.outreach_ledger import OutreachLedger

    ledger = OutreachLedger(state.db_path)
    replied = ledger.reserve_first_email("reply@example.test")
    bounced = ledger.reserve_first_email("bounce@example.test")
    assert ledger.mark_sent(replied.message_id, provider_message_id="<outgoing@example.test>")
    with ledger._connect() as conn:
        followup_id = conn.execute(
            "SELECT id FROM outreach_followups WHERE contact_id=?", (replied.contact_id,),
        ).fetchone()[0]
    assert ledger.claim_followup(followup_id, "fixture-worker")
    assert ledger.mark_followup_processed(
        followup_id, "fixture-draft", "fixture-worker", ("Fixture", "Fictional draft."),
    )
    with ledger._connect() as conn:
        conn.execute(
            """INSERT INTO outreach_followups (id, contact_id, message_id, due_at, status)
               VALUES (?, ?, ?, ?, 'scheduled')""",
            ("scheduled-fixture", replied.contact_id, replied.message_id, "2020-01-01"),
        )
        conn.commit()
    assert await state.add_outbox_item(
        item_id="fixture-draft", prospect_id=replied.contact_id,
        to_email="reply@example.test", subject="Fixture", body="Fictional draft.",
        send_at="", kind="followup",
    ) == "fixture-draft"
    provider = MockProvider([
        InboundMessage(
            provider_id="reply-provider", message_id="<reply@example.test>",
            in_reply_to="outgoing@example.test", from_email="reply@example.test",
            subject="Re: Fixture", body="Reply",
        ),
        InboundMessage(
            provider_id="bounce-provider", message_id="<bounce@example.test>",
            from_email="bounce@example.test", body="Bounce", is_bounce=True,
        ),
    ])
    inboxes = SimpleNamespace(readers=lambda: [SimpleNamespace(id="fixture", provider=provider)])
    monkeypatch.setattr(dashboard, "_state", lambda: state)
    monkeypatch.setattr(dashboard, "_database_locator", lambda: state.db_path)
    monkeypatch.setattr("rflow.mailboxes.load_inboxes", AsyncMock(return_value=inboxes))
    monkeypatch.setattr("rflow.integrations.mail_provider.get_mail_provider", lambda *_: provider)
    monkeypatch.setattr("rflow.config.load_config", lambda *_: SimpleNamespace())
    monkeypatch.setattr("rflow.config.load_env", lambda: SimpleNamespace())
    monkeypatch.setattr(
        "rflow.agents.handler.Handler",
        lambda *_: SimpleNamespace(_process_inbox_safety=AsyncMock()),
    )

    cancel_drafts = state.cancel_replied_followup_drafts
    monkeypatch.setattr(
        state, "cancel_replied_followup_drafts",
        AsyncMock(side_effect=RuntimeError("simulated outbox failure")),
    )
    failed = await dashboard.sync_inbox_api(safety_only=True)
    assert not failed["success"]
    assert provider.acknowledged == []
    assert (await state.get_outbox_item("fixture-draft"))["status"] == "pending_review"
    monkeypatch.setattr(state, "cancel_replied_followup_drafts", cancel_drafts)

    result = await dashboard.sync_inbox_api(safety_only=True)
    assert result["success"]
    assert provider.acknowledged == ["reply-provider", "bounce-provider"]
    assert ledger.find_contact_by_email("reply@example.test").current_status == "replied"
    assert ledger.find_contact_by_email("bounce@example.test").current_status == "reserved"
    assert (await state.get_outbox_item("fixture-draft"))["status"] == "cancelled"
    with ledger._connect() as conn:
        assert conn.execute(
            "SELECT status FROM outreach_followups WHERE id=?",
            ("scheduled-fixture",),
        ).fetchone()[0] == "cancelled"
        assert conn.execute(
            "SELECT count(*) FROM outreach_events WHERE contact_id=? AND event_type='reply_received'",
            (bounced.contact_id,),
        ).fetchone()[0] == 0


@pytest.mark.asyncio
async def test_sync_stops_after_three_safety_processing_attempts(state):
    provider = MockProvider([InboundMessage(
        provider_id="provider-msg-3", from_email="lead@example.com",
        subject="Question", body="Can you tell me more?",
    )])
    attempts = 0

    async def fail(message, message_id):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("local processing failed")

    for _ in range(4):
        report = await sync_provider(state, provider, "mailbox-1", on_message=fail)
        assert report["status"] == "failed"
    saved = await state.get_inbox_message(report["message_ids"][0])
    assert attempts == 3
    assert saved["processed"] == 0
    assert saved["process_attempts"] == 3
    assert saved["folder"] == "needs_attention"
    assert provider.acknowledged == []


class MockBrain:
    def __init__(self, response):
        self.responses = list(response) if isinstance(response, list) else [response]
        self.generation = None
        self.prompt = ""
        self.prompts = []
        self.tasks = []

    async def think(self, prompt, **kwargs):
        self.prompt = prompt
        self.prompts.append(prompt)
        task = kwargs.get("task", "")
        self.tasks.append(task)
        if self.responses:
            response = self.responses.pop(0)
            if task == "operator_response_generation":
                self.generation = response
            return response if isinstance(response, str) else json.dumps(response)
        if task == "operator_response_review" and isinstance(self.generation, dict):
            return json.dumps({
                "decision": "PASS", "confidence": 0.99,
                "checks": {
                    "factual_accuracy": "pass", "relevance": "pass",
                    "language": "pass", "completeness": "pass",
                    "security": "pass", "policy_compliance": "pass",
                    "customer_intent": "pass",
                },
                "issues": [], "required_changes": [],
                "reasoning_summary": "The candidate is supported and safe.",
                "approved_response": self.generation.get("draft_reply", ""),
            })
        return ""


@pytest.mark.asyncio
async def test_claude_uses_approved_knowledge_and_stages_only_for_review(state):
    entry_id = await state.save_knowledge_entry(
        "", "Service hours", "service_question",
        "Our fictional service is available Monday through Friday.",
        source_ref="Operator-confirmed test fixture",
    )
    assert await state.review_knowledge_entry(
        entry_id, "approved", verification_status="operator_verified",
    )
    message_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "msg-1",
        "from_email": "lead@example.com", "subject": "Hours",
        "body": "What are your service hours?",
    })
    brain = MockBrain({
        "category": "service_question", "confidence": 0.99,
        "summary": "Asks about service hours.", "escalation_reason": "",
        "draft_reply": "Our service is available weekdays.",
        "source_ids": [entry_id],
    })

    analysis = await analyze_inbox_message(state, message_id, brain, object())
    assert analysis["draft_reply"]
    assert analysis["source_ids"] == [entry_id]
    assert analysis["source_refs"] == {entry_id: "Operator-confirmed test fixture"}
    assert "Source: Operator-confirmed test fixture" in brain.prompts[0]
    assert "Incoming email" in brain.prompts[0]
    assert brain.tasks == ["operator_response_generation", "operator_response_review"]

    outbox_id = await stage_inbox_reply(
        state, message_id, analysis["draft_reply"], category=analysis["category"])
    item = await state.get_outbox_item(outbox_id)
    assert item["status"] == "pending_review"
    assert item["kind"] == "reply"


@pytest.mark.asyncio
async def test_claude_does_not_receive_quoted_email_text(state):
    entry_id = await state.save_knowledge_entry(
        "", "Service hours", "service_question",
        "Our fictional service is available Monday through Friday.",
        source_ref="Operator-confirmed test fixture",
    )
    assert await state.review_knowledge_entry(
        entry_id, "approved", verification_status="operator_verified",
    )
    message_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "msg-quoted",
        "from_email": "lead@example.com", "subject": "Hours",
        "body": ("What are your service hours?\n\n"
                 "On Tuesday the sender wrote:\n> FORWARDED_PRIVATE_CONTEXT"),
    })
    brain = MockBrain({
        "category": "service_question", "confidence": 0.99,
        "summary": "Asks about service hours.", "escalation_reason": "",
        "draft_reply": "Our service is available weekdays.",
        "source_ids": [entry_id],
    })

    await analyze_inbox_message(state, message_id, brain, object())

    assert all("FORWARDED_PRIVATE_CONTEXT" not in prompt for prompt in brain.prompts)


@pytest.mark.asyncio
async def test_claude_escalates_without_relevant_approved_knowledge(state):
    message_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "msg-2",
        "from_email": "lead@example.com", "subject": "Question",
        "body": "Could you send me your contract?",
    })
    brain = MockBrain({})
    result = await analyze_inbox_message(state, message_id, brain, object())
    assert result["category"] == "unknown"
    assert result["draft_reply"] == ""
    assert result["escalation_reason"]
    assert brain.prompt == ""


@pytest.mark.asyncio
async def test_unknown_answer_with_relevant_entry_hands_off_without_customer_draft(state):
    entry_id = await state.save_knowledge_entry(
        "", "Service hours", "service_question",
        "Our fictional service is available Monday through Friday.",
        source_ref="Operator-confirmed test fixture",
    )
    assert await state.review_knowledge_entry(
        entry_id, "approved", verification_status="operator_verified",
    )
    message_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "msg-unknown",
        "from_email": "lead@example.com", "subject": "Holiday hours",
        "body": "What are your service hours on public holidays?",
    })
    brain = MockBrain({
        "category": "unknown", "confidence": 0.99,
        "summary": "Holiday hours are not documented.",
        "escalation_reason": "No approved holiday-hours information.",
        "draft_reply": "We are open on public holidays.",
        "source_ids": [entry_id],
    })

    result = await analyze_inbox_message(state, message_id, brain, object())

    assert result["category"] == "unknown"
    assert result["draft_reply"] == ""
    assert result["escalation_reason"]
    assert result["review"]["decision"] == "REVIEW"
    assert (await state.get_inbox_message(message_id))["folder"] == "needs_attention"


@pytest.mark.asyncio
async def test_sensitive_category_is_never_an_automatic_reply(state):
    entry_id = await state.save_knowledge_entry(
        "", "Pricing policy", "pricing",
        "Pricing depends on the customer's needs and requires a human quote.",
        source_ref="Operator-confirmed test fixture",
    )
    assert await state.review_knowledge_entry(
        entry_id, "approved", verification_status="operator_verified",
    )
    await update_controls(state, {
        "auto_processing_enabled": True,
        "allowed_categories": ["pricing"],
    })
    message_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "msg-3",
        "from_email": "lead@example.com", "subject": "Price",
        "body": "What is the price?",
    })
    brain = MockBrain({
        "category": "pricing", "confidence": 0.99,
        "summary": "Asks about pricing.", "escalation_reason": "",
        "draft_reply": "Pricing varies.", "source_ids": [entry_id],
    })

    result = await analyze_inbox_message(
        state, message_id, brain, object(), automatic=True)
    assert result["generation_status"] == "policy_handoff"
    assert result["category"] == "pricing"
    assert result["draft_reply"] == ""
    assert result["escalation_reason"]
    assert brain.tasks == []
    assert result["handoff_summary"]["reason_code"] == "individual_pricing"


@pytest.mark.asyncio
async def test_sim_request_is_handed_off_without_an_ai_call(state):
    message_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "msg-sim",
        "from_email": "lead@example.com", "subject": "SIM setup",
        "body": "Could you connect my SIM card to the assistant?",
    })
    brain = MockBrain(TimeoutError("unexpected AI call"))

    result = await analyze_inbox_message(state, message_id, brain, object())

    assert brain.tasks == []
    assert result["generation_status"] == "policy_handoff"
    assert result["handoff_summary"]["sim_connection_requested"] is True
    assert result["handoff_summary"]["sim_purchase_requested"] is False
    assert "nothing is confirmed as available" in result["draft_reply"]
    saved = await state.get_inbox_message(message_id)
    assert saved["folder"] == "needs_attention"


def test_operator_and_knowledge_dashboard_routes(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(dashboard, "DB_PATH", data_dir / "rflow.db")
    token_path = data_dir / "dashboard-token"
    token = load_or_create_token(token_path)
    dashboard.token_store.configure(token_path)
    project_root = tmp_path / "project"
    (project_root / "docs").mkdir(parents=True)
    (project_root / "docs" / "guide.md").write_text(
        "Project access is read only and reports source lines.", encoding="utf-8")
    from rflow import project_files
    monkeypatch.setattr(project_files, "project_root", lambda: project_root)
    from types import SimpleNamespace
    monkeypatch.setattr(
        "rflow.config.load_config",
        lambda *_args, **_kwargs: SimpleNamespace(
            channels=SimpleNamespace(email=SimpleNamespace(
                provider="gmail", enabled=True, require_approval=True,
            )),
            brain=SimpleNamespace()),
    )
    client = TestClient(
        dashboard.app, base_url="http://127.0.0.1:5555",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        controls_response = client.get("/api/operator/controls")
        assert controls_response.status_code == 200
        assert controls_response.json()["controls"]["auto_reply_enabled"] is False
        assert controls_response.json()["reply_autonomy"]["mode"] == "manual_review"
        operator = client.get("/api/operator/status").json()
        assert operator["pause_all"] is False
        assert operator["automations"]["follow_up_automation"]["enabled"] is False
        assert operator["reply_autonomy"]["mode"] == "manual_review"
        assert operator["handoff_notification"] == {
            "status": "not_configured",
            "operator_name": "",
            "channel": "",
            "destination": "",
            "verified": False,
        }
        started = client.post("/api/operator/reply-mode", json={
            "mode": "first_five", "confirmation": "",
        })
        assert started.status_code == 200
        blocked_guard = client.post("/api/operator/reply-mode", json={
            "mode": "guarded_automation", "confirmation": "GUARDED AUTOMATION",
        })
        assert blocked_guard.status_code == 409
        assert client.get("/api/operator/status").json()["reply_autonomy"]["mode"] == "first_five"
        changed = client.post("/api/operator/automations", json={
            "name": "lead_discovery", "enabled": False,
        })
        assert changed.status_code == 200
        assert changed.json()["status"]["automations"]["lead_discovery"]["effective"] is False
        paused = client.post("/api/operator/automations", json={"action": "pause_all"})
        assert paused.status_code == 200 and paused.json()["status"]["pause_all"]
        restarted = StateManager(str(dashboard.DB_PATH))
        asyncio.run(restarted.init_db())
        assert asyncio.run(automation_status(restarted))["pause_all"] is True
        resumed = client.post("/api/operator/automations", json={"action": "resume"})
        assert resumed.status_code == 200 and not resumed.json()["status"]["pause_all"]
        assert not resumed.json()["status"]["automations"]["lead_discovery"]["enabled"]

        assert client.post("/api/project-files/index").status_code == 200
        matches = client.get("/api/project-files/search?q=source%20lines").json()["results"]
        assert matches[0]["path"] == "docs/guide.md"
        assert matches[0]["excerpts"][0]["line"] == 1
        read = client.get("/api/project-files/read?path=docs%2Fguide.md")
        assert read.status_code == 200 and "read only" in read.json()["content"]
        assert client.get("/api/project-files/read?path=..%2F.env").status_code == 400
        assert client.get("/api/inbox").status_code == 200
        denied_summary = client.post("/api/project-files/summarize", json={
            "question": "Project access source lines",
        })
        assert denied_summary.status_code == 403
        assert not client.get("/api/operator/controls").json()["permissions"]["read_project_files"]
        allowed = client.post("/api/operator/automations", json={
            "name": "project_file_access", "enabled": True,
        })
        assert allowed.status_code == 200
        assert allowed.json()["status"]["automations"]["project_file_access"]["enabled"]

        class SummaryBrain:
            async def think(self, *_args, **_kwargs):
                return "Project files are read-only [docs/guide.md:1]."

        monkeypatch.setattr("rflow.brain.Brain", lambda *_args: SummaryBrain())
        summary = client.post("/api/project-files/summarize", json={
            "question": "Project access source lines",
        })
        assert summary.status_code == 200
        assert summary.json()["sources"][0]["path"] == "docs/guide.md"

        manager = StateManager(str(dashboard.DB_PATH))

        async def seed_message():
            await manager.init_db()
            return await manager.store_inbox_message({
                "mailbox_id": "test-mailbox", "provider_id": "inbound-1",
                "from_email": "prospect@example.com", "subject": "Service question",
                "body": "Could you tell me more about your service?",
                "to_email": "team@example.com",
                "message_id": "<inbound-1@example.com>",
            })

        message_id, _ = asyncio.run(seed_message())
        listed = client.get("/api/inbox").json()
        assert listed["messages"][0]["id"] == message_id
        assert listed["messages"][0]["to_email"] == "team@example.com"
        detail = client.get(f"/api/inbox/{message_id}")
        assert detail.status_code == 200
        assert detail.json()["body"] == "Could you tell me more about your service?"
        assert detail.json()["to_email"] == "team@example.com"
        for _ in range(3):
            awaitable = manager.set_inbox_message_processed(
                message_id, error="mock processing error")
            assert asyncio.run(awaitable)
        retried = client.post(f"/api/inbox/{message_id}/retry")
        assert retried.status_code == 200 and retried.json()["success"]
        reset = asyncio.run(manager.get_inbox_message(message_id))
        assert reset["process_attempts"] == 0 and not reset["process_error"]

        queued = client.post(f"/api/inbox/{message_id}/reply", json={
            "body": "Thanks for asking. Here is a fictional reply.",
        })
        assert queued.status_code == 200
        outbox = asyncio.run(manager.get_outbox_item(queued.json()["outbox_id"]))
        assert outbox["status"] == "pending_review"
        assert outbox["to_email"] == "prospect@example.com"

        updated = client.post("/api/operator/controls", json={"tone": "clear and warm"})
        assert updated.status_code == 200
        assert updated.json()["controls"]["tone"] == "clear and warm"

        saved = client.post("/api/knowledge", json={
            "title": "Support hours", "category": "service_question",
            "content": "The fictional support team is available on weekdays.",
            "source_ref": "Operator-confirmed test fixture",
        })
        assert saved.status_code == 200
        entry_id = saved.json()["id"]
        assert client.get("/api/knowledge").json()["entries"][0]["approved"] == 0
        missing_reviewer = client.post(f"/api/knowledge/{entry_id}/review", json={
            "decision": "approve", "reviewed_by": "",
            "verified": True, "note": "",
        })
        assert missing_reviewer.status_code == 400
        unverified = client.post(f"/api/knowledge/{entry_id}/review", json={
            "decision": "approve", "reviewed_by": "Reviewer Example",
            "verified": False, "note": "",
        })
        assert unverified.status_code == 400
        assert client.post(f"/api/knowledge/{entry_id}/review", json={
            "decision": "approve", "reviewed_by": "Reviewer Example",
            "verified": True, "note": "Checked the fictional source.",
        }).json()["success"]
        approved = client.get("/api/knowledge").json()["entries"][0]
        assert approved["approved"] == 1
        assert approved["review_status"] == "approved"
        assert approved["review_history"][-1]["reviewed_by"] == "Reviewer Example"
        assert approved["review_history"][-1]["decision"] == "approved"
        assert approved["review_history"][-1]["content"] == (
            "The fictional support team is available on weekdays."
        )

        assert client.post(f"/api/knowledge/{entry_id}/review", json={
            "decision": "needs_revision", "reviewed_by": "Reviewer Example",
            "verified": False, "note": "Clarify the scope.",
        }).json()["success"]
        revised = client.get("/api/knowledge").json()["entries"][0]
        assert revised["approved"] == 0
        assert revised["review_status"] == "needs_revision"
        assert [item["decision"] for item in revised["review_history"]] == [
            "approved", "needs_revision",
        ]
        assert client.post(f"/api/knowledge/{entry_id}/review", json={
            "decision": "keep_pending", "reviewed_by": "Reviewer Example",
            "verified": False, "note": "",
        }).json()["success"]
        assert client.get("/api/knowledge").json()["entries"][0]["review_status"] == "pending"
        assert client.post(f"/api/knowledge/{entry_id}/review", json={
            "decision": "reject", "reviewed_by": "Reviewer Example",
            "verified": False, "note": "Not suitable for customer use.",
        }).json()["success"]
        rejected = client.get("/api/knowledge").json()["entries"][0]
        assert rejected["review_status"] == "rejected"
        assert rejected["approved"] == 0
        assert [item["decision"] for item in rejected["review_history"]] == [
            "approved", "needs_revision", "pending", "rejected",
        ]
        edited = client.post("/api/knowledge", json={
            "id": entry_id, "title": "Support hours", "category": "service_question",
            "content": "The fictional team answers on weekdays.",
            "source_ref": "Operator-confirmed test fixture",
        })
        assert edited.json()["success"]
        after_edit = client.get("/api/knowledge").json()["entries"][0]
        assert after_edit["review_status"] == "pending"
        assert after_edit["approved"] == 0
        assert after_edit["review_history"][-1]["decision"] == "edited"
        assert after_edit["review_history"][-1]["content"] == (
            "The fictional support team is available on weekdays."
        )
    finally:
        dashboard.token_store.configure(dashboard.TOKEN_FILE)


def test_knowledge_import_routes_keep_candidates_pending_and_fail_closed_when_stale(
    tmp_path, monkeypatch,
):
    from rflow import workspace_home
    from rflow.workspace_home import Home

    root = tmp_path / "workspace"
    source = root / "skills" / "communication_knowledge.local.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        "# Services\n\nThe fictional service supports scheduling.\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(dashboard, "DB_PATH", data_dir / "rflow.db")
    monkeypatch.setattr(workspace_home, "current_home", lambda: Home.for_root(root))
    token_path = data_dir / "dashboard-token"
    token = load_or_create_token(token_path)
    dashboard.token_store.configure(token_path)
    client = TestClient(
        dashboard.app, base_url="http://127.0.0.1:5555",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        preview = client.get("/api/knowledge/import-preview")
        assert preview.status_code == 200
        candidate = next(item for item in preview.json()["candidates"] if item["stageable"])
        staged = client.post("/api/knowledge/import", json={
            "candidate_ids": [candidate["candidate_id"]],
        })
        assert staged.status_code == 200
        assert staged.json() == {
            "success": True, "staged": 1, "already_present": 0,
        }
        repeated = client.post("/api/knowledge/import", json={
            "candidate_ids": [candidate["candidate_id"]],
        })
        assert repeated.json()["staged"] == 0
        entry = client.get("/api/knowledge").json()["entries"][0]
        assert entry["approved"] == 0 and entry["review_status"] == "pending"

        source.write_text(
            "# Services\n\nThe fictional service supports reminders.\n",
            encoding="utf-8",
        )
        stale = client.post(f"/api/knowledge/{entry['id']}/review", json={
            "decision": "approve", "reviewed_by": "Reviewer Example",
            "verified": True, "note": "Checked source.",
        })
        assert stale.status_code == 409
        assert client.get("/api/knowledge").json()["entries"][0]["approved"] == 0
    finally:
        dashboard.token_store.configure(dashboard.TOKEN_FILE)
