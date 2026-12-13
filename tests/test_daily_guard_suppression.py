"""Daily sending guard (v59) + per-contact comm-state (v60) tests.

Covers the hard Europe/Prague schedule (Sat 15, Sun 15, Mon 20, Tue 25,
Wed onward 30; no rollover, no auto-increase), atomic reservation under
concurrency, idempotent retry, definite-vs-uncertain provider outcomes,
and stop-on-reply suppression across classifications and campaigns.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from rflow.daily_guard import DailySendingGuard, limit_for_date, prague_date_for
from rflow.imap_reply import ReplyProcessor
from rflow.integrations.mail_provider import SendResult
from rflow.send_gateway import SendDecision, SendGateway
from rflow.state import StateManager

PRAGUE = ZoneInfo("Europe/Prague")
ANCHOR = date(2026, 12, 12)


def at(day: date, hour: int = 10) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=PRAGUE)


def make_config(max_daily_sends: int = 30):
    return SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(
            provider="smtp", max_daily_sends=max_daily_sends, max_hourly_sends=60,
            require_approval=False, followup_daily_limit=10,
            send_window=SimpleNamespace(start="00:00", end="23:59", timezone="Europe/Prague"),
            warmup=SimpleNamespace(enabled=False),
        )),
        compliance=SimpleNamespace(czech_outreach=SimpleNamespace(enabled=False)),
        operator=SimpleNamespace(authority="owner"),
    )


class FakeProvider:
    name = "fake_smtp"

    def __init__(self, result=None, raises=None):
        self.result = result or SendResult(ok=True, message_id="<fake-1@x>")
        self.raises = raises
        self.calls = []

    async def send_email(self, to_email, subject, body, **kwargs):
        self.calls.append(to_email)
        if self.raises is not None:
            raise self.raises
        return self.result


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "daily.db")


@pytest_asyncio.fixture()
async def state(db_path):
    sm = StateManager(db_path=db_path)
    await sm.init_db()
    return sm


async def seed_outbox(state, email, *, kind="followup", step=2, campaign_id="c1",
                      status="approved"):
    from rflow.state import Prospect
    existing = await state.get_prospect_by_email(email)
    if existing:
        pid = existing.id
    else:
        pid = await state.add_prospect(Prospect(email=email, company="Acme s.r.o.", email_status="verified", email_verified=True))
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email=email, kind=kind, step=step,
        subject="Re: spolupráce", body="Dobrý den, navazujeme…",
        status=status, campaign_id=campaign_id,
        send_at=datetime.now(UTC).replace(tzinfo=None).isoformat(),
    )
    return pid, oid


async def claim(state, oid):
    await state.update_outbox_item(oid, status="sending")


# ── Schedule ───────────────────────────────────────────────────────────────

def test_schedule_boundaries_and_no_rollover():
    assert limit_for_date("2026-12-12") == 15  # Sat
    assert limit_for_date("2026-12-13") == 15  # Sun
    assert limit_for_date("2026-12-14") == 20  # Mon
    assert limit_for_date("2026-12-15") == 25  # Tue
    assert limit_for_date("2026-12-16") == 30  # Wed
    assert limit_for_date("2027-06-01") == 30  # permanent ceiling
    # No rollover: limits are pure calendar functions, unused Sat slots
    # never raise Sunday/Monday.
    assert limit_for_date("2026-12-13") == 15
    assert limit_for_date("2026-12-14") == 20


def test_schedule_hard_cap_never_above_30():
    bloated = {"anchor": "2026-12-12", "ramp": [99], "permanent": 99}
    assert limit_for_date("2026-12-12", bloated) == 30
    assert limit_for_date("2026-12-20", bloated) == 30


def test_prague_midnight_boundary():
    # 22:30 UTC on Dec 12 is still Dec 12 in Prague (CET, UTC+1)…
    assert prague_date_for(datetime(2026, 12, 12, 22, 30, tzinfo=UTC)) == date(2026, 12, 12)
    # …but 23:30 UTC is already Dec 13 in Prague.
    assert prague_date_for(datetime(2026, 12, 12, 23, 30, tzinfo=UTC)) == date(2026, 12, 13)
    # Summer CEST (UTC+2): 22:30 UTC Jun 30 is Jul 1 in Prague.
    assert prague_date_for(datetime(2026, 6, 30, 22, 30, tzinfo=UTC)) == date(2026, 7, 1)


def test_guard_concurrent_reservations_never_exceed_limit(db_path):
    guard = DailySendingGuard(db_path)
    now = at(ANCHOR)

    def attempt(i):
        return guard.reserve(recipient=f"user{i}@example.com", kind="sequence",
                             step=1, now=now)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(40)))
    allowed = [r for r in results if r.allowed]
    assert len(allowed) == 15
    assert len({r.reservation_id for r in allowed}) == 15
    stats = guard.stats(now=now)
    assert stats["used"] == 15 and stats["available"] == 0
    assert stats["rejected"] == 25


def test_guard_persistence_across_instances(db_path):
    first = DailySendingGuard(db_path)
    now = at(ANCHOR)
    r = first.reserve(recipient="a@example.com", idempotency_key="k1", now=now)
    assert r.allowed
    first.mark_sending(r.reservation_id)
    first.mark_sent(r.reservation_id, "<m1>")
    second = DailySendingGuard(db_path)  # simulated process restart
    stats = second.stats(now=now)
    assert stats["sent"] == 1 and stats["used"] == 1
    row = second.get_reservation(r.reservation_id)
    assert row["state"] == "sent" and row["provider_message_id"] == "<m1>"


def test_guard_idempotent_retry_and_definite_release(db_path):
    guard = DailySendingGuard(
        db_path, schedule={"anchor": "2026-12-12", "ramp": [2], "permanent": 2})
    now = at(ANCHOR)
    r1 = guard.reserve(recipient="a@example.com", idempotency_key="k1", now=now)
    r2 = guard.reserve(recipient="a@example.com", idempotency_key="k1", now=now)
    assert r1.allowed and r2.allowed and r2.existing
    assert r2.reservation_id == r1.reservation_id
    assert guard.count_for_date(ANCHOR) == 1  # no double count

    # Definite failure frees the slot; the same key may then reserve again.
    assert guard.release(r1.reservation_id, failure_certainty="definite")
    assert guard.count_for_date(ANCHOR) == 0
    r3 = guard.reserve(recipient="a@example.com", idempotency_key="k1", now=now)
    assert r3.allowed and not r3.existing
    assert r3.reservation_id != r1.reservation_id


def test_guard_uncertain_outcome_retains_slot(db_path):
    guard = DailySendingGuard(
        db_path, schedule={"anchor": "2026-12-12", "ramp": [1], "permanent": 1})
    now = at(ANCHOR)
    r = guard.reserve(recipient="a@example.com", idempotency_key="k1", now=now)
    assert r.allowed
    guard.mark_sending(r.reservation_id)
    assert guard.release(r.reservation_id, uncertain=True)
    stats = guard.stats(now=now)
    assert stats["used"] == 1 and stats["sending"] == 1
    # The retained slot blocks the next send today…
    denied = guard.reserve(recipient="b@example.com", idempotency_key="k2", now=now)
    assert not denied.allowed and denied.reason == "daily_limit"
    # …and a sent reservation can never be released back.
    r2 = guard.reserve(recipient="a@example.com", idempotency_key="k3",
                       now=at(ANCHOR + timedelta(days=1)))
    # (next-day reservation above used permanent 1 for Dec 13; release it)
    guard.mark_sent(r2.reservation_id, "<m>")
    assert not guard.release(r2.reservation_id, failure_certainty="definite")
    assert guard.get_reservation(r2.reservation_id)["state"] == "sent"


@pytest.mark.asyncio
async def test_guard_settings_override_and_alias(state):
    await state.set_setting(
        "daily_sending_schedule",
        '{"anchor": "2026-12-12", "ramp": [3], "permanent": 4}')
    guard = DailySendingGuard(state)
    assert guard.limit_for_date(ANCHOR) == 3
    assert guard.limit_for_date(ANCHOR + timedelta(days=5)) == 4


# ── Comm-state (v60) ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_auto_reply_does_not_suppress_followups(state):
    await state.record_outbound_sent("Contact@Example.com", contact_id="c1")
    assert await state.record_reply_event(" contact@example.com ", "auto_reply")
    row = await state.get_contact_suppression("contact@example.com")
    assert row["state"] == "ACTIVE"
    assert row["reply_status"] == "auto_reply"
    assert not row["followup_suppressed"]
    assert not row["first_reply_received_at"]
    assert not await state.is_followup_suppressed("contact@example.com")
    assert not await state.is_contact_suppressed("contact@example.com")


@pytest.mark.asyncio
async def test_genuine_reply_suppresses_irreversibly(state):
    await state.record_outbound_sent("a@example.com")
    await state.record_reply_event("A@Example.com", "genuine")
    row = await state.get_contact_suppression("a@example.com")
    assert row["state"] == "REPLIED" and row["followup_suppressed"] == 1
    assert row["reply_status"] == "genuine"
    assert row["first_reply_received_at"] and row["last_reply_received_at"]
    assert await state.is_followup_suppressed("a@example.com")
    # Irreversible: neither ACTIVE resets nor a later auto-reply downgrades.
    assert not await state.set_contact_suppression("a@example.com", "ACTIVE")
    await state.record_reply_event("a@example.com", "auto_reply")
    row = await state.get_contact_suppression("a@example.com")
    assert row["state"] == "REPLIED" and row["followup_suppressed"] == 1


@pytest.mark.asyncio
async def test_bounce_and_unsubscribe_suppress(state):
    await state.record_reply_event("bounce@example.com", "bounce")
    row = await state.get_contact_suppression("bounce@example.com")
    assert row["state"] == "BOUNCED" and row["followup_suppressed"] == 1
    assert await state.is_followup_suppressed("bounce@example.com")

    await state.record_reply_event("stop@example.com", "unsubscribe")
    row = await state.get_contact_suppression("stop@example.com")
    assert row["state"] == "UNSUBSCRIBED" and row["followup_suppressed"] == 1
    assert await state.is_followup_suppressed("stop@example.com")


@pytest.mark.asyncio
async def test_uncertain_inbound_fails_safe_until_reviewed(state):
    await state.record_reply_event("maybe@example.com", "uncertain")
    row = await state.get_contact_suppression("maybe@example.com")
    assert row["state"] == "UNCERTAIN" and row["followup_suppressed"] == 1
    assert await state.is_followup_suppressed("maybe@example.com")
    # Explicit operator review back to ACTIVE clears the fail-safe.
    assert await state.set_contact_suppression("maybe@example.com", "ACTIVE")
    assert not await state.is_followup_suppressed("maybe@example.com")


@pytest.mark.asyncio
async def test_outbound_sent_stamps_first_and_last(state):
    await state.record_outbound_sent("x@example.com", sent_at="2026-12-01T09:00:00")
    await state.record_outbound_sent("x@example.com", sent_at="2026-12-05T09:00:00")
    row = await state.get_contact_suppression("x@example.com")
    assert row["first_outreach_sent_at"] == "2026-12-01T09:00:00"
    assert row["last_outbound_sent_at"] == "2026-12-05T09:00:00"
    assert row["state"] == "ACTIVE"


def test_reply_processor_classification():
    processor = ReplyProcessor()
    auto = processor.process_reply(
        imap_message_id="1", in_reply_to="<m1>", references="",
        sender_header="a@example.com", subject="Re: hi",
        body="I am out of office until Monday.",
        known_message_ids={"m1": "contact-1"},
        headers={"Auto-Submitted": "auto-replied"})
    assert auto["classification"] == "auto_reply"
    processor2 = ReplyProcessor()
    genuine = processor2.process_reply(
        imap_message_id="2", in_reply_to="<m1>", references="",
        sender_header="a@example.com", subject="Re: hi",
        body="Thanks, please send pricing.",
        known_message_ids={"m1": "contact-1"})
    assert genuine["classification"] == "genuine"


# ── Gateway integration ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_gateway_enforces_real_today_limit_when_filled(state):
    """Fill the actual current Prague quota via a tiny schedule override."""
    config = make_config(max_daily_sends=30)
    today = prague_date_for()
    guard = DailySendingGuard(
        state, config=config,
        schedule={"anchor": today.isoformat(), "ramp": [1], "permanent": 1})
    r = guard.reserve(recipient="filler@example.com", kind="sequence", step=1)
    assert r.allowed
    guard.mark_sent(r.reservation_id, "<fill>")
    provider = FakeProvider()
    gateway = SendGateway(state, config, provider=provider, daily_guard=guard)
    _, oid = await seed_outbox(state, "victim@example.com", kind="sequence", step=1)
    await claim(state, oid)
    envelope = await gateway.send(
        "victim@example.com", "s", "b", outbox_id=oid, kind="sequence", step=1)
    assert envelope.decision == SendDecision.BLOCKED_DAILY_LIMIT
    assert provider.calls == []
    assert (await state.get_outbox_item(oid))["status"] == "approved"
    assert guard.stats()["rejected"] == 1


@pytest.mark.asyncio
async def test_gateway_definite_provider_failure_releases_slot(state):
    config = make_config()
    provider = FakeProvider(result=SendResult(ok=False, error="550 no such user"))
    gateway = SendGateway(state, config, provider=provider)
    env = await gateway.send("a@example.com", "s", "b",
                             idempotency_key="def-1", kind="sequence", step=1)
    assert not env.ok and not env.uncertain
    stats = await gateway.daily_stats()
    assert stats["used"] == 0  # slot freed
    # A subsequent send is allowed.
    provider.result = SendResult(ok=True, message_id="<ok@x>")
    env2 = await gateway.send("a@example.com", "s", "b",
                              idempotency_key="def-2", kind="sequence", step=1)
    assert env2.ok


@pytest.mark.asyncio
async def test_gateway_uncertain_provider_outcome_keeps_slot(state):
    config = make_config()
    provider = FakeProvider(
        result=SendResult(ok=False, error="timeout after DATA", uncertain=True))
    gateway = SendGateway(state, config, provider=provider)
    env = await gateway.send("a@example.com", "s", "b",
                             idempotency_key="unc-1", kind="sequence", step=1)
    assert not env.ok and env.uncertain
    stats = await gateway.daily_stats()
    assert stats["sending"] == 1 and stats["used"] == 1

    raising = FakeProvider(raises=OSError("connection dropped mid-DATA"))
    gateway2 = SendGateway(state, config, provider=raising)
    env2 = await gateway2.send("b@example.com", "s", "b",
                               idempotency_key="unc-2", kind="sequence", step=1)
    assert not env2.ok and env2.uncertain
    stats2 = await gateway2.daily_stats()
    assert stats2["sending"] == 2


@pytest.mark.asyncio
async def test_gateway_records_outbound_comm_state(state):
    gateway = SendGateway(state, make_config(), provider=FakeProvider())
    env = await gateway.send("New@Example.com", "s", "b",
                             idempotency_key="out-1", kind="sequence", step=1)
    assert env.ok
    row = await state.get_contact_suppression("new@example.com")
    assert row["state"] == "ACTIVE"
    assert row["first_outreach_sent_at"] and row["last_outbound_sent_at"]
    first_stamp = row["first_outreach_sent_at"]


@pytest.mark.asyncio
async def test_reply_race_blocks_followup_but_allows_conversational_reply(state):
    """A reply landed after claim but before send stops the follow-up;
    answering that reply (kind=reply) remains possible; other campaigns too."""
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    _, oid = await seed_outbox(state, "race@example.com", kind="followup", step=2)
    await claim(state, oid)
    # The race: contact replies at 09:59, follow-up fires at 10:00.
    await state.record_contact_reply("Race@Example.com")
    env = await gateway.send("race@example.com", "s", "b", outbox_id=oid,
                             kind="followup", step=2)
    assert env.decision == SendDecision.BLOCKED_SUPPRESSED
    assert provider.calls == []

    # Second campaign, same contact: also blocked.
    pid2, oid2 = await seed_outbox(state, "race@example.com", kind="sequence",
                                   step=3, campaign_id="c2")
    await claim(state, oid2)
    env2 = await gateway.send("race@example.com", "s", "b", outbox_id=oid2,
                              kind="sequence", step=3)
    assert env2.decision == SendDecision.BLOCKED_SUPPRESSED
    assert provider.calls == []

    # A conversational reply to their message is still sendable (and counted).
    _, oid3 = await seed_outbox(state, "race@example.com", kind="reply", step=1)
    await claim(state, oid3)
    env3 = await gateway.send("race@example.com", "s", "b", outbox_id=oid3,
                              kind="reply", step=1)
    assert env3.ok
    assert provider.calls == ["race@example.com"]


@pytest.mark.asyncio
async def test_unsubscribe_blocks_even_replies(state):
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    await state.record_reply_event("stop@example.com", "unsubscribe")
    env = await gateway.send("stop@example.com", "s", "b", kind="reply", step=1)
    assert env.decision == SendDecision.BLOCKED_SUPPRESSED
    assert provider.calls == []


@pytest.mark.asyncio
async def test_warmup_kind_counts_toward_daily_limit(state):
    config = make_config()
    today = prague_date_for()
    guard = DailySendingGuard(
        state, config=config,
        schedule={"anchor": today.isoformat(), "ramp": [1], "permanent": 1})
    provider = FakeProvider()
    gateway = SendGateway(state, config, provider=provider, daily_guard=guard)
    env1 = await gateway.send("warm@example.com", "s", "b", kind="warmup", step=1,
                              idempotency_key="w1")
    assert env1.ok
    env2 = await gateway.send("warm2@example.com", "s", "b", kind="warmup", step=1,
                              idempotency_key="w2")
    assert env2.decision == SendDecision.BLOCKED_DAILY_LIMIT
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_normalization_case_and_whitespace(state):
    await state.record_contact_reply("  MixedCase@Example.COM ")
    assert await state.is_followup_suppressed("mixedcase@example.com")
    assert await state.is_contact_replied("MIXEDCASE@example.com")
