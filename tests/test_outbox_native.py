"""Tests for the native sending path: gate, outbox lifecycle, stage/drain,
stop-on-reply, bounces, and the kill switch."""

import json
import os
import tempfile
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio

from rflow.gate import pre_send_check
from rflow.integrations.mail_provider import (
    InboundMessage,
    MailProvider,
    SendResult,
    looks_like_bounce,
)
from rflow.models.campaign import Campaign, EmailStep
from rflow.models.prospect import Prospect
from rflow.state import StateManager


def _now_iso():
    return datetime.now(UTC).replace(tzinfo=None).isoformat()


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


class FakeProvider(MailProvider):
    name = "fake"

    def __init__(self):
        self.sent = []
        self.inbound = []
        self.fail_next = False

    def is_configured(self):
        return True

    async def send_email(self, to_email, subject, body, thread_ref="", in_reply_to="",
                          headers=None, **extra):
        if self.fail_next:
            self.fail_next = False
            return SendResult(ok=False, error="smtp boom")
        self.sent.append({"to": to_email, "subject": subject, "body": body,
                          "thread_ref": thread_ref, "in_reply_to": in_reply_to,
                          "headers": headers, "extra": extra})
        return SendResult(ok=True, message_id=f"<m{len(self.sent)}@x>", thread_ref="t1")

    async def get_replies(self, limit=50):
        return self.inbound

    async def test_connection(self):
        return True, "fake"


class Cfg:
    class persona:
        name = "rFlow"; email = "contact1@example.test"; company = "X"; role = "BD"; tone = "direct"

    class product:
        name = "P"; description = "d"; pricing = "$"; key_benefits = ["b"]
        objection_responses = {}

    class channels:
        class email:
            enabled = True
            provider = "smtp"
            max_daily_sends = 50
            max_hourly_sends = 60
            min_send_interval_minutes = 0
            send_to_risky = False
            require_approval = True
            max_bounce_rate = 0.05

        class linkedin:
            enabled = False

    class compliance:
        class czech_outreach:
            enabled = False
            bypass = False


class Env:
    instantly_api_key = ""


def _config_instance():
    def namespace(template):
        return SimpleNamespace(**deepcopy({
            key: value for key, value in vars(template).items()
            if not key.startswith("__")
        }))

    return SimpleNamespace(
        persona=namespace(Cfg.persona),
        product=namespace(Cfg.product),
        channels=SimpleNamespace(
            email=namespace(Cfg.channels.email),
            linkedin=namespace(Cfg.channels.linkedin),
        ),
        compliance=SimpleNamespace(
            czech_outreach=namespace(Cfg.compliance.czech_outreach),
        ),
    )


def make_sender(state, provider, require_approval=True):
    from rflow.agents.sender import Sender
    cfg = _config_instance()
    cfg.channels.email.require_approval = require_approval
    sender = Sender(brain=None, state=state, config=cfg, env=Env())
    sender.provider = provider  # override registry lookup
    sender.send_pacing = False  # no inter-send sleeps in tests
    return sender


class StubBrain:
    """Minimal brain: canned intent + reply text, no subprocess."""
    def __init__(self, intent="question", reply="Sure, happy to help."):
        self._intent = intent
        self._reply = reply

    def load_skills_for_agent(self, *_):
        return ""

    def load_prompt(self, *_a, **_k):
        return ""

    async def think(self, prompt, session_id=None, agent="", task=""):
        return self._intent if task == "classify_intent" or "category" in prompt.lower() else self._reply


def make_handler(state, provider, intent="question"):
    from rflow.agents.handler import Handler
    handler = Handler(brain=StubBrain(intent=intent), state=state,
                      config=_config_instance(), env=Env())
    handler.provider = provider
    return handler


