"""Opt-in limits and content permits use isolated databases and mocked SMTP."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from rflow import outreach
from rflow import reviewed_sending as R
from rflow.agents.sender import Sender
from rflow.config import DailyWorkflowConfig, ReviewedSendingConfig
from rflow.models.conversation import Conversation, Message
from tests.test_czech_outreach import activate, config, env, seed, state  # noqa: F401


@pytest.fixture(autouse=True)
def treat_the_current_date_as_a_workday(monkeypatch):
    is_workday = R.czech_workday
    today = datetime.now(ZoneInfo("Europe/Prague")).date()
    monkeypatch.setattr(
        R, "czech_workday",
        lambda candidate: True if candidate == today else is_workday(candidate),
    )


async def recipient(state, config, address="info@clinic.test"):
    config.channels.email.require_approval = True
    config.compliance.czech_outreach.reviewed_sending.enabled = True
    _, prospect, _ = await seed(state, config, email=address,
                                source=f"https://{address.split('@')[1]}/kontakt")
    await state.add_prospect(prospect)
    return prospect


async def item_for(state, prospect, kind="initial", campaign="reviewed", conversation_id=""):
    if kind == "followup":
        from rflow.operator_center import set_automation

        await set_automation(state, "follow_up_automation", True)
    identifier = await state.add_outbox_item(
        prospect_id=prospect.id, to_email=prospect.email,
        subject="Telefonni recepce", body="Dobry den, muze recepce pomoci vasemu tymu?",
        campaign_id=campaign, conversation_id=conversation_id, kind="reply" if kind == "reply" else "sequence",
        step=2 if kind == "followup" else 1, status="pending_review",
        send_at="2000-01-01")
    return await state.get_outbox_item(identifier)


async def reviewed(state, config, item, parent=""):
    await R.approve_content(state, config, item["id"], R.digest(item),
                            "operator", "private://review", parent)
    await state.approve_outbox(item["id"])
    return await state.get_outbox_item(item["id"])


def test_mode_defaults_disabled_and_config_guards_still_hold(config):
    assert not R.enabled(config)
    config.channels.email.max_daily_sends = 30
    assert outreach.configuration_problems(config)
    config.compliance.czech_outreach.reviewed_sending.enabled = True
    config.channels.email.require_approval = True
    assert not outreach.configuration_problems(config)
    config.channels.email.require_approval = False
    assert "reviewed sending requires human outbox approval" in outreach.configuration_problems(config)
    with pytest.raises(ValueError):
        ReviewedSendingConfig(initial_daily_limits=(10, 30))


@pytest.mark.asyncio
async def test_atomic_initial_cap_and_duplicate_company(state, config):
    people = [await recipient(state, config, f"info@clinic{i}.test") for i in range(7)]
    items = [await item_for(state, p) for p in people]
    results = await asyncio.gather(*(R.reserve(state, config, item, p)
                                     for item, p in zip(items, people)))
    assert sum(results) == 5
    report = await R.status(state, config)
    assert report["limits"]["initial"] == 5 and report["attempts"]["initial"] == 5
    approved_item = next(i for i, ok in enumerate(results) if ok)
    assert not await R.reserve(state, config, items[approved_item], people[approved_item])


@pytest.mark.asyncio
async def test_consumption_is_single_use_and_pause_blocks(state, config):
    prospect = await recipient(state, config)
    item = await item_for(state, prospect)
    assert await R.reserve(state, config, item, prospect)
    await state.set_setting("sending_paused", "operator")
    assert not await R.consume(state, config, item, prospect)
    await state.delete_setting("sending_paused")
    assert await R.consume(state, config, item, prospect)
    assert not await R.consume(state, config, item, prospect)
    await state.finish_outreach_send(item["id"], "uncertain", "timeout")
    assert not await R.reserve(state, config, item, prospect)


@pytest.mark.asyncio
async def test_ramp_uses_successful_days_not_restart_or_elapsed_dates(state, config):
    prospect = await recipient(state, config)
    previous = datetime(2026, 11, 12, 8, tzinfo=UTC)
    for index in range(5):
        item = await item_for(state, prospect, campaign=f"old{index}")
        await state.update_outbox_item(item["id"], status="sent", sent_at=previous.isoformat())
        record = {"item_id": item["id"], "company_id": prospect.company_id,
                  "day": "2026-11-12", "category": "initial", "status": "sent",
                  "config_digest": outreach.config_digest(config)}
        await state.set_setting(R.ATTEMPT + item["id"], json.dumps(record))
    now = datetime(2026, 11, 13, 8, tzinfo=UTC)
    first = await R.status(state, config, now)
    assert first["limits"]["initial"] == 10
    assert (await R.status(state, config, now)) == first
    later = await R.status(state, config, datetime(2026, 11, 23, 8, tzinfo=UTC))
    assert later["limits"]["initial"] == 10
    await state.set_setting("daily_outreach:2026-11-12", json.dumps(
        {"status": "partial", "errors": ["acquisition failed"]}))
    assert (await R.status(state, config, now))["limits"]["initial"] == 5
    await state.delete_setting("daily_outreach:2026-11-12")
    await state.update_prospect_status(prospect.id, "bounced")
    assert (await R.status(state, config, now))["limits"]["initial"] == 5


@pytest.mark.asyncio
async def test_reviewed_daily_workflow_does_not_stop_at_five_sent(
        state, config, env, brain, monkeypatch):
    await recipient(state, config)
    config.channels.email.max_daily_sends = 30
    config.daily_workflow = DailyWorkflowConfig(enabled=True, mode="outreach")
    monkeypatch.setattr(state, "count_outbox_sent_today", AsyncMock(return_value=5))
    get_outbox = AsyncMock(return_value=[])
    monkeypatch.setattr(state, "get_outbox", get_outbox)
    sender = Sender(brain, state, config, env)
    await sender._drain_due()
    assert get_outbox.await_count >= 1


@pytest.mark.asyncio
async def test_reviewed_daily_workflow_enforces_ramped_limit_of_ten(
        state, config, env, fake_mail, brain):
    config.channels.email.require_approval = True
    config.channels.email.max_daily_sends = 30
    config.channels.email.max_hourly_sends = 30
    config.channels.email.min_send_interval_minutes = 0
    config.daily_workflow = DailyWorkflowConfig(enabled=True, mode="outreach")
    previous = datetime.now(ZoneInfo("Europe/Prague")).date() - timedelta(days=1)
    while not R.czech_workday(previous):
        previous -= timedelta(days=1)
    old = await recipient(state, config, "info@old-clinic.test")
    for index in range(5):
        item = await item_for(state, old, campaign=f"previous-{index}")
        await state.update_outbox_item(
            item["id"], status="sent", sent_at=f"{previous.isoformat()}T08:00:00",
        )
        await state.set_setting(R.ATTEMPT + item["id"], json.dumps({
            "item_id": item["id"], "company_id": old.company_id,
            "day": previous.isoformat(), "category": "initial", "status": "sent",
            "config_digest": outreach.config_digest(config),
        }))
    people = [await recipient(state, config, f"info@clinic{i}.test") for i in range(11)]
    items = [await reviewed(state, config, await item_for(state, p)) for p in people]
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat(),
    }))
    assert (await R.status(state, config))["limits"]["initial"] == 10
    sender = Sender(brain, state, config, env)
    sender.send_pacing = False
    await sender._drain_due()
    await sender._drain_due()
    assert len(fake_mail.sent) == 10
    assert (await R.status(state, config))["limits"]["initial"] == 10
    assert (await state.get_outbox_item(items[-1]["id"]))["status"] == "approved"


@pytest.mark.asyncio
async def test_edited_content_and_changed_reply_context_invalidate_review(state, config):
    prospect = await recipient(state, config)
    await state.add_conversation(Conversation(
        id="conversation", prospect_id=prospect.id, campaign_id="reviewed",
        thread=[Message(sender="prospect", content="What can it do?")]))
    item = await item_for(state, prospect, "reply", conversation_id="conversation")
    item = await reviewed(state, config, await state.get_outbox_item(item["id"]))
    assert not await R.content_problem(state, config, item, prospect)
    await state.update_outbox_item(item["id"], body="Changed")
    assert await R.content_problem(state, config, await state.get_outbox_item(item["id"]), prospect)
    await state.update_outbox_item(item["id"], body=item["body"])
    convo = await state.get_conversation("conversation")
    convo.thread.append(Message(sender="prospect", content="A newer question"))
    await state.update_conversation(convo.id, thread_json=convo.thread_json())
    assert "changed" in await R.content_problem(state, config, item, prospect)


@pytest.mark.asyncio
async def test_reviewed_smtp_initial_and_reply_ignore_shared_cap_but_need_reviews(
        state, config, env, fake_mail, brain):
    config.channels.email.max_daily_sends = 0
    config.channels.email.min_send_interval_minutes = 0
    prospect = await recipient(state, config)
    item = await reviewed(state, config, await item_for(state, prospect))
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat()}))
    sender = Sender(brain, state, config, env)
    sender.send_pacing = False
    await sender._drain_due(item_id=item["id"])
    sent = await state.get_outbox_item(item["id"])
    assert sent["status"] == "sent", sent["error"]
    assert len(fake_mail.sent) == 1
    # The conversation can be replied to despite company initial-send history.
    await state.add_conversation(Conversation(
        id="conversation", prospect_id=prospect.id, campaign_id="reviewed",
        thread=[Message(sender="prospect", content="What does it do?")]))
    reply = await item_for(state, prospect, "reply", campaign="reviewed", conversation_id="conversation")
    reply = await reviewed(state, config, await state.get_outbox_item(reply["id"]))
    await sender._drain_due(item_id=reply["id"])
    sent_reply = await state.get_outbox_item(reply["id"])
    assert sent_reply["status"] == "sent", sent_reply["error"]
    assert len(fake_mail.sent) == 2
    assert "Example street" in fake_mail.sent[-1].get_body(preferencelist=("plain",)).get_content()
    assert len((await state.get_conversation("conversation")).thread) == 2
    stats = await R.status(state, config)
    assert stats["attempts"]["initial"] == 1 and stats["attempts"]["reply"] == 1


@pytest.mark.asyncio
async def test_one_followup_after_four_workdays_is_reviewed_and_sent(state, config, env, fake_mail, brain):
    prospect = await recipient(state, config)
    parent = await item_for(state, prospect)
    await state.update_outbox_item(parent["id"], status="sent", sent_at="2026-11-06T08:00:00",
                                    message_id="<original@example.test>")
    await state.update_prospect_status(prospect.id, "contacted")
    child = await item_for(state, prospect, "followup")
    child = await reviewed(state, config, child, parent["id"])
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat()}))
    sender = Sender(brain, state, config, env)
    sender.send_pacing = False
    await sender._drain_due(item_id=child["id"])
    sent = await state.get_outbox_item(child["id"])
    assert sent["status"] == "sent", sent["error"]
    assert len(fake_mail.sent) == 1
    assert (await R.status(state, config))["attempts"]["followup"] == 1
    duplicate = await item_for(state, prospect, "followup", campaign="second")
    assert not await R.reserve(state, config, duplicate, prospect)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["replied", "opted_out", "unsubscribed", "bounced", "lost", "meeting", "closed"],
)
async def test_manual_stop_blocks_reviewed_followup(state, config, status):
    prospect = await recipient(state, config)
    parent = await item_for(state, prospect)
    await state.update_outbox_item(
        parent["id"], status="sent", sent_at="2026-11-06T08:00:00",
        message_id="<original@example.test>",
    )
    await state.update_prospect_status(prospect.id, status)
    stopped_prospect = await state.get_prospect(prospect.id)
    followup = await item_for(state, stopped_prospect, "followup")
    problem = await R.context_problem(
        state, followup, stopped_prospect,
        {"parent_id": parent["id"], "context_digest": R.digest(parent)},
    )
    assert "stopped" in problem


@pytest.mark.asyncio
async def test_suppression_blocks_reviewed_followup(state, config):
    prospect = await recipient(state, config)
    parent = await item_for(state, prospect)
    await state.update_outbox_item(
        parent["id"], status="sent", sent_at="2026-11-06T08:00:00",
        message_id="<original@example.test>",
    )
    followup = await item_for(state, prospect, "followup")
    await state.add_suppression("address", prospect.email, "manual", "test")
    problem = await R.context_problem(
        state, followup, prospect,
        {"parent_id": parent["id"], "context_digest": R.digest(parent)},
    )
    assert problem == "recipient is suppressed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address,received,blocked",
    [
        ("info@clinic.test", "2026-11-07T08:00:00+00:00", True),
        ("info@clinic.test", "", True),
        ("info@clinic.test", "2026-11-05T08:00:00+00:00", False),
        ("other@example.test", "2026-11-07T08:00:00+00:00", False),
    ],
)
async def test_followup_checks_inbox_even_for_unlinked_automatic_messages(
    state, config, address, received, blocked,
):
    prospect = await recipient(state, config)
    parent = await item_for(state, prospect)
    await state.update_outbox_item(
        parent["id"], status="sent", sent_at="2026-11-06T08:00:00",
        message_id="<original@example.test>",
    )
    followup = await item_for(state, prospect, "followup")
    await state.store_inbox_message({
        "provider_id": "fictional-message", "from_email": address, "date": received,
        "headers": {"auto-submitted": "auto-replied"},
    })
    problem = await R.context_problem(
        state, followup, prospect,
        {"parent_id": parent["id"], "context_digest": R.digest(parent)},
    )
    assert (problem == "recipient mailbox has an inbound message") is blocked


@pytest.mark.asyncio
async def test_acquisition_followup_can_be_staged_only_for_review_when_enabled(state, config):
    prospect = await recipient(state, config)
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "outreach"
    parent = await item_for(state, prospect)
    await state.update_outbox_item(
        parent["id"], status="sent", sent_at="2026-11-06T08:00:00",
        message_id="<original@example.test>",
    )
    from rflow.operator_center import set_automation
    await set_automation(state, "follow_up_automation", True)
    preview = {
        "prospect_id": prospect.id, "company_id": prospect.company_id,
        "company": prospect.company, "status": "draft_review_only",
        "sending_enabled": False, "kind": "followup", "original_outbox_id": parent["id"],
        "subject": "Example", "body": "Example follow-up.",
    }
    staged = await R.stage_preview(state, config, preview, prospect.id)
    item = await state.get_outbox_item(staged["outbox_id"])
    assert item["status"] == "pending_review"
    assert item["step"] == 2 and item["in_reply_to"] == "<original@example.test>"
    assert await R.approval_for(state, item) is None


@pytest.mark.asyncio
async def test_sender_refuses_unreviewed_arbitrary_content(state, config, env, fake_mail, brain):
    prospect = await recipient(state, config)
    item = await item_for(state, prospect)
    await state.approve_outbox(item["id"])
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat()}))
    sender = Sender(brain, state, config, env)
    sender.send_pacing = False
    await sender._drain_due(item_id=item["id"])
    assert not fake_mail.sent
    assert (await state.get_outbox_item(item["id"]))["status"] == "pending_review"


@pytest.mark.asyncio
async def test_independent_followup_cap_and_unlimited_replies(state, config):
    prospect = await recipient(state, config)
    now = datetime.now(UTC)
    day = now.astimezone(ZoneInfo("Europe/Prague")).date().isoformat()
    for kind, amount in (("initial", 5), ("followup", 30), ("reply", 35)):
        for index in range(amount):
            await state.set_setting(R.ATTEMPT + f"{kind}-{index}", json.dumps({
                "item_id": f"{kind}-{index}", "company_id": "other", "day": day,
                "category": kind, "status": "sent", "config_digest": outreach.config_digest(config)}))
    follow = await item_for(state, prospect, "followup")
    assert not await R.reserve(state, config, follow, prospect)
    initial = await item_for(state, prospect)
    assert not await R.reserve(state, config, initial, prospect)
    await state.add_conversation(Conversation(
        id="conversation", prospect_id=prospect.id, campaign_id="reviewed",
        thread=[Message(sender="prospect", content="Question")]))
    reply = await reviewed(state, config, await item_for(
        state, prospect, "reply", conversation_id="conversation"))
    assert await R.reserve(state, config, reply, prospect)
    assert (await R.status(state, config))["attempts"]["reply"] == 36


@pytest.mark.asyncio
async def test_followups_do_not_consume_first_outreach_cap(state, config):
    prospect = await recipient(state, config)
    day = datetime.now(ZoneInfo("Europe/Prague")).date().isoformat()
    for index in range(30):
        await state.set_setting(R.ATTEMPT + f"followup-{index}", json.dumps({
            "item_id": f"followup-{index}", "company_id": "other", "day": day,
            "category": "followup", "status": "sent", "config_digest": outreach.config_digest(config)}))
    assert await R.reserve(state, config, await item_for(state, prospect), prospect)


@pytest.mark.asyncio
async def test_staging_identity_and_double_initial_are_checked_under_lock(state, config):
    prospect = await recipient(state, config)
    company = await state.get_company(prospect.company_id)
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "draft"
    config.channels.email.require_approval = False
    preview = {"prospect_id": prospect.id, "company_id": company.id, "company": company.name,
               "subject": "Telefonni recepce", "body": "Dobry den, pomuze vam recepce?",
               "status": "draft_review_only", "sending_enabled": False}
    result = await R.stage_preview(state, config, preview, prospect.id)
    assert result["status"] == "pending_review"
    with pytest.raises(ValueError, match="initial outreach item"):
        await R.stage_preview(state, config, preview, prospect.id)
    with pytest.raises(ValueError, match="identity"):
        await R.stage_preview(state, config, dict(preview, company_id="other"), prospect.id)
    assert len(await state.get_outbox()) == 1


@pytest.mark.asyncio
async def test_smtp_uncertain_result_consumes_budget_and_never_retries(state, config, env, fake_mail, brain, monkeypatch):
    from unittest.mock import AsyncMock
    prospect = await recipient(state, config)
    item = await reviewed(state, config, await item_for(state, prospect))
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat()}))
    smtp = AsyncMock(side_effect=TimeoutError("ambiguous"))
    monkeypatch.setattr("aiosmtplib.send", smtp)
    sender = Sender(brain, state, config, env)
    sender.send_pacing = False
    await sender._drain_due(item_id=item["id"])
    await sender._drain_due(item_id=item["id"])
    assert smtp.await_count == 1
    assert (await R.status(state, config))["attempts"]["initial"] == 1
    assert not await R.reserve(state, config, item, prospect)


@pytest.mark.asyncio
async def test_existing_warmup_can_only_reduce_cold_sending(state, config):
    config.channels.email.warmup.start_date = datetime.now(ZoneInfo("Europe/Prague")).date().isoformat()
    prospect = await recipient(state, config)
    assert (await R.status(state, config))["limits"]["warmup_cold_limit"] == 0
    assert not await R.reserve(state, config, await item_for(state, prospect), prospect)
    await state.add_conversation(Conversation(
        id="conversation", prospect_id=prospect.id, campaign_id="reviewed",
        thread=[Message(sender="prospect", content="Question")]))
    reply = await reviewed(state, config, await item_for(
        state, prospect, "reply", conversation_id="conversation"))
    assert await R.reserve(state, config, reply, prospect)


@pytest.mark.asyncio
async def test_runtime_ramp_progression_and_plateau_match_required_thresholds(state, config):
    prospect = await recipient(state, config)
    days = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"]
    for day, target, next_limit in zip(days, [5, 10, 15, 20, 25, 30], [10, 15, 20, 25, 30, 30]):
        for index in range(target):
            item = await item_for(state, prospect, campaign=f"{day}-{index}")
            await state.update_outbox_item(item["id"], status="sent", sent_at=day + "T08:00:00")
            await state.set_setting(R.ATTEMPT + item["id"], json.dumps({
                "item_id": item["id"], "company_id": prospect.company_id, "day": day,
                "category": "initial", "status": "sent", "config_digest": outreach.config_digest(config)}))
        after = datetime.fromisoformat(day).replace(tzinfo=UTC) + timedelta(days=1)
        assert (await R.status(state, config, after))["limits"]["initial"] == next_limit
