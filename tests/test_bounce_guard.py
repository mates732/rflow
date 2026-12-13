"""Bounce guard hardening tests (production audit 2026-12-12).

Covers: hard/soft classification consequences, delay-DSN exclusion,
duplicate DSN dedup in the 30-day rate, rolling-window boundaries,
generic-suppression bridging at the gateway, the DB sending pause
(fail-closed, persistent, daily-slot-safe), sender early-exit,
suppressed-contact rediscovery, and uncertain provider outcomes
(never counted as bounces).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from rflow.integrations.mail_provider import InboundMessage, SendResult
from rflow.send_gateway import SendDecision, SendGateway
from tests.test_outbox_native import (  # noqa: F401  (state fixture reused)
    FakeProvider,
    make_handler,
    make_sender,
    seed_prospect,
    state,
)


def _now_iso():
    return datetime.now(UTC).replace(tzinfo=None).isoformat()


def _dsn(provider_id, body, *, in_reply_to="<orig@rflow-owner.example>",
         subject="Undelivered Mail Returned to Sender"):
    return InboundMessage(
        provider_id=provider_id, from_email="user5@firma47.eu",
        subject=subject, body=body, in_reply_to=in_reply_to,
        message_id=f"<{provider_id}@zohomail.eu>", is_bounce=True)


async def _sent_item(state, pid, email, *, message_id="", campaign="c1"):
    item_id = await state.add_outbox_item(
        prospect_id=pid, to_email=email, subject="s", body="b",
        send_at=_now_iso(), status="approved", campaign_id=campaign, step=1)
    await state.update_outbox_item(
        item_id, status="sent", message_id=message_id, sent_at=_now_iso())
    return item_id


@pytest.mark.asyncio
async def test_hard_bounce_fallback_match_suppresses_durably(state):
    """550 NXDOMAIN with no stored Message-ID: recipient fallback must
    still mark invalid + write BOTH suppression stores."""
    pid = await seed_prospect(state, email="majitel@dead-domain.cz", status="contacted")
    await _sent_item(state, pid, "majitel@dead-domain.cz")  # message_id=''
    handler = make_handler(state, FakeProvider())
    await handler._handle_bounce(_dsn(
        "b-hard",
        "majitel@dead-domain.cz, ERROR CODE :550 - 5.4.4 DNS error:NXDOMAIN. "
        "Domain not found : dead-domain.cz"))

    prospect = await state.get_prospect(pid)
    assert prospect.email_status == "invalid"
    assert await state.is_suppressed("majitel@dead-domain.cz") is not None
    row = await state.get_contact_suppression("majitel@dead-domain.cz")
    assert row["state"] == "BOUNCED" and row["followup_suppressed"] == 1
    feedback = await state.recent_delivery_feedback()
    assert feedback["hard_bounces"] == 1 and feedback["bounces"] == 1


@pytest.mark.asyncio
async def test_soft_bounce_uncertain_not_invalid(state):
    """421 4.4.1 host unreachable: temporary class — prospect NOT marked
    invalid, but follow-ups suppressed via UNCERTAIN comm-state."""
    pid = await seed_prospect(state, email="info@unreachable.cz", status="contacted")
    await _sent_item(state, pid, "info@unreachable.cz", message_id="<orig@rflow-owner.example>")
    handler = make_handler(state, FakeProvider())
    await handler._handle_bounce(_dsn(
        "b-soft",
        "info@unreachable.cz, ERROR CODE :421 - 4.4.1 Host not reachable."))

    prospect = await state.get_prospect(pid)
    assert prospect.email_status == "verified"
    assert await state.is_suppressed("info@unreachable.cz") is None
    row = await state.get_contact_suppression("info@unreachable.cz")
    assert row["state"] == "UNCERTAIN" and row["followup_suppressed"] == 1
    feedback = await state.recent_delivery_feedback()
    assert feedback["soft_bounces"] == 1 and feedback["hard_bounces"] == 0


@pytest.mark.asyncio
async def test_delay_dsn_is_not_a_bounce(state):
    """Delay warning + final DSN for ONE delivery count once (hard)."""
    pid = await seed_prospect(state, email="info@slow.cz", status="contacted")
    await _sent_item(state, pid, "info@slow.cz", message_id="<orig@rflow-owner.example>")
    handler = make_handler(state, FakeProvider())
    await handler._handle_bounce(_dsn(
        "b-delay",
        "THIS IS A WARNING MESSAGE ONLY.\n"
        "Message will be retried for 4 more day(s)\n[info@slow.cz]",
        subject="Mail Delivery Status Notification (Delay)"))
    feedback = await state.recent_delivery_feedback()
    assert feedback["bounces"] == 0
    assert await state.get_setting("bounce_count") in (None, "0", 0, "")
    assert await state.get_setting("sending_paused") in (None, "")

    await handler._handle_bounce(_dsn(
        "b-final", "info@slow.cz, ERROR CODE :550 - 5.1.1 User unknown"))
    feedback = await state.recent_delivery_feedback()
    assert feedback["bounces"] == 1 and feedback["hard_bounces"] == 1


@pytest.mark.asyncio
async def test_duplicate_final_dsn_counted_once(state):
    """Repeated polling/reprocessing of the same DSN (same original
    Message-ID) must not inflate the bounce numerator."""
    pid = await seed_prospect(state, email="info@dup.cz", status="contacted")
    await _sent_item(state, pid, "info@dup.cz", message_id="<orig@rflow-owner.example>")
    handler = make_handler(state, FakeProvider())
    msg = _dsn("b-dup", "info@dup.cz, ERROR CODE :550 - 5.1.1 User unknown")
    await handler._handle_bounce(msg)
    await handler._handle_bounce(msg)
    feedback = await state.recent_delivery_feedback()
    assert feedback["bounces"] == 1
    assert feedback["hard_bounces"] == 1


@pytest.mark.asyncio
async def test_rolling_window_boundaries(state):
    """Events older than 30 days count in neither numerator nor
    denominator; events inside the window do."""
    pid = await seed_prospect(state, email="info@window.cz", status="contacted")
    old_sent = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    new_sent = (datetime.now(UTC) - timedelta(days=29)).isoformat()
    for sent_at, campaign in ((old_sent, "old"), (new_sent, "new")):
        oid = await state.add_outbox_item(
            prospect_id=pid, to_email="info@window.cz", subject="s", body="b",
            send_at=_now_iso(), status="approved", campaign_id=campaign, step=1)
        await state.update_outbox_item(oid, status="sent", sent_at=sent_at)
    conn = sqlite3.connect(state.db_path)
    for days, cls in ((31, "hard"), (29, "soft")):
        stamp = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO actions (id, action_type, agent, details_json, created_at) "
            "VALUES (?, 'bounce', 'handler', ?, ?)",
            (uuid.uuid4().hex, json.dumps({"bounce_class": cls}), stamp))
    conn.commit()
    conn.close()
    feedback = await state.recent_delivery_feedback(window_days=30)
    assert feedback["sent"] == 1
    assert feedback["bounces"] == 1 and feedback["soft_bounces"] == 1
    assert feedback["hard_bounces"] == 0


def _gateway_config():
    return SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(
            provider="smtp", max_daily_sends=30, max_hourly_sends=60,
            require_approval=False, followup_daily_limit=10,
            send_window=SimpleNamespace(start="00:00", end="23:59", timezone="Europe/Prague"),
            warmup=SimpleNamespace(enabled=False),
        )),
        compliance=SimpleNamespace(czech_outreach=SimpleNamespace(enabled=False)),
        operator=SimpleNamespace(authority="owner"),
    )


class RecordingProvider:
    name = "fake"

    def __init__(self, raises=None):
        self.calls = []
        self.raises = raises

    def is_configured(self):
        return True

    async def send_email(self, to_email, subject, body, **kwargs):
        self.calls.append(to_email)
        if self.raises is not None:
            raise self.raises
        return SendResult(ok=True, message_id="<gw-1@x>")


@pytest.mark.asyncio
async def test_generic_suppression_alone_blocks_gateway(state):
    """Address suppressed only in the generic table (handler bounce
    path) is blocked at the gateway even with no comm-state row."""
    await state.add_suppression("address", "gone@example.com", "bounced", "bounce")
    assert await state.get_contact_suppression("gone@example.com") is None
    assert await state.is_contact_suppressed("gone@example.com") is True
    provider = RecordingProvider()
    gateway = SendGateway(state, _gateway_config(), provider=provider)
    env = await gateway.send("gone@example.com", "s", "b", kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_SUPPRESSED
    assert provider.calls == []


@pytest.mark.asyncio
async def test_suppressed_contact_rediscovery_blocked(state):
    """A hard-bounced address re-imported as a fresh prospect (Scout
    rediscovery) still cannot be sent to."""
    from rflow.state import Prospect
    pid = await seed_prospect(state, email="rediscover@example.com", status="contacted")
    await _sent_item(state, pid, "rediscover@example.com", message_id="<orig@rflow-owner.example>")
    handler = make_handler(state, FakeProvider())
    await handler._handle_bounce(_dsn(
        "b-redisc", "rediscover@example.com, ERROR CODE :550 - 5.4.1 rejected"))
    # Simulate rediscovery + re-verification: even if the address is
    # (wrongly) flipped back to 'verified', durable suppression must
    # still block the send. add_prospect dedups to the existing row.
    existing_id = await state.add_prospect(Prospect(
        email="Rediscover@Example.com", company="Again s.r.o.",
        email_status="verified", email_verified=True))
    await state.update_prospect_email(existing_id, "rediscover@example.com", "verified")
    provider = RecordingProvider()
    gateway = SendGateway(state, _gateway_config(), provider=provider)
    env = await gateway.send("rediscover@example.com", "s", "b", kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_SUPPRESSED
    assert provider.calls == []


@pytest.mark.asyncio
async def test_sending_paused_blocks_gateway_and_spares_daily_slot(state):
    pid = await seed_prospect(state, email="paused@example.com", status="contacted")
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email="paused@example.com", subject="s", body="b",
        send_at=_now_iso(), status="approved", campaign_id="c1", step=1)
    await state.update_outbox_item(oid, status="sending")
    await state.set_setting("sending_paused", "30-day bounce rate 5/45 exceeded 5%")
    provider = RecordingProvider()
    gateway = SendGateway(state, _gateway_config(), provider=provider)
    env = await gateway.send("paused@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_KILL_SWITCH
    assert env.reason == "sending_paused"
    assert provider.calls == []
    # Deferred, not failed; and no daily slot was consumed.
    assert (await state.get_outbox_item(oid))["status"] == "approved"
    assert gateway.daily_guard.stats()["used"] == 0


@pytest.mark.asyncio
async def test_pause_persists_across_restart(state, tmp_path):
    """Bounce-guard state survives a simulated worker restart (new
    StateManager on the same DB file)."""
    from rflow.state import StateManager
    await state.set_setting("sending_paused", "bounce guard engaged")
    await state.set_setting("bounce_count", "5")
    reopened = StateManager(db_path=state.db_path)
    await reopened.init_db()
    assert await reopened.get_setting("sending_paused") == "bounce guard engaged"
    assert await reopened.get_setting("bounce_count") == "5"


@pytest.mark.asyncio
async def test_sender_run_exits_early_when_paused(state):
    await state.set_setting("sending_paused", "bounce guard engaged")
    provider = FakeProvider()
    sender = make_sender(state, provider)
    await sender.run()
    assert provider.sent == []


@pytest.mark.asyncio
async def test_uncertain_outcome_is_not_a_bounce(state):
    """Provider exception after acceptance: daily slot retained, but no
    bounce is recorded (uncertain ≠ bounced)."""
    pid = await seed_prospect(state, email="uncertain@example.com", status="contacted")
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email="uncertain@example.com", subject="s", body="b",
        send_at=_now_iso(), status="approved", campaign_id="c1", step=1)
    await state.update_outbox_item(oid, status="sending")
    provider = RecordingProvider(raises=ConnectionError("timeout after DATA"))
    gateway = SendGateway(state, _gateway_config(), provider=provider)
    env = await gateway.send("uncertain@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.ok is False and getattr(env, "uncertain", False) is True
    feedback = await state.recent_delivery_feedback()
    assert feedback["bounces"] == 0
    # Slot retained (conservative), never silently counted as delivered.
    assert gateway.daily_guard.stats()["used"] == 1


@pytest.mark.asyncio
async def test_bounce_stats_failure_fails_closed(state, monkeypatch):
    pid = await seed_prospect(state, email="failclosed@example.com", status="contacted")
    await _sent_item(state, pid, "failclosed@example.com")

    async def _boom(window_days=30):
        raise RuntimeError("db gone")

    monkeypatch.setattr(state, "recent_delivery_feedback", _boom)
    handler = make_handler(state, FakeProvider())
    await handler._handle_bounce(_dsn(
        "b-fc", "failclosed@example.com, ERROR CODE :550 - 5.1.1 no"))
    reason = await state.get_setting("sending_paused")
    assert reason and "failing closed" in reason


# ── Verified-address gate (send_to_risky lockdown) ────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("estatus", ["risky", "guess", "invalid", "unknown", ""])
async def test_unverified_statuses_blocked_at_gateway(state, estatus):
    await seed_prospect(state, email=f"u-{estatus or 'empty'}@example.com",
                        status="queued", estatus=estatus or "guess")
    if estatus == "":
        # seed_prospect maps '' -> guess; force the raw empty state too
        pid = (await state.get_prospect_by_email(f"u-empty@example.com")).id
        await state.update_prospect_email(pid, "u-empty@example.com", "")
    email = f"u-{estatus or 'empty'}@example.com"
    provider = RecordingProvider()
    gateway = SendGateway(state, _gateway_config(), provider=provider)
    env = await gateway.send(email, "s", "b", kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_GATE
    assert env.reason == "unverified_email"
    assert provider.calls == []
    assert gateway.daily_guard.stats()["used"] == 0


@pytest.mark.asyncio
async def test_verified_status_allowed_at_gateway(state):
    await seed_prospect(state, email="ok@example.com", status="queued", estatus="verified")
    provider = RecordingProvider()
    gateway = SendGateway(state, _gateway_config(), provider=provider)
    env = await gateway.send("ok@example.com", "s", "b", kind="sequence", step=1)
    assert env.ok and provider.calls == ["ok@example.com"]


@pytest.mark.asyncio
async def test_reply_kind_exempt_from_verified_gate(state):
    """Answering inbound mail is not cold outreach: a reply to a risky
    address that wrote to us still goes through (suppression and daily
    limits still apply)."""
    await seed_prospect(state, email="wrote-us@example.com", status="contacted", estatus="risky")
    provider = RecordingProvider()
    gateway = SendGateway(state, _gateway_config(), provider=provider)
    env = await gateway.send("wrote-us@example.com", "Re: hi", "thanks",
                             kind="reply", step=1)
    assert env.ok and provider.calls == ["wrote-us@example.com"]


@pytest.mark.asyncio
async def test_feedback_scopes_both_sides_to_environment(state):
    """Test-environment bounces/sends never pollute production stats —
    numerator and denominator are scoped identically (v63)."""
    pid = await seed_prospect(state, email="env@example.com", status="contacted")
    await _sent_item(state, pid, "env@example.com")
    conn = sqlite3.connect(state.db_path)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    # Same-shape bounce in the TEST environment must be ignored.
    conn.execute(
        "INSERT INTO actions (id, action_type, agent, details_json, created_at, environment) "
        "VALUES (?, 'bounce', 'handler', ?, ?, 'test')",
        (uuid.uuid4().hex, json.dumps({"bounce_class": "hard",
                                       "original_message_id": "<test-only@x>"}), stamp))
    conn.execute(
        "INSERT INTO actions (id, action_type, agent, details_json, created_at, environment) "
        "VALUES (?, 'bounce', 'handler', ?, ?, 'production')",
        (uuid.uuid4().hex, json.dumps({"bounce_class": "soft",
                                       "original_message_id": "<prod@x>"}), stamp))
    conn.commit()
    conn.close()
    feedback = await state.recent_delivery_feedback(window_days=30)
    assert feedback["bounces"] == 1 and feedback["soft_bounces"] == 1
    assert feedback["hard_bounces"] == 0
    assert feedback["sent"] == 1


@pytest.mark.asyncio
async def test_staging_skips_contacted_and_risky_prospects(state):
    """Duplicate first-step prevention at staging: an already-contacted
    prospect (the remediation state for queued-but-sent rows) and a
    risky queued prospect both produce ZERO staged outbox rows."""
    from tests.test_outbox_native import seed_campaign
    contacted = await seed_prospect(state, email="done@example.com", status="contacted")
    risky = await seed_prospect(state, email="risky@example.com",
                                status="queued", estatus="risky")
    fresh = await seed_prospect(state, email="fresh@example.com", status="queued")
    campaign = await seed_campaign(state, [contacted, risky, fresh])
    sender = make_sender(state, FakeProvider())
    await sender._stage_campaign_native(campaign)
    conn = sqlite3.connect(state.db_path)
    counts = dict(conn.execute(
        "SELECT prospect_id, COUNT(*) FROM outbox GROUP BY prospect_id").fetchall())
    conn.close()
    assert counts.get(contacted, 0) == 0   # no duplicate first email
    assert counts.get(risky, 0) == 0       # send_to_risky=False in test config
    assert counts.get(fresh, 0) >= 1       # verified+queued still stages


@pytest.mark.asyncio
async def test_prospect_lookup_failure_fails_closed(state, monkeypatch):
    async def _boom(email):
        raise RuntimeError("db gone")

    monkeypatch.setattr(state, "get_prospect_by_email", _boom)
    provider = RecordingProvider()
    gateway = SendGateway(state, _gateway_config(), provider=provider)
    env = await gateway.send("anyone@example.com", "s", "b", kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_GATE
    assert env.reason == "unverified_email"
    assert provider.calls == []


# ── Cohort-anchored window (2026-12-12): numerator follows the
# original send's sent_at, not the DSN processing time ──

def _insert_bounce_action(state_path, details, created_at=None):
    conn = sqlite3.connect(state_path)
    if created_at:
        conn.execute(
            "INSERT INTO actions (id, action_type, agent, details_json, created_at) "
            "VALUES (?, 'bounce', 'handler', ?, ?)",
            (uuid.uuid4().hex, json.dumps(details), created_at))
    else:
        conn.execute(
            "INSERT INTO actions (id, action_type, agent, details_json) "
            "VALUES (?, 'bounce', 'handler', ?)",
            (uuid.uuid4().hex, json.dumps(details)))
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_bounce_anchored_to_recent_original_send(state):
    pid = await seed_prospect(state, email="info@cohort.cz", status="contacted")
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email="info@cohort.cz", subject="s", body="b",
        send_at=_now_iso(), status="approved", campaign_id="c1", step=1)
    sent_at = (datetime.now(UTC) - timedelta(days=29)).isoformat()
    await state.update_outbox_item(
        oid, status="sent", sent_at=sent_at, message_id="<orig-cohort@x>")
    _insert_bounce_action(state.db_path, {
        "bounce_class": "hard", "original_message_id": "<orig-cohort@x>"})
    feedback = await state.recent_delivery_feedback(window_days=30)
    assert feedback["sent"] == 1
    assert feedback["bounces"] == 1 and feedback["hard_bounces"] == 1


@pytest.mark.asyncio
async def test_bounce_ages_out_with_original_send_not_action_time(state):
    """A fresh DSN for a send OLDER than the window must not enter the
    numerator (old logic: bounces=1 against sent=0 — the paradox that
    made the production rate spike to 26% as the denominator emptied)."""
    pid = await seed_prospect(state, email="info@oldcohort.cz", status="contacted")
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email="info@oldcohort.cz", subject="s", body="b",
        send_at=_now_iso(), status="approved", campaign_id="c1", step=1)
    sent_at = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    await state.update_outbox_item(
        oid, status="sent", sent_at=sent_at, message_id="<orig-old@x>")
    _insert_bounce_action(state.db_path, {
        "bounce_class": "hard", "original_message_id": "<orig-old@x>"})
    feedback = await state.recent_delivery_feedback(window_days=30)
    assert feedback["sent"] == 0
    assert feedback["bounces"] == 0


@pytest.mark.asyncio
async def test_cohort_decay_across_window_sizes(state):
    """Same data, two windows: with window_days=20 the 25-days-old send
    (and its bounce) leave together; numerator and denominator stay
    describing the same cohort at every window size."""
    pid = await seed_prospect(state, email="info@decay.cz", status="contacted")

    async def _sent(days_ago, message_id, campaign):
        oid = await state.add_outbox_item(
            prospect_id=pid, to_email="info@decay.cz", subject="s", body="b",
            send_at=_now_iso(), status="approved", campaign_id=campaign, step=1)
        await state.update_outbox_item(
            oid, status="sent",
            sent_at=(datetime.now(UTC) - timedelta(days=days_ago)).isoformat(),
            message_id=message_id)

    await _sent(25, "<orig-decay@x>", "old")
    for i in range(5):
        await _sent(2, f"<recent-{i}@x>", f"new-{i}")
    _insert_bounce_action(state.db_path, {
        "bounce_class": "hard", "original_message_id": "<orig-decay@x>"})

    wide = await state.recent_delivery_feedback(window_days=30)
    assert wide["sent"] == 6 and wide["bounces"] == 1
    narrow = await state.recent_delivery_feedback(window_days=20)
    assert narrow["sent"] == 5 and narrow["bounces"] == 0
    assert narrow["bounce_rate"] == 0.0


@pytest.mark.asyncio
async def test_legacy_bounce_without_original_id_falls_back_to_action_time(state):
    """Legacy actions (no original_message_id) keep counting by action
    time — conservative, never silently dropped."""
    pid = await seed_prospect(state, email="info@legacy.cz", status="contacted")
    await _sent_item(state, pid, "info@legacy.cz")
    _insert_bounce_action(state.db_path, {"bounce_class": "soft"})
    feedback = await state.recent_delivery_feedback(window_days=30)
    assert feedback["bounces"] == 1 and feedback["soft_bounces"] == 1


@pytest.mark.asyncio
async def test_legacy_recipient_attribution_ages_out_with_send(state):
    """Legacy action without original_message_id but with a recipient
    email anchors to that recipient's send: once the send ages out,
    the bounce leaves the numerator with it."""
    pid = await seed_prospect(state, email="info@legacyold.cz", status="contacted")
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email="info@legacyold.cz", subject="s", body="b",
        send_at=_now_iso(), status="approved", campaign_id="c1", step=1)
    await state.update_outbox_item(
        oid, status="sent",
        sent_at=(datetime.now(UTC) - timedelta(days=31)).isoformat(),
        message_id="<orig-legacyold@x>")
    _insert_bounce_action(state.db_path, {
        "bounce_class": "hard", "prospect": "info@legacyold.cz"})
    feedback = await state.recent_delivery_feedback(window_days=30)
    assert feedback["sent"] == 0
    assert feedback["bounces"] == 0
