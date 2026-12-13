"""The Sender claims each email before sending it.

A reply, bounce, hand send or rejection can cancel an approved email while the
Sender is working through its queue. Without a claim the Sender sends from the
copy it read earlier and then overwrites the cancel with 'sent'. With one,
an email goes out only if it was still approved the moment the Sender took it,
and only once, however many senders run.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import psycopg

from rflow.state import MANUAL_SEND_KEY
from tests.test_outbox_native import (
    FakeProvider,
    make_sender,
    seed_prospect,
    state,  # noqa: F401
)


def _now_iso():
    return datetime.now(UTC).replace(tzinfo=None).isoformat()


@pytest.mark.asyncio
async def test_cold_send_counts_include_ledger_followups(state):
    from rflow.mailboxes import MailboxStore

    async with state._connect() as db:
        for item_id, kind, mailbox, sent_at in (
            ("sequence", "sequence", "", "2026-01-03"),
            ("followup", "followup", "", "2026-01-03"),
            ("reply", "reply", "", "2026-01-03"),
            ("other-mailbox", "followup", "other", "2026-01-03"),
            ("old-followup", "followup", "", "2026-01-01"),
        ):
            await db.execute(
                """INSERT INTO outbox (id,kind,mailbox_id,status,sent_at)
                   VALUES (?,?,?,'sent',?)""",
                (item_id, kind, mailbox, sent_at),
            )
        await db.commit()
    kinds = ("sequence", "followup")
    assert await state.count_outbox_sent_today(kind=kinds, since="2026-01-02") == 3
    store = MailboxStore(state.db_path)
    assert await store.sent_since("", "2026-01-02", kind=kinds) == 2
    assert await store.sent_since("other", "2026-01-02", kind=kinds) == 1
    assert await store.sent_since("", "2026-01-02", kind="reply") == 1


async def _approved(state, pid, step=2):
    if step > 1:
        from rflow.operator_center import set_automation

        await set_automation(state, "follow_up_automation", True)
    prospect = await state.get_prospect(pid)
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email=prospect.email, subject="hello there",
        body="A short, plain note. Question?", send_at=_now_iso(),
        status="pending_review", campaign_id="c1", step=step,
    )
    assert item_id
    assert await state.approve_outbox(item_id) == 1
    return item_id


async def _reply_lands(state, pid):
    # What the Handler does when a reply arrives: status first, then cancel.
    await state.update_prospect_status(pid, "replied")
    await state.cancel_pending_outbox_for_prospect(pid)


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["status", "environment"])
async def test_stale_outbox_update_has_no_delivery_side_effects(state, monkeypatch, mismatch):
    from rflow import state as state_module

    item_id = await state.add_outbox_item(
        prospect_id="fixture", to_email="lead@example.test", subject="Fixture",
        body="Fictional draft.", send_at="", kind="reply", status="sending",
    )
    async with state._connect() as db:
        await db.execute(
            "INSERT INTO inbox_reply_reviews (message_id, attempt, outbox_id) VALUES (?, 1, ?)",
            ("fictional-inbound", item_id),
        )
        await db.commit()
    notified = AsyncMock()
    monkeypatch.setattr(state_module, "_notify_operator", notified)
    writer = (
        state if mismatch == "status"
        else state_module.StateManager(state.db_path, environment="demo")
    )
    assert not await writer.update_outbox_item(
        item_id, expected_status="approved" if mismatch == "status" else "sending",
        status="unknown_delivery", error="fictional uncertainty",
    )
    assert (await state.get_outbox_item(item_id))["status"] == "sending"
    async with state._connect() as db:
        review = await (await db.execute(
            "SELECT smtp_result, sent_at FROM inbox_reply_reviews WHERE outbox_id=?",
            (item_id,),
        )).fetchone()
    assert tuple(review) == ("", "")
    notified.assert_not_awaited()


@pytest.mark.asyncio
async def test_matching_outbox_update_records_delivery_side_effects(state):
    item_id = await state.add_outbox_item(
        prospect_id="fixture", to_email="lead@example.test", subject="Fixture",
        body="Fictional draft.", send_at="", kind="reply", status="sending",
    )
    async with state._connect() as db:
        await db.execute(
            "INSERT INTO inbox_reply_reviews (message_id, attempt, outbox_id) VALUES (?, 1, ?)",
            ("fictional-inbound", item_id),
        )
        await db.commit()
    assert await state.update_outbox_item(
        item_id, expected_status="sending", status="sent", sent_at="2026-01-01T00:00:00",
    )
    async with state._connect() as db:
        review = await (await db.execute(
            "SELECT smtp_result, sent_at FROM inbox_reply_reviews WHERE outbox_id=?",
            (item_id,),
        )).fetchone()
    assert tuple(review) == ("sent", "2026-01-01T00:00:00")


@pytest.mark.asyncio
async def test_a_cancel_after_the_checks_is_never_overwritten_by_a_send(state, monkeypatch):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    real_claim = state.claim_outbox_item

    async def claim_after_reply(item_id):
        # The reply is processed after the Sender's checks, before its claim.
        await _reply_lands(state, pid)
        return await real_claim(item_id)
    monkeypatch.setattr(state, "claim_outbox_item", claim_after_reply)

    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "cancelled" and item["error"] == "stop_on_reply"


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True])
async def test_ledger_followup_is_held_without_bypassing_cold_controls(state, linked):
    pid = await seed_prospect(state, status="contacted") if linked else "missing-prospect"
    prospect = await state.get_prospect(pid) if linked else None
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email=prospect.email if prospect else "lead@example.test", subject="hello there",
        body="A short, plain note. Question?", send_at=_now_iso(),
        kind="followup", status="approved",
    )
    provider = FakeProvider()
    await make_sender(state, provider)._drain_due(item_id=item_id)
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "pending_review"
    assert "cold-email controls" in item["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("several_inboxes", [False, True])
async def test_ledger_followup_waits_when_its_cold_cap_is_exhausted(
    state, monkeypatch, several_inboxes,
):
    from rflow.agents import sender as sender_module
    from rflow.mailboxes import Inbox, Inboxes, MailboxStore

    pid = await seed_prospect(state, status="contacted")
    prospect = await state.get_prospect(pid)
    mailbox_id = "fixture-inbox" if several_inboxes else ""
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email=prospect.email, subject="hello there",
        body="A short, plain note. Question?", send_at=_now_iso(),
        kind="followup", status="approved", mailbox_id=mailbox_id,
    )
    provider = FakeProvider()
    sender = make_sender(state, provider)
    monkeypatch.setattr(sender_module, "cold_daily_cap", lambda email: 0)
    if several_inboxes:
        inbox = Inbox(
            id=mailbox_id, address="sender@fixture.example", name="Fixture",
            provider=provider, cap=0, sent_today=0, queued_first=0,
        )
        sender.inboxes = Inboxes(MailboxStore(state.db_path), {mailbox_id: inbox})

    await sender._drain_due(item_id=item_id)
    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["status"] == "approved"


@pytest.mark.asyncio
async def test_capped_ledger_followups_do_not_block_replies(state, monkeypatch):
    from rflow.agents import sender as sender_module

    pid = await seed_prospect(state, email="cold@fixture.example", status="contacted")
    for index in range(25):
        await state.add_outbox_item(
            item_id=f"held-followup-{index}", prospect_id=pid,
            to_email="cold@fixture.example", subject="hello there",
            body="A short, plain note. Question?", send_at=_now_iso(),
            kind="followup", status="approved",
        )
    reply_pid = await seed_prospect(state, email="reply@fixture.example", status="replied")
    reply_id = await state.add_outbox_item(
        prospect_id=reply_pid, to_email="reply@fixture.example", subject="hello there",
        body="Thanks for your note.", send_at=_now_iso(),
        kind="reply", status="pending_review",
    )
    assert await state.approve_outbox(reply_id) == 1
    provider = FakeProvider()
    sender = make_sender(state, provider)
    monkeypatch.setattr(sender_module, "cold_daily_cap", lambda email: 0)

    await sender._drain_due()
    assert [message["to"] for message in provider.sent] == ["reply@fixture.example"]
    assert (await state.get_outbox_item(reply_id))["status"] == "sent"


@pytest.mark.asyncio
async def test_held_ledger_followups_do_not_hide_sequence_email(state):
    pid = await seed_prospect(state, email="held@fixture.example", status="contacted")
    for index in range(25):
        await state.add_outbox_item(
            item_id=f"held-followup-{index}", prospect_id=pid,
            to_email="held@fixture.example", subject="hello there",
            body="A short, plain note. Question?", send_at=_now_iso(),
            kind="followup", status="approved",
        )
    new_pid = await seed_prospect(state, email="new@fixture.example", status="queued")
    sequence_id = await _approved(state, new_pid, step=1)
    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert [message["to"] for message in provider.sent] == ["new@fixture.example"]
    assert (await state.get_outbox_item(sequence_id))["status"] == "sent"


@pytest.mark.asyncio
async def test_ledger_followup_autopilot_obeys_followup_policy(state, monkeypatch):
    from rflow.operator_center import set_automation

    pid = await seed_prospect(state, email="followup@fixture.example", status="contacted")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="followup@fixture.example", subject="hello there",
        body="A short, plain note. Question?", send_at=_now_iso(),
        kind="followup", status="approved", approved_by="autopilot", provider="fake",
    )
    await set_automation(state, "follow_up_automation", False)
    provider = FakeProvider()
    sender = make_sender(state, provider)
    # Exercise the automation policy without lifting the production hold.
    monkeypatch.setattr(sender, "_blocked", AsyncMock(return_value=None))
    claim = AsyncMock(wraps=state.claim_outbox_item)
    monkeypatch.setattr(state, "claim_outbox_item", claim)

    await sender._drain_due(item_id=item_id)
    claim.assert_not_awaited()
    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["status"] == "approved"


@pytest.mark.asyncio
async def test_ledger_followup_does_not_change_provider(state, monkeypatch):
    pid = await seed_prospect(state, email="followup@fixture.example", status="contacted")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="followup@fixture.example", subject="hello there",
        body="A short, plain note. Question?", send_at=_now_iso(),
        kind="followup", status="approved", provider="smtp",
    )
    provider = FakeProvider()
    sender = make_sender(state, provider)
    # Exercise provider provenance without lifting the production hold.
    monkeypatch.setattr(sender, "_blocked", AsyncMock(return_value=None))
    claim = AsyncMock(wraps=state.claim_outbox_item)
    monkeypatch.setattr(state, "claim_outbox_item", claim)

    await sender._drain_due(item_id=item_id)
    claim.assert_not_awaited()
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "pending_review"
    assert item["error"] == "ledger follow-up originating provider is unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["reply", "suppression"])
async def test_ledger_followup_is_cancelled_for_reply_or_suppression(state, reason):
    pid = await seed_prospect(state, status="replied" if reason == "reply" else "contacted")
    prospect = await state.get_prospect(pid)
    if reason == "suppression":
        assert await state.add_suppression("address", prospect.email)
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email=prospect.email, subject="hello there",
        body="A short, plain note. Question?", send_at=_now_iso(),
        kind="followup", status="approved",
    )
    provider = FakeProvider()
    await make_sender(state, provider)._drain_due(item_id=item_id)
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "cancelled"
    assert ("replied" if reason == "reply" else "suppressed") in item["error"]


@pytest.mark.asyncio
async def test_a_reply_recorded_just_after_the_claim_still_stops_the_send(state, monkeypatch):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    real_claim = state.claim_outbox_item

    async def claim_then_reply(item_id):
        claimed = await real_claim(item_id)
        await _reply_lands(state, pid)  # the cancel can't touch a claimed row
        return claimed
    monkeypatch.setattr(state, "claim_outbox_item", claim_then_reply)

    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "cancelled"
    assert "replied" in item["error"]


@pytest.mark.asyncio
async def test_a_hand_send_recorded_just_after_the_claim_still_stops_the_send(state, monkeypatch):
    pid = await seed_prospect(state, status="queued")
    item_id = await _approved(state, pid, step=1)
    real_claim = state.claim_outbox_item

    async def claim_then_hand_send(item_id):
        claimed = await real_claim(item_id)
        await state.set_setting(MANUAL_SEND_KEY + pid, "queued")
        return claimed
    monkeypatch.setattr(state, "claim_outbox_item", claim_then_hand_send)

    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["error"] == "sent_by_hand"


@pytest.mark.asyncio
async def test_a_bounce_recorded_just_after_the_claim_still_stops_the_send(state, monkeypatch):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    real_claim = state.claim_outbox_item

    async def claim_then_bounce(item_id):
        claimed = await real_claim(item_id)
        prospect = await state.get_prospect(pid)
        await state.update_prospect_email(pid, prospect.email, "invalid")
        return claimed
    monkeypatch.setattr(state, "claim_outbox_item", claim_then_bounce)

    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert provider.sent == []
    item = await state.get_outbox_item(item_id)
    assert item["status"] == "cancelled"
    assert "invalid" in item["error"]


@pytest.mark.asyncio
async def test_two_senders_at_once_send_each_email_once(state):
    pid = await seed_prospect(state, status="contacted")
    await _approved(state, pid)

    class SlowProvider(FakeProvider):
        async def send_email(self, *a, **kw):
            await asyncio.sleep(0.05)  # both drains are inside the loop now
            return await super().send_email(*a, **kw)
    provider = SlowProvider()
    await asyncio.gather(
        make_sender(state, provider)._drain_due(),
        make_sender(state, provider)._drain_due(),
    )
    assert len(provider.sent) == 1
    assert len(await state.get_outbox(status="sent")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["allowed", "limited", "unavailable"])
async def test_postgres_rate_reservation_gates_native_delivery(state, monkeypatch, outcome):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    provider = FakeProvider()
    sender = make_sender(state, provider)
    monkeypatch.setattr(sender, "_uses_postgres_rate_limits", lambda: True)
    calls = []

    async def reserve(actual_provider, inbox, item, max_daily):
        calls.append((actual_provider, inbox, item["id"], max_daily))
        if outcome == "unavailable":
            raise psycopg.OperationalError("fixture unavailable")
        return (outcome == "allowed", "fixture limit")

    monkeypatch.setattr(sender, "_reserve_postgres_rate_slot", reserve)
    results = []

    async def record_result(success):
        results.append(success)
        return True

    monkeypatch.setattr(sender, "_record_postgres_rate_result", record_result)
    await sender._drain_due(item_id=item_id)

    assert calls == [(provider, None, item_id, 50)]
    item = await state.get_outbox_item(item_id)
    if outcome == "allowed":
        assert len(provider.sent) == 1
        assert item["status"] == "sent"
        assert results == [True]
    else:
        assert provider.sent == []
        assert item["status"] == "approved"
        assert item["error"].startswith("waiting: rate limit:")
        assert results == []


@pytest.mark.asyncio
async def test_postgres_rate_hold_releases_the_original_attempt(state, monkeypatch):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    provider = FakeProvider()
    sender = make_sender(state, provider)

    class PostgresClaimProxy:
        db_path = "pg:fixture"

        def __init__(self):
            self.attempt_id = None

        def __getattr__(self, name):
            return getattr(state, name)

        async def claim_postgres_outbox_for_delivery(self, item_id):
            if await state.claim_outbox_item(item_id):
                self.attempt_id = "fixture-attempt"
                return self.attempt_id
            return None

        async def release_unsent_outbox_claim(self, item_id, attempt_id, error, *, status):
            assert attempt_id == self.attempt_id
            return await state.update_outbox_item(
                item_id, expected_status="sending", status=status, error=error,
            )

    proxy = PostgresClaimProxy()
    sender.state = proxy
    monkeypatch.setattr(sender, "_load_inboxes", AsyncMock(return_value=SimpleNamespace(several=False)))
    monkeypatch.setattr(sender, "_reserve_postgres_rate_slot", AsyncMock(return_value=(False, "fixture")))
    await sender._drain_due(item_id=item_id)

    assert proxy.attempt_id
    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["status"] == "approved"


@pytest.mark.asyncio
async def test_lost_postgres_attempt_stops_after_provider_result(state, monkeypatch, caplog):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    provider = FakeProvider()
    sender = make_sender(state, provider)

    class PostgresClaimProxy:
        db_path = "pg:fixture"

        def __getattr__(self, name):
            return getattr(state, name)

        async def claim_postgres_outbox_for_delivery(self, item_id):
            return "fixture-attempt" if await state.claim_outbox_item(item_id) else None

        async def update_outbox_item(self, item_id, **kwargs):
            if kwargs.get("expected_attempt_id") == "fixture-attempt":
                assert kwargs["expected_status"] == "sending"
            return False

    proxy = PostgresClaimProxy()
    sender.state = proxy
    if getattr(sender, "send_gateway", None) is not None:
        sender.send_gateway.state = proxy
    monkeypatch.setattr(sender, "_load_inboxes", AsyncMock(return_value=SimpleNamespace(several=False)))
    monkeypatch.setattr(sender, "_reserve_postgres_rate_slot", AsyncMock(return_value=(True, "")))
    await sender._drain_due(item_id=item_id)

    assert len(provider.sent) == 1
    assert (await state.get_outbox_item(item_id))["status"] == "sending"
    assert "reconciliation required" in caplog.text
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT action_type FROM actions WHERE action_type='outbox_delivery_reconciliation_needed'"
        )).fetchone()
    assert row is not None


@pytest.mark.asyncio
async def test_uncertain_signature_error_is_not_retried(state):
    from rflow.integrations.mail_provider import SendResult

    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    provider = FakeProvider()
    provider.send_email = AsyncMock(return_value=SendResult(
        ok=False, error="signature: fictional error", uncertain=True,
    ))

    await make_sender(state, provider)._drain_due(item_id=item_id)

    assert (await state.get_outbox_item(item_id))["status"] == "unknown_delivery"


@pytest.mark.asyncio
async def test_failed_postgres_delivery_records_failure_after_marking_item(state, monkeypatch):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    provider = FakeProvider()
    provider.fail_next = True
    sender = make_sender(state, provider)
    monkeypatch.setattr(sender, "_uses_postgres_rate_limits", lambda: True)

    async def reserve(*args):
        return True, "ok"

    async def record_result(success):
        assert not success
        assert (await state.get_outbox_item(item_id))["status"] == "failed"
        return False

    monkeypatch.setattr(sender, "_reserve_postgres_rate_slot", reserve)
    monkeypatch.setattr(sender, "_record_postgres_rate_result", record_result)
    await sender._drain_due(item_id=item_id)
    assert provider.sent == []
    assert (await state.get_outbox_item(item_id))["status"] == "failed"


@pytest.mark.asyncio
async def test_claim_takes_only_approved_items(state):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    assert await state.claim_outbox_item(item_id) is True
    assert await state.claim_outbox_item(item_id) is False  # already taken
    assert (await state.get_outbox_item(item_id))["status"] == "sending"
    # Nothing cancels an email that is already on its way.
    assert await state.cancel_pending_outbox_for_prospect(pid) == 0


@pytest.mark.asyncio
async def test_claim_rejects_another_environment(state):
    from rflow.state import StateManager

    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    other = StateManager(state.db_path, environment="demo")

    assert not await other.claim_outbox_item(item_id)
    assert (await state.get_outbox_item(item_id))["status"] == "approved"
    assert await state.claim_outbox_item(item_id)


@pytest.mark.asyncio
async def test_a_send_that_raises_has_unknown_delivery_and_is_not_retried(state):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)

    class BrokenProvider(FakeProvider):
        async def send_email(self, *a, **kw):
            raise OSError("connection reset")
    await make_sender(state, BrokenProvider())._drain_due()
    item = await state.get_outbox_item(item_id)
    # It may have gone out before the error, so it is never sent again.
    assert item["status"] == "unknown_delivery"
    assert "connection reset" in item["error"]


@pytest.mark.asyncio
async def test_an_email_stuck_sending_is_failed_after_a_while_never_resent(state):
    pid = await seed_prospect(state, status="contacted")
    stuck = await _approved(state, pid)
    fresh = await _approved(state, pid, step=3)
    await state.claim_outbox_item(stuck)
    await state.claim_outbox_item(fresh)
    long_ago = (datetime.now(UTC).replace(tzinfo=None)
                - timedelta(hours=1)).isoformat()
    async with state._connect() as db:  # backdate the claim (rFlow crashed)
        await db.execute("UPDATE outbox SET updated_at = ? WHERE id = ?", (long_ago, stuck))
        await db.commit()

    provider = FakeProvider()
    await make_sender(state, provider)._run_native()
    assert provider.sent == []
    stuck_item = await state.get_outbox_item(stuck)
    assert stuck_item["status"] == "failed"
    assert "Sent folder" in stuck_item["error"]
    # A claim this recent may be another sender's email in flight.
    assert (await state.get_outbox_item(fresh))["status"] == "sending"


@pytest.mark.asyncio
async def test_the_send_uses_the_text_as_it_is_when_claimed(state, monkeypatch):
    # The queue is read once per cycle; the draft can be edited and
    # re-approved during the pacing pauses before its turn comes.
    pid = await seed_prospect(state, status="contacted")
    await _approved(state, pid)
    real_claim = state.claim_outbox_item

    async def edited_before_its_turn(item_id):
        await state.update_outbox_item(item_id, status="pending_review")
        assert await state.edit_outbox_draft(
            item_id, "edited subject", "Edited, plain note. Question?"
        ) == 1
        assert await state.approve_outbox(item_id) == 1
        return await real_claim(item_id)
    monkeypatch.setattr(state, "claim_outbox_item", edited_before_its_turn)

    provider = FakeProvider()
    await make_sender(state, provider)._drain_due()
    assert [(m["subject"], m["body"].split("\n\n")[0]) for m in provider.sent] == [
        ("edited subject", "Edited, plain note. Question?")]


async def _stuck_since(state, item_id, hours=1):
    await state.claim_outbox_item(item_id)
    long_ago = (datetime.now(UTC).replace(tzinfo=None)
                - timedelta(hours=hours)).isoformat()
    async with state._connect() as db:
        await db.execute("UPDATE outbox SET updated_at = ? WHERE id = ?", (long_ago, item_id))
        await db.commit()


@pytest.mark.asyncio
async def test_a_stuck_email_is_surfaced_even_while_sending_is_paused(state):
    pid = await seed_prospect(state, status="contacted")
    stuck = await _approved(state, pid)
    await _stuck_since(state, stuck)
    await state.set_setting("sending_paused", "bounce rate")
    await make_sender(state, FakeProvider())._run_native()
    assert (await state.get_outbox_item(stuck))["status"] == "failed"


@pytest.mark.asyncio
async def test_a_stuck_email_is_surfaced_even_with_no_mailbox_connected(state):
    pid = await seed_prospect(state, status="contacted")
    stuck = await _approved(state, pid)
    await _stuck_since(state, stuck)

    class Unconfigured(FakeProvider):
        def is_configured(self):
            return False
    await make_sender(state, Unconfigured())._run_native()
    assert (await state.get_outbox_item(stuck))["status"] == "failed"


@pytest.mark.asyncio
async def test_reject_never_touches_mail_already_sending_or_sent(state):
    pid = await seed_prospect(state, status="contacted")
    sending = await _approved(state, pid)
    await state.claim_outbox_item(sending)
    sent = await _approved(state, pid, step=3)
    await state.update_outbox_item(sent, status="sent")
    pending = await state.add_outbox_item(
        prospect_id=pid, to_email="contact1@example.test", subject="s", body="b",
        send_at=_now_iso(), campaign_id="c1", step=4)
    assert await state.reject_outbox_item(sending) == 0
    assert await state.reject_outbox_item(sent) == 0
    assert await state.reject_outbox_item(pending) == 1
    assert (await state.get_outbox_item(sending))["status"] == "sending"
    assert (await state.get_outbox_item(sent))["status"] == "sent"
    assert (await state.get_outbox_item(pending))["status"] == "rejected"


@pytest.mark.asyncio
async def test_claim_refuses_an_email_not_due_yet(state):
    # Rescheduled since the queue was read: it waits for its new time.
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    later = (datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)).isoformat()
    await state.update_outbox_item(item_id, send_at=later)
    assert await state.claim_outbox_item(item_id) is False
    assert (await state.get_outbox_item(item_id))["status"] == "approved"


@pytest.mark.asyncio
async def test_a_fresh_claim_is_never_swept_whatever_the_timestamp_format(state):
    pid = await seed_prospect(state, status="contacted")
    item_id = await _approved(state, pid)
    await state.claim_outbox_item(item_id)
    async with state._connect() as db:  # SQLite's own format: space, not 'T'
        await db.execute(
            "UPDATE outbox SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (item_id,))
        await db.commit()
    assert await state.fail_stale_sending_outbox() == 0
    assert (await state.get_outbox_item(item_id))["status"] == "sending"


@pytest.mark.asyncio
async def test_stale_recovery_is_scoped_to_its_environment(state):
    from rflow.state import StateManager

    other = StateManager(state.db_path, environment="demo")
    item = await state.add_outbox_item(
        prospect_id="fixture", to_email="one@example.test", subject="Fixture",
        body="Fictional note.", send_at="", status="sending",
    )
    other_item = await other.add_outbox_item(
        prospect_id="fixture", to_email="two@example.test", subject="Fixture",
        body="Fictional note.", send_at="", status="sending",
    )
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET updated_at='2000-01-01' WHERE id IN (?,?)", (item, other_item),
        )
        await db.commit()
    assert await state.fail_stale_sending_outbox() == 1
    assert (await state.get_outbox_item(item))["status"] == "failed"
    assert (await other.get_outbox_item(other_item))["status"] == "sending"


async def _unknown_delivery(state, item_id):
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO outbox_attempts
               (id,outbox_id,idempotency_key,status)
               VALUES (?,?,?,'unknown_delivery')""",
            ("attempt-" + item_id, item_id, "outbox:" + item_id),
        )
        await db.execute(
            """UPDATE outbox SET status='unknown_delivery',
               delivery_state='unknown_delivery' WHERE id=?""", (item_id,),
        )
        await db.commit()


