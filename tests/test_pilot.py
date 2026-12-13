"""Regression coverage for the supported, manually reviewed sending path."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from rflow import reviewed_sending as R
from rflow.agents.sender import Sender
from rflow.integrations.smtp_mail import SmtpImapProvider
from tests.test_czech_outreach import config, env, seed, state  # noqa: F401


async def _stage_reviewed_item(state, config, email="info@clinic.test"):
    config.channels.email.require_approval = True
    config.channels.email.min_send_interval_minutes = 0
    config.compliance.czech_outreach.reviewed_sending.enabled = True
    _, prospect, _ = await seed(
        state,
        config,
        email=email,
        source=f"https://{email.split('@', 1)[1]}/contact",
    )
    await state.add_prospect(prospect)
    item_id = await state.add_outbox_item(
        prospect_id=prospect.id,
        to_email=prospect.email,
        subject="Fictional service",
        body="Hello, could a fictional service help your team?",
        campaign_id="fictional-review",
        kind="sequence",
        step=1,
        status="pending_review",
        send_at="2000-01-01",
    )
    item = await state.get_outbox_item(item_id)
    await R.approve_content(
        state, config, item_id, R.digest(item), "operator", "private://fictional-review",
    )
    await state.approve_outbox(item_id)
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email,
        "at": datetime.now(UTC).isoformat(),
    }))
    return prospect, item_id


@pytest.mark.asyncio
async def test_reviewed_outbox_sends_once_and_concurrent_claims_do_not_duplicate(
    state, config, env, brain, fake_mail,
):
    _, item_id = await _stage_reviewed_item(state, config)
    sender = Sender(brain, state, config, env)
    sender.send_pacing = False

    await asyncio.gather(
        sender._drain_due(item_id=item_id),
        sender._drain_due(item_id=item_id),
    )
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "sent"
    assert len(fake_mail.sent) == 1
    assert fake_mail.sent[0]["To"] == "info@clinic.test"

    await sender._drain_due(item_id=item_id)
    assert len(fake_mail.sent) == 1


@pytest.mark.asyncio
async def test_pause_all_blocks_an_already_approved_outbox_item(
    state, config, env, brain, fake_mail,
):
    _, item_id = await _stage_reviewed_item(state, config)
    await state.set_setting("sending_paused", "operator")
    sender = Sender(brain, state, config, env)
    sender.send_pacing = False

    await sender._drain_due(item_id=item_id)
    assert not fake_mail.sent
    assert (await state.get_outbox_item(item_id))["status"] != "sent"


@pytest.mark.asyncio
async def test_uncertain_smtp_result_is_not_retried(
    state, config, env, brain, fake_mail, monkeypatch,
):
    _, item_id = await _stage_reviewed_item(state, config)
    smtp = AsyncMock(side_effect=TimeoutError("synthetic uncertain delivery"))
    monkeypatch.setattr("aiosmtplib.send", smtp)
    sender = Sender(brain, state, config, env)
    sender.send_pacing = False

    await sender._drain_due(item_id=item_id)
    await sender._drain_due(item_id=item_id)
    assert smtp.await_count == 1
    assert not fake_mail.sent
    assert (await state.get_outbox_item(item_id))["status"] != "sent"


def test_bounce_parser_uses_attached_original_message_id():
    raw = (
        b"From: postmaster@example.test\r\nSubject: Delivery status notification\r\n"
        b"Message-ID: <dsn@example.test>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/report; boundary=example\r\n\r\n"
        b"--example\r\nContent-Type: text/plain\r\n\r\nUndeliverable\r\n"
        b"--example\r\nContent-Type: message/rfc822\r\n\r\n"
        b"From: sender@example.test\r\nTo: info@clinic.test\r\n"
        b"Message-ID: <original@example.test>\r\n\r\nExample\r\n--example--\r\n"
    )
    parsed = SmtpImapProvider._parse_rfc822(raw, strict=True)
    assert parsed.is_bounce
    assert parsed.in_reply_to == "<original@example.test>"