@pytest.mark.asyncio
async def test_sales_handoff_acknowledgement_stays_pending_review_on_autopilot(state):
    await seed_prospect(state, email="lead@example.test", status="contacted")
    provider = FakeProvider()
    handler = make_handler(state, provider)
    handler.config.channels.email.require_approval = False

    await handler._process_reply(
        "lead@example.test", "What does it cost?", "handoff-reply-1",
        reply_meta={"mailbox_id": "mailbox-1"},
    )

    [item] = await state.get_outbox()
    assert item["status"] == "pending_review"
    assert item["approved_by"] == ""
    assert "unverified estimate" in item["body"]
    assert provider.sent == []


async def seed_prospect(state, email="contact2@example.test", status="new", estatus="verified"):
    pid = await state.add_prospect(Prospect(
        first_name="Jane", last_name="Doe", title="VP", company='Example Company 1',
        email=email, email_status=estatus, email_verified=(estatus == "verified"),
        status=status,
    ))
    # Universal Quality Gate: seeded prospects represent researched companies.
    prospect = await state.get_prospect(pid)
    await state.save_company_quality_gate_history(
        id=f"gate-{pid[:12]}", company_id=getattr(prospect, "company_id", "") or "",
        prospect_id=pid, decision="APPROVED", checked_at=_now_iso())
    return pid


async def seed_campaign(state, prospect_ids):
    campaign = Campaign(
        id="", name="test-campaign", channel="email",
        sequence=[
            EmailStep(step=1, subject="hi {{first_name}}", body="Body for {{company}}. Question?", delay_days=0),
            EmailStep(step=2, subject="follow", body="Another angle {{first_name}}.", delay_days=3),
        ],
        prospect_ids=prospect_ids, status="draft",
    )
    campaign.id = await state.add_campaign(campaign)
    return campaign


@pytest.mark.asyncio
async def test_inbound_reference_links_the_exact_sent_conversation(state):
    from rflow.integrations.mail_provider import InboundMessage
    from rflow.models.conversation import Conversation, Message

    prospect_id = await seed_prospect(state, email="reply@example.test", status="contacted")
    first = Conversation(
        id="", prospect_id=prospect_id, campaign_id="campaign-first",
        thread=[Message(sender="rflow", content="First sent message.")],
        status="open",
    )
    first.id = await state.add_conversation(first)
    second = Conversation(
        id="", prospect_id=prospect_id, campaign_id="campaign-second",
        thread=[Message(sender="rflow", content="Second sent message.")],
        status="open",
    )
    second.id = await state.add_conversation(second)
    sent_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email="reply@example.test",
        subject="First sent message", body="First sent message.",
        send_at=_now_iso(), status="sent", campaign_id="campaign-first",
        conversation_id=first.id, kind="reply", mailbox_id="mailbox-1",
    )
    await state.update_outbox_item(
        sent_id, status="sent", message_id="<first@example.test>",
        thread_ref="provider-thread",
    )
    inbound = InboundMessage(
        provider_id="inbound-stable", from_email="reply@example.test",
        subject="Re: First sent message", body="Could you explain the next step?",
        message_id="<inbound@example.test>", in_reply_to="<first@example.test>",
        thread_ref="provider-thread",
    )
    inbox_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": inbound.provider_id,
        "from_email": inbound.from_email, "subject": inbound.subject,
        "body": inbound.body, "message_id": inbound.message_id,
        "in_reply_to": inbound.in_reply_to, "thread_ref": inbound.thread_ref,
    })

    handler = make_handler(state, FakeProvider())
    await handler._process_inbox_safety(inbound, inbox_id, "mailbox-1")

    stored = await state.get_inbox_message(inbox_id)
    assert stored["prospect_id"] == prospect_id
    assert stored["conversation_id"] == first.id
    first_after = await state.get_conversation(first.id)
    second_after = await state.get_conversation(second.id)
    assert [item.content for item in first_after.thread][-1] == inbound.body
    assert len(second_after.thread) == 1