@pytest.mark.asyncio
async def test_unknown_delivery_confirmed_not_sent_requires_fresh_approval(state):
    pid = await seed_prospect(state, status="contacted")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact@example.test", subject="Fixture",
        body="Fictional note.", send_at="", status="sending",
    )
    await _unknown_delivery(state, item_id)

    assert await state.reconcile_unknown_outbox_delivery(
        item_id, outcome="not_sent",
        evidence="Checked provider Sent folder; no matching message.", actor="fixture-operator",
    )
    assert (await state.get_outbox_item(item_id))["status"] == "pending_review"
    async with state._connect() as db:
        attempt = await (await db.execute(
            "SELECT status,error_code FROM outbox_attempts WHERE outbox_id=?", (item_id,),
        )).fetchone()
        action = await (await db.execute(
            "SELECT details_json FROM actions WHERE action_type='outbox_delivery_reconciled'",
        )).fetchone()
    assert tuple(attempt) == ("failed", "pre_send_released")
    audit = json.loads(action[0])
    assert audit["actor"] == "fixture-operator"
    assert "Checked provider Sent folder" in audit["evidence"]
    assert await state.approve_outbox(item_id) == 1
    assert await state.claim_outbox_item(item_id)
    assert not await state.reconcile_unknown_outbox_delivery(
        item_id, outcome="not_sent",
        evidence="Repeated check confirms no sent message.", actor="fixture-operator",
    )