@pytest.mark.asyncio
async def test_unmatched_and_automated_inbound_messages_need_human_attention(state):
    from rflow.integrations.mail_provider import InboundMessage
    from rflow.models.conversation import Conversation, Message

    prospect_id = await seed_prospect(state, email="reply@example.test", status="contacted")
    conversations = []
    for campaign_id in ("campaign-first", "campaign-second"):
        conversation = Conversation(
            id="", prospect_id=prospect_id, campaign_id=campaign_id,
            thread=[Message(sender="rflow", content="A fictional sent message.")],
            status="open",
        )
        conversation.id = await state.add_conversation(conversation)
        conversations.append(conversation)

    inbound = InboundMessage(
        provider_id="unmatched-thread", from_email="reply@example.test",
        subject="Question", body="Could you explain the next step?",
        thread_ref="unknown-provider-thread",
    )
    inbox_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": inbound.provider_id,
        "from_email": inbound.from_email, "subject": inbound.subject,
        "body": inbound.body, "thread_ref": inbound.thread_ref,
    })
    handler = make_handler(state, FakeProvider())
    await handler._process_inbox_safety(inbound, inbox_id, "mailbox-1")

    stored = await state.get_inbox_message(inbox_id)
    assert stored["folder"] == "needs_attention"
    assert stored["conversation_id"] not in {item.id for item in conversations}
    assert (await state.get_conversation(stored["conversation_id"])).status == "needs_human"

    automated = InboundMessage(
        provider_id="automated-reply", from_email="reply@example.test",
        subject="Automatic response", body="I am away from the office.",
        headers={"x-autoreply": "yes"},
    )
    automated_id, _ = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": automated.provider_id,
        "from_email": automated.from_email, "subject": automated.subject,
        "body": automated.body, "headers": automated.headers,
    })
    await handler._process_inbox_safety(automated, automated_id, "mailbox-1")
    assert (await state.get_inbox_message(automated_id))["folder"] == "needs_attention"


# ── gate ──


def test_gate_blocks_bad_content():
    p = Prospect(first_name="J", last_name="D", title="VP",
                 email="contact2@example.test", email_status="verified")
    ok = pre_send_check("contact2@example.test", "hello", "Short and fine. Question?", p)
    assert ok.ok

    bad = pre_send_check("contact2@example.test", "hello", "Hi {{first_name}}, act now!", p)
    assert not bad.ok
    assert any("merge" in r for r in bad.reasons)
    assert any("banned" in r for r in bad.reasons)

    guess = Prospect(first_name="J", last_name="D", title="VP",
                     email="contact2@example.test", email_status="guess")
    blocked = pre_send_check("contact2@example.test", "hello", "Fine body.", guess)
    assert not blocked.ok

    # Replies to someone who emailed us are exempt from the status gate
    reply_ok = pre_send_check("contact2@example.test", "Re: hi", "Thanks!", guess, kind="reply")
    assert reply_ok.ok


def test_gate_link_and_html_limits():
    r = pre_send_check("contact3@example.test", "s", "See https://a.example and https://b.example")
    assert any("links" in x for x in r.reasons)
    r2 = pre_send_check("contact3@example.test", "s", "<div>hello</div>")
    assert any("HTML" in x for x in r2.reasons)


def test_bounce_detection():
    assert looks_like_bounce("mailer-daemon@example.test", "anything")
    assert looks_like_bounce("contact5@example.test", "Delivery Status Notification (Failure)")
    assert not looks_like_bounce("contact2@example.test", "Re: your note")


# ── staging ──


@pytest.mark.asyncio
async def test_stage_campaign_renders_and_respects_approval(state):
    from rflow.operator_center import set_automation

    await set_automation(state, "follow_up_automation", True)
    pid = await seed_prospect(state)
    campaign = await seed_campaign(state, [pid])
    sender = make_sender(state, FakeProvider(), require_approval=True)

    await sender._run_native()

    pending = await state.get_outbox(status="pending_review")
    assert len(pending) == 2  # both steps staged
    step1 = next(i for i in pending if i["step"] == 1)
    assert step1["subject"] == "hi Jane"
    assert 'Example Company 1' in step1["body"]
    # Nothing sent while awaiting approval
    assert sender.provider.sent == []

    # Idempotent: re-running stages nothing new
    campaign2 = await state.get_campaigns_by_status("active")
    assert campaign2[0].id == campaign.id
    await sender._run_native()
    assert len(await state.get_outbox(status="pending_review")) == 2


@pytest.mark.asyncio
async def test_pause_all_holds_existing_due_sends(state):
    from rflow.operator_center import set_global_pause

    pid = await seed_prospect(state, status="new")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test",
        subject="hello", body="A good email. Question?",
        send_at=_now_iso(), status="pending_review", campaign_id="c1", step=1,
    )
    assert item_id and await state.approve_outbox(item_id) == 1
    provider = FakeProvider()
    sender = make_sender(state, provider, require_approval=False)
    await set_global_pause(state, True)

    await sender._run_native()

    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["status"] == "approved"


@pytest.mark.asyncio
async def test_approved_status_without_content_authorization_waits_for_review(state):
    pid = await seed_prospect(state, status="queued")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test",
        subject="hello", body="A short, plain note. Question?",
        send_at=_now_iso(), status="approved", campaign_id="c1", step=1,
    )
    provider = FakeProvider()
    await make_sender(state, provider, require_approval=False)._drain_due()

    item = await state.get_outbox_item(item_id)
    assert provider.sent == []
    assert item["status"] == "pending_review"
    assert "approval" in item["error"]


@pytest.mark.asyncio
async def test_pause_all_survives_restart_and_holds_approved_send(state):
    from rflow.operator_center import set_global_pause

    pid = await seed_prospect(state, status="new")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test",
        subject="hello", body="A good email. Question?",
        send_at=_now_iso(), status="pending_review", campaign_id="c1", step=1,
    )
    assert item_id and await state.approve_outbox(item_id) == 1
    await set_global_pause(state, True)

    restarted = StateManager(state.db_path)
    await restarted.init_db()
    provider = FakeProvider()
    sender = make_sender(restarted, provider, require_approval=False)
    await sender._run_native()

    assert provider.sent == []
    assert (await restarted.get_outbox_item(item_id))["status"] == "approved"


@pytest.mark.asyncio
async def test_pause_all_during_send_claim_prevents_provider_call(state, monkeypatch):
    from rflow.operator_center import set_global_pause

    pid = await seed_prospect(state, status="new")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test",
        subject="hello", body="A good email. Question?",
        send_at=_now_iso(), status="pending_review", campaign_id="c1", step=1,
    )
    assert item_id and await state.approve_outbox(item_id) == 1
    provider = FakeProvider()
    sender = make_sender(state, provider, require_approval=False)
    claim = state.claim_outbox_item

    async def pause_after_claim(identifier):
        claimed = await claim(identifier)
        await set_global_pause(state, True)
        return claimed

    monkeypatch.setattr(state, "claim_outbox_item", pause_after_claim)

    await sender._drain_due()

    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "approved"
    assert "operator automation control changed" in item["error"]


@pytest.mark.asyncio
async def test_followups_default_off_when_staging_and_draining(state):
    from rflow.operator_center import set_automation

    await set_automation(state, "initial_cold_outreach", True)
    pid = await seed_prospect(state)
    campaign = await seed_campaign(state, [pid])
    provider = FakeProvider()
    sender = make_sender(state, provider, require_approval=False)

    await sender._stage_campaign_native(campaign)
    staged = await state.get_outbox(status="approved")
    assert [item["step"] for item in staged] == [1]

    followup_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test",
        subject="follow-up", body="A good follow-up.", send_at=_now_iso(),
        status="approved", campaign_id=campaign.id, step=2,
    )
    await sender._drain_due()

    assert [item["step"] for item in await state.get_outbox(status="sent")] == [1]
    assert (await state.get_outbox_item(followup_id))["status"] == "approved"


@pytest.mark.asyncio
async def test_stage_skips_unverified(state):
    pid = await seed_prospect(state, email="contact6@example.test", estatus="guess")
    await seed_campaign(state, [pid])
    sender = make_sender(state, FakeProvider())
    await sender._run_native()
    assert await state.get_outbox(status="pending_review") == []