@pytest.mark.asyncio
async def test_unknown_delivery_confirmed_sent_requires_provider_evidence(state):
    pid = await seed_prospect(state, status="new")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact@example.test", subject="Fixture",
        body="Fictional note.", send_at="", status="sending",
    )
    await _unknown_delivery(state, item_id)

    with pytest.raises(ValueError, match="timezone-aware"):
        await state.reconcile_unknown_outbox_delivery(
            item_id, outcome="sent", evidence="Provider Sent folder checked and matched.",
            actor="fixture-operator", provider_message_id="provider-id",
            sent_at="2026-01-03T00:00:00",
        )
    assert (await state.get_outbox_item(item_id))["status"] == "unknown_delivery"
    assert await state.reconcile_unknown_outbox_delivery(
        item_id, outcome="sent", evidence="Provider Sent folder checked and matched.",
        actor="fixture-operator", provider_message_id="<provider@example.test>",
        sent_at="2026-01-03T00:00:00+00:00",
    )
    assert not await state.reconcile_unknown_outbox_delivery(
        item_id, outcome="sent", evidence="Provider Sent folder checked and matched.",
        actor="fixture-operator", provider_message_id="<provider@example.test>",
        sent_at="2026-01-03T00:00:00+00:00",
    )
    assert (await state.get_outbox_item(item_id))["status"] == "sent"
    async with state._connect() as db:
        attempt = await (await db.execute(
            "SELECT status,provider_message_id,error_code FROM outbox_attempts WHERE outbox_id=?",
            (item_id,),
        )).fetchone()
        status = await (await db.execute(
            "SELECT status FROM prospects WHERE id=?", (pid,),
        )).fetchone()
    assert tuple(attempt) == ("sent", "<provider@example.test>", "operator_reconciled_sent")
    assert status[0] == "contacted"