# ── drain ──


@pytest.mark.asyncio
async def test_drain_sends_approved_due_items(state):
    from rflow.operator_center import set_automation

    await set_automation(state, "initial_cold_outreach", True)
    await set_automation(state, "follow_up_automation", True)
    pid = await seed_prospect(state)
    await seed_campaign(state, [pid])
    provider = FakeProvider()
    sender = make_sender(state, provider, require_approval=False)

    await sender._run_native()  # stage as approved + drain in one pass

    sent = await state.get_outbox(status="sent")
    assert len(sent) == 1                     # step 1 due now; step 2 in 3 days
    assert provider.sent[0]["to"] == "contact2@example.test"
    assert provider.sent[0]["subject"] == "hi Jane"
    prospect = await state.get_prospect(pid)
    assert prospect.status == "contacted"
    approved_left = await state.get_outbox(status="approved")
    assert len(approved_left) == 1 and approved_left[0]["step"] == 2


@pytest.mark.asyncio
async def test_drain_respects_kill_switch(state):
    pid = await seed_prospect(state)
    await seed_campaign(state, [pid])
    provider = FakeProvider()
    sender = make_sender(state, provider, require_approval=False)
    await state.set_setting("sending_paused", "test pause")

    await sender._run_native()
    assert provider.sent == []
    assert await state.get_outbox(status="sent") == []


@pytest.mark.asyncio
async def test_drain_gate_failure_holds_for_review(state):
    pid = await seed_prospect(state)
    await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test",
        subject="hello", body="Unrendered {{first_name}} tag",
        send_at=_now_iso(), status="approved", campaign_id="c1", step=1,
    )
    provider = FakeProvider()
    sender = make_sender(state, provider)
    await sender._drain_due()
    held = await state.get_outbox(status="pending_review")
    assert len(held) == 1
    assert "gate" in held[0]["error"]
    assert provider.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hourly_cap,min_interval,expected_error",
    [(1, 0, "hourly send cap"), (5, 30, "minimum send interval")],
)
async def test_rate_limit_releases_claimed_outbox_item(
    state, hourly_cap, min_interval, expected_error
):
    prior_pid = await seed_prospect(state, email="contact7@example.test")
    prior = await state.add_outbox_item(
        prospect_id=prior_pid, to_email="contact7@example.test",
        subject="hello", body="A good email. Question?",
        send_at=_now_iso(), status="pending_review", campaign_id="prior", step=1,
    )
    assert prior and await state.approve_outbox(prior) == 1
    await state.update_outbox_item(prior, status="sent", sent_at=_now_iso())

    pid = await seed_prospect(state, email="contact2@example.test")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test",
        subject="hello", body="A good email. Question?",
        send_at=_now_iso(), status="pending_review", campaign_id="c1", step=1,
    )
    assert item_id and await state.approve_outbox(item_id) == 1
    provider = FakeProvider()
    sender = make_sender(state, provider)
    sender.config.channels.email.max_hourly_sends = hourly_cap
    sender.config.channels.email.min_send_interval_minutes = min_interval

    await sender._drain_due()

    held = await state.get_outbox_item(item_id)
    assert held["status"] == "approved"
    assert expected_error in held["error"]
    assert provider.sent == []


@pytest.mark.asyncio
async def test_send_failure_recorded(state):
    pid = await seed_prospect(state)
    await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test",
        subject="hello", body="Fine body. Question?",
        send_at=_now_iso(), status="pending_review", campaign_id="c1", step=1,
    )
    [item] = await state.get_outbox(status="pending_review")
    assert await state.approve_outbox(item["id"]) == 1
    provider = FakeProvider()
    provider.fail_next = True
    sender = make_sender(state, provider)
    await sender._drain_due()
    failed = await state.get_outbox(status="failed")
    assert failed and "smtp boom" in failed[0]["error"]


# ── handler: stop-on-reply, bounces, kill switch ──


@pytest.mark.asyncio
async def test_reply_cancels_pending_outbox(state):
    pid = await seed_prospect(state, status="contacted")
    await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test", subject="s2",
        body="b", send_at=_now_iso(), status="approved", campaign_id="c1", step=2,
    )
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="in1", from_email="contact2@example.test",
        subject="Re: hi", body="unsubscribe please",
    )]
    handler = make_handler(state, provider)
    await handler._run_native()

    cancelled = await state.get_outbox(status="cancelled")
    assert len(cancelled) == 1
    prospect = await state.get_prospect(pid)
    assert prospect.status == "opted_out"   # opt-out keywords honored

    # Taking the list to another sequencer must not undo the handled opt-out.
    from rflow.export import collect_prospects
    assert await collect_prospects(state) == []


async def _logged(state, action_type):
    import aiosqlite
    async with aiosqlite.connect(state.db_path) as db, db.execute(
        "SELECT details_json FROM actions WHERE action_type = ?", (action_type,)
    ) as cursor:
        return [json.loads(r[0]) for r in await cursor.fetchall()]


@pytest.mark.asyncio
@pytest.mark.parametrize("body,intent,rule,matched", [
    ("Please remove me from your list.", "question", "phrase", "remove me"),
    ("No thanks, we're all set for now.", "question", "no_thanks", "no thanks"),
    ("STOP", "question", "only_words", "stop"),
    ("Please never write to this address again.", "unsubscribe", "phrase",
     "never write to this address"),
    ("תורידו אותי מהרשימה.", "question", "phrase", "תורידו אותי"),
    ("לא מעוניין, תודה.", "question", "no_thanks", "לא מעוניין, תודה"),
    ("הסר", "question", "only_words", "הסר"),
])
async def test_an_opt_out_records_why(state, body, intent, rule, matched):
    pid = await seed_prospect(state, status="contacted")
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="in4", from_email="contact2@example.test", subject="Re: hi", body=body,
    )]
    await make_handler(state, provider, intent=intent)._run_native()

    assert (await state.get_prospect(pid)).status == "opted_out"
    [d] = await _logged(state, "opt_out")
    assert d["prospect_id"] == pid
    assert d["rule"] == rule
    assert d["source"] == "inbound_reply"
    assert not {"prospect_email", "matched", "message", "why"} & d.keys()
    assert body not in json.dumps(d, ensure_ascii=False)
    [convo] = await state.get_conversations_by_status("closed")
    assert d["conversation_id"] == convo.id


class RefusingBrain(StubBrain):
    """Fails the test if anything asks the model about this reply."""
    async def think(self, *_a, **_k):
        raise AssertionError("no model call for someone who opted out")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    "Thanks, actually could you tell me more about pricing?",
    "I am out of the office until Monday.",
    "Not interested.",
])
async def test_reply_after_opt_out_keeps_them_opted_out(state, body):
    # An out-of-office or a later "thanks" used to set them to 'replied'
    # (or 'lost'), which put them back in the export, and a question got a
    # drafted answer in the Outbox.
    pid = await seed_prospect(state, status="opted_out")
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="in2", from_email="contact2@example.test", subject="Re: hi", body=body,
    )]
    handler = make_handler(state, provider)
    handler.brain = RefusingBrain()
    await handler._run_native()

    assert (await state.get_prospect(pid)).status == "opted_out"
    assert await state.get_outbox() == []
    from rflow.export import collect_prospects
    assert await collect_prospects(state) == []
    # Their message is still kept where a human can read it.
    convos = await state.get_conversations_by_status("closed")
    assert [c.prospect_id for c in convos] == [pid]
    assert convos[0].thread[-1].content.startswith(body.split(",")[0].split(".")[0])