@pytest.mark.asyncio
async def test_unknown_followup_delivery_reconciliation_records_sent_outcome(state):
    pid = await seed_prospect(state, status="contacted")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact@example.test", subject="Follow-up",
        body="Fictional follow-up.", send_at="", kind="followup", status="sending",
    )
    await _unknown_delivery(state, item_id)

    assert await state.reconcile_unknown_outbox_delivery(
        item_id, outcome="sent", evidence="Provider Sent folder checked and matched.",
        actor="fixture-operator", provider_message_id="<followup@example.test>",
        sent_at="2026-01-03T00:00:00+00:00",
    )
    assert (await state.get_outbox_item(item_id))["status"] == "sent"
    async with state._connect() as db:
        prospect = await (await db.execute(
            "SELECT status FROM prospects WHERE id=?", (pid,),
        )).fetchone()
    assert prospect[0] == "contacted"


@pytest.mark.asyncio
async def test_unknown_delivery_requires_current_environment_and_attempt(state):
    pid = await seed_prospect(state, status="contacted")
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email="contact@example.test", subject="Fixture",
        body="Fictional note.", send_at="", status="sending",
    )
    await _unknown_delivery(state, item_id)
    with pytest.raises(ValueError, match="12-1000"):
        await state.reconcile_unknown_outbox_delivery(
            item_id, outcome="not_sent", evidence="short", actor="fixture-operator",
        )
    assert (await state.get_outbox_item(item_id))["status"] == "unknown_delivery"

    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox_attempts SET status='claimed' WHERE outbox_id=?", (item_id,),
        )
        await db.commit()
    assert not await state.reconcile_unknown_outbox_delivery(
        item_id, outcome="not_sent",
        evidence="Checked provider Sent folder; no matching message.", actor="fixture-operator",
    )
    other_environment = type(state)(state.db_path, environment="demo")
    assert not await other_environment.reconcile_unknown_outbox_delivery(
        item_id, outcome="not_sent",
        evidence="Checked provider Sent folder; no matching message.", actor="fixture-operator",
    )
    assert (await state.get_outbox_item(item_id))["status"] == "unknown_delivery"