@pytest.mark.asyncio
async def test_complaint_after_opt_out_still_reaches_a_human(state):
    pid = await seed_prospect(state, status="opted_out")
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="in3", from_email="contact2@example.test", subject="Re: hi",
        body="I told you to stop. I'm reporting you for spam.",
    )]
    handler = make_handler(state, provider)
    handler.brain = RefusingBrain()
    await handler._run_native()

    assert (await state.get_prospect(pid)).status == "opted_out"
    assert await state.get_outbox() == []
    flagged = await state.get_conversations_by_status("needs_human")
    assert [c.prospect_id for c in flagged] == [pid]
    import aiosqlite
    async with aiosqlite.connect(state.db_path) as db:
        async with db.execute("SELECT action_type FROM actions") as cursor:
            logged = [r[0] for r in await cursor.fetchall()]
    assert "escalation" in logged


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["replied", "lost", "contacted", "queued", "new"])
async def test_an_opt_out_is_never_overwritten(state, status):
    pid = await seed_prospect(state, status="opted_out")
    await state.update_prospect_status(pid, status)
    assert (await state.get_prospect(pid)).status == "opted_out"


@pytest.mark.asyncio
async def test_bounce_marks_invalid_and_kill_switch(state):
    pid = await seed_prospect(state, status="contacted")
    # A sent item whose message-id the bounce references
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test", subject="s",
        body="b", send_at=_now_iso(), status="approved", campaign_id="c1", step=1,
    )
    await state.update_outbox_item(
        item_id, status="sent", message_id="<m1@x>", sent_at=_now_iso()
    )
    # Ten more sent items so the kill-switch minimum-sample rule is met
    for i in range(10):
        oid = await state.add_outbox_item(
            prospect_id=pid, to_email="contact2@example.test", subject="s", body="b",
            send_at=_now_iso(), status="approved", campaign_id=f"c{i+2}", step=1,
        )
        await state.update_outbox_item(oid, status="sent", sent_at=_now_iso())

    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="b1", from_email="contact4@example.test",
        subject="Delivery Status Notification (Failure)",
        body="couldn't be delivered", in_reply_to="<m1@x>", is_bounce=True,
    )]
    handler = make_handler(state, provider)
    await handler._run_native()

    prospect = await state.get_prospect(pid)
    assert prospect.email_status == "invalid"
    # 1 bounce / 11 sent = 9% > 5% threshold with >= 10 sends → kill switch
    assert await state.get_setting("sending_paused") != ""


@pytest.mark.asyncio
async def test_soft_bounce_is_measured_but_not_permanently_suppressed(state):
    from rflow.integrations.mail_provider import InboundMessage

    pid = await seed_prospect(state, status="contacted")
    sent_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test", subject="s", body="b",
        send_at=_now_iso(), status="approved", campaign_id="soft-bounce", step=1,
    )
    await state.update_outbox_item(
        sent_id, status="sent", message_id="<soft@x>", sent_at=_now_iso(),
    )
    pending_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact2@example.test", subject="later", body="b",
        send_at=_now_iso(), status="approved", campaign_id="soft-bounce", step=2,
    )
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="soft-bounce-message", from_email="mailer-daemon@example.test",
        subject="Delivery Status Notification", body="4.2.2 mailbox full",
        in_reply_to="<soft@x>", is_bounce=True,
    )]
    await make_handler(state, provider)._run_native()

    assert (await state.get_prospect(pid)).email_status == "verified"
    assert await state.is_suppressed("contact2@example.test") is None
    assert (await state.get_outbox_item(pending_id))["status"] == "cancelled"
    feedback = await state.recent_delivery_feedback()
    assert feedback["soft_bounces"] == 1
    assert feedback["hard_bounces"] == 0
    assert feedback["complaints"] is None
    assert feedback["provider_complaint_feedback_available"] is False


def test_bounce_status_classifier_distinguishes_permanent_and_temporary_failures():
    from rflow.agents.handler import _bounce_class
    from rflow.integrations.mail_provider import InboundMessage

    assert _bounce_class(InboundMessage(
        provider_id="1", from_email="mailer-daemon@example.test", body="5.1.1 user unknown",
    )) == "hard"
    assert _bounce_class(InboundMessage(
        provider_id="2", from_email="mailer-daemon@example.test", body="4.2.2 mailbox full",
    )) == "soft"
    assert _bounce_class(InboundMessage(
        provider_id="3", from_email="mailer-daemon@example.test", body="Delivery failed",
    )) == "unknown"


@pytest.mark.asyncio
async def test_inbound_dedup(state):
    await seed_prospect(state, status="contacted")
    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="in1", from_email="contact2@example.test",
        subject="Re: hi", body="we're all set thanks",
    )]
    handler = make_handler(state, provider, intent="not_interested")
    await handler._run_native()
    first = await state.get_conversations_by_status("open")
    await handler._run_native()   # same message again → ignored via dedup
    second = await state.get_conversations_by_status("open")
    assert len(first) == len(second) == 1


@pytest.mark.asyncio
async def test_after_an_undo_their_next_reply_is_handled_normally(state):
    pid = await seed_prospect(state, status="opted_out")
    assert await state.undo_opt_out(pid) is True
    assert await state.undo_opt_out(pid) is False       # only from opted_out
    assert (await state.get_prospect(pid)).status == "replied"

    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="in5", from_email="contact2@example.test", subject="Re: hi",
        body="Sorry, wrong button earlier. What does it cost?",
    )]
    await make_handler(state, provider)._run_native()
    # Native Claude processing is a separate, off-by-default operator control.
    assert await state.get_outbox() == []


@pytest.mark.asyncio
async def test_on_autopilot_the_first_reply_after_an_undo_still_waits(state, monkeypatch):
    # A provider's legacy autopilot flag does not enable Claude auto-replies.
    monkeypatch.setattr(Cfg.channels.email, "require_approval", False)
    pid = await seed_prospect(state, status="opted_out")
    assert await state.undo_opt_out(pid) is True

    provider = FakeProvider()
    provider.inbound = [InboundMessage(
        provider_id="in6", from_email="contact2@example.test", subject="Re: hi",
        body="Sorry, wrong button. What does it cost?",
    )]
    await make_handler(state, provider)._run_native()
    assert await state.get_outbox() == []

    # Only the first one: after that, autopilot is autopilot again.
    provider.inbound = [InboundMessage(
        provider_id="in7", from_email="contact2@example.test", subject="Re: hi",
        body="And is there a contract?",
    )]
    await make_handler(state, provider)._run_native()
    assert await state.get_outbox() == []
    assert provider.sent == []


@pytest.mark.asyncio
async def test_on_instantly_the_first_reply_after_an_undo_goes_to_you(state, monkeypatch):
    import rflow.agents.handler as handler_mod
    monkeypatch.setattr(handler_mod, "legacy_sending_held", lambda cfg: False)
    pid = await seed_prospect(state, status="opted_out")
    assert await state.undo_opt_out(pid) is True

    handler = make_handler(state, FakeProvider())
    handler.provider = None                      # legacy Instantly path
    sent = []

    async def send_reply(uuid, body):
        sent.append(body)
        return {"ok": True}
    handler.instantly.send_reply = send_reply
    await handler._process_reply("contact2@example.test", "Sorry, wrong button. What does it cost?", "u1")

    assert sent == []
    assert [c.prospect_id for c in await state.get_conversations_by_status("needs_human")] == [pid]


@pytest.mark.asyncio
async def test_undo_and_its_log_are_one_write(state):
    pid = await seed_prospect(state, status="opted_out")
    assert await state.undo_opt_out(pid, details={"previous_why": "w"}) is True
    [d] = await _logged(state, "opt_out_undone")
    assert d == {"prospect_id": pid, "previous_why": "w"}
    assert await state.undo_opt_out(pid) is False
    assert len(await _logged(state, "opt_out_undone")) == 1     # no log for a refused undo


@pytest.mark.asyncio
async def test_actions_are_indexed_by_type(state):
    import aiosqlite
    async with aiosqlite.connect(state.db_path) as db:
        async with db.execute("SELECT name FROM sqlite_master WHERE type = 'index' "
                              "AND tbl_name = 'actions'") as cursor:
            names = {r[0] for r in await cursor.fetchall()}
    assert "idx_actions_type_created" in names
