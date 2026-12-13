"""Global first-touch idempotency (v64) tests.

One logical contact — (environment, normalized email) — receives
exactly one initial outreach email across ALL campaigns, approval
paths, workers and processes. Campaign IDs never create separate
eligibility. ``sent``/``uncertain`` are hard terminal blocks;
``failed_definite`` may be re-acquired atomically (exactly one
*successful* first touch). Releases delete only ``reserved`` rows
(provider provably never called).

The Fictional Company 177 incident (beauty@firma80.cz got three step-1 sends
from three campaigns) is the regression scenario.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from rflow.daily_guard import DailySendingGuard
from rflow.first_touch import FirstTouchGuard
from rflow.integrations.mail_provider import SendResult
from rflow.send_gateway import SendDecision, SendGateway
from rflow.state import Prospect, StateManager


def make_config(max_daily_sends: int = 30):
    return SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(
            provider="smtp", max_daily_sends=max_daily_sends,
            require_approval=False, followup_daily_limit=10, send_to_risky=False,
            send_window=SimpleNamespace(start="00:00", end="23:59",
                                        timezone="Europe/Prague"),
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
def ft_db(tmp_path):
    return str(tmp_path / "ft.db")


@pytest_asyncio.fixture()
async def state(tmp_path):
    sm = StateManager(db_path=str(tmp_path / "gw.db"))
    await sm.init_db()
    return sm


async def seed_outbox(state, email, *, campaign_id="c1", estatus="verified",
                      status="approved", step=1, kind="sequence"):
    existing = await state.get_prospect_by_email(email)
    if existing:
        pid = existing.id
    else:
        pid = await state.add_prospect(Prospect(
            email=email, company="Acme s.r.o.", email_status=estatus,
            email_verified=(estatus == "verified")))
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email=email, kind=kind, step=step,
        subject="hello", body="Dobrý den, krátká zpráva.",
        status=status, campaign_id=campaign_id,
        send_at=datetime.now(UTC).replace(tzinfo=None).isoformat())
    return pid, oid


async def claim(state, oid):
    await state.update_outbox_item(oid, status="sending")


# ── Guard unit behaviour ───────────────────────────────────────────────────


def test_acquire_unique_and_duplicate_inflight(ft_db):
    g = FirstTouchGuard(db_path=ft_db, environment="production")
    r1 = g.acquire("a@example.com", campaign_id="c1", outbox_id="o1")
    assert r1.allowed and r1.reason == "acquired"
    r2 = g.acquire("a@example.com", campaign_id="c2", outbox_id="o2")
    assert not r2.allowed and r2.reason == "duplicate_inflight"
    assert r2.existing_campaign_id == "c1" and r2.existing_outbox_id == "o1"
    assert r2.reservation_id == r1.reservation_id


def test_normalization_case_and_whitespace(ft_db):
    g = FirstTouchGuard(db_path=ft_db, environment="production")
    assert g.acquire("  beauty@firma80.cz ", outbox_id="o1").allowed
    dup = g.acquire("beauty@firma80.cz", outbox_id="o2")
    assert not dup.allowed
    row = g.get("beauty@firma80.cz")
    assert row["normalized_email"] == "beauty@firma80.cz"


def test_invalid_identity_fails_closed(ft_db):
    g = FirstTouchGuard(db_path=ft_db, environment="production")
    for bad in ("", "  ", "no-at-sign", "a@b", "a b@c.cz", "@x.cz"):
        r = g.acquire(bad, outbox_id="o1")
        assert not r.allowed and r.reason == "invalid_identity", bad
    assert g.stats()["reserved"] == 0


def test_owned_retry_same_outbox_and_idempotency_key(ft_db):
    g = FirstTouchGuard(db_path=ft_db, environment="production")
    r1 = g.acquire("retry@example.com", outbox_id="o1", idempotency_key="k1")
    assert g.acquire("retry@example.com", outbox_id="o1").allowed
    assert g.acquire("retry@example.com", outbox_id="other",
                     idempotency_key="k1").allowed
    assert not g.acquire("retry@example.com", outbox_id="other",
                         idempotency_key="k2").allowed
    g.mark_sending(r1.reservation_id)
    assert g.acquire("retry@example.com", outbox_id="o1").reason == "owned_retry"


def test_environment_separation(ft_db):
    prod = FirstTouchGuard(db_path=ft_db, environment="production")
    test = FirstTouchGuard(db_path=ft_db, environment="test")
    assert prod.acquire("same@example.com", outbox_id="o1").allowed
    assert test.acquire("same@example.com", outbox_id="o2").allowed
    prod.mark_sent(prod.get("same@example.com")["id"])
    assert not prod.acquire("same@example.com", outbox_id="o3").allowed
    assert test.get("same@example.com")["state"] == "reserved"


def test_sent_and_uncertain_are_terminal_blocks(ft_db):
    g = FirstTouchGuard(db_path=ft_db, environment="production")
    r = g.acquire("done@example.com", outbox_id="o1")
    g.mark_sending(r.reservation_id)
    g.mark_sent(r.reservation_id, "<m1>")
    again = g.acquire("done@example.com", outbox_id="o1")  # even the owner
    assert not again.allowed and again.reason == "duplicate_terminal"
    assert again.state == "sent"

    r2 = g.acquire("maybe@example.com", outbox_id="o2")
    g.mark_uncertain(r2.reservation_id, "timeout")
    blocked = g.acquire("maybe@example.com", outbox_id="o2")
    assert not blocked.allowed and blocked.state == "uncertain"


def test_failed_definite_can_be_reacquired_exactly_once(ft_db):
    g = FirstTouchGuard(db_path=ft_db, environment="production")
    r = g.acquire("bounce@example.com", outbox_id="o1")
    g.mark_sending(r.reservation_id)
    g.mark_failed_definite(r.reservation_id, "550 no such user")
    r2 = g.acquire("bounce@example.com", campaign_id="c2", outbox_id="o2")
    assert r2.allowed and r2.reason == "acquired"
    assert not g.acquire("bounce@example.com", outbox_id="o3").allowed
    g.mark_sent(r2.reservation_id)
    assert not g.acquire("bounce@example.com", outbox_id="o4").allowed


def test_release_only_from_reserved(ft_db):
    g = FirstTouchGuard(db_path=ft_db, environment="production")
    r = g.acquire("free@example.com", outbox_id="o1")
    assert g.release(r.reservation_id)
    assert g.get("free@example.com") is None
    r2 = g.acquire("free@example.com", outbox_id="o2")
    g.mark_sending(r2.reservation_id)
    assert not g.release(r2.reservation_id)
    g.mark_sent(r2.reservation_id)
    assert not g.release(r2.reservation_id)


def test_unique_constraint_at_db_level(ft_db):
    g = FirstTouchGuard(db_path=ft_db, environment="production")
    g.acquire("uniq@example.com", outbox_id="o1")
    conn = sqlite3.connect(ft_db)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO first_touch_reservations "
            "(id, environment, normalized_email) VALUES (?, 'production', "
            "'uniq@example.com')", (uuid.uuid4().hex,))
    conn.close()


@pytest.mark.parametrize("n", [2, 10, 40])
def test_concurrent_acquire_single_winner(ft_db, n):
    # Seed the table file once so workers race on the reservation only.
    FirstTouchGuard(db_path=ft_db, environment="production")
    barrier = threading.Barrier(n)

    def attempt(i):
        guard = FirstTouchGuard(db_path=ft_db, environment="production")
        barrier.wait(timeout=30)
        return guard.acquire(
            "race@example.com", campaign_id=f"c{i}", outbox_id=f"o{i}")

    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(attempt, range(n)))
    winners = [r for r in results if r.allowed]
    assert len(winners) == 1
    assert all((not r.allowed) for r in results if r is not winners[0])
    guard = FirstTouchGuard(db_path=ft_db, environment="production")
    row = guard.get("race@example.com")
    assert row["id"] == winners[0].reservation_id and row["state"] == "reserved"


# ── Backfill ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_backfill_sent_earliest_wins_and_idempotent(state):
    async def sent(email, campaign, when, **kw):
        _, oid = await seed_outbox(state, email, campaign_id=campaign, **kw)
        await state.update_outbox_item(
            oid, status="sent", message_id="<m@x>", sent_at=when)
        return oid

    await sent("beauty@firma80.cz", "camp-late", "2026-12-08T11:18:46+00:00")
    await sent("beauty@firma80.cz", "first_five_nov_2026",
               "2026-12-03T09:03:04+00:00")
    await sent("beauty@firma80.cz", "camp-mid", "2026-12-03T09:03:05+00:00")
    await sent("other@example.com", "c1", "2026-12-01T09:00:00+00:00")
    # step-2 and non-sent rows must not create eligibility
    _, oid2 = await seed_outbox(state, "step2@example.com", step=2, kind="followup")
    await state.update_outbox_item(oid2, status="sent", sent_at="2026-12-01T09:00:00+00:00")
    _, oid3 = await seed_outbox(state, "pending@example.com")

    guard = FirstTouchGuard(db_path=state.db_path, environment="production")
    assert guard.backfill_sent() == 2
    assert guard.backfill_sent() == 0  # idempotent
    row = guard.get("beauty@firma80.cz")
    assert row["state"] == "sent" and row["campaign_id"] == "first_five_nov_2026"
    assert guard.get("step2@example.com") is None
    assert guard.get("pending@example.com") is None
    assert not guard.acquire("beauty@firma80.cz", outbox_id="new").allowed


# ── Gateway integration ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_gateway_cross_campaign_duplicate_blocked(state):
    """Fictional Company 177 regression: a successful step-1 in campaign A blocks
    step-1 in campaign B — zero provider calls, no daily slot burned."""
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    _, o1 = await seed_outbox(state, "beauty@firma80.cz", campaign_id="camp-a")
    await claim(state, o1)
    env1 = await gateway.send("beauty@firma80.cz", "s", "b", outbox_id=o1,
                              kind="sequence", step=1)
    assert env1.ok

    _, o2 = await seed_outbox(state, "beauty@firma80.cz", campaign_id="camp-b")
    await claim(state, o2)
    env2 = await gateway.send("beauty@firma80.cz", "s", "b", outbox_id=o2,
                              kind="sequence", step=1)
    assert env2.decision == SendDecision.BLOCKED_DUPLICATE_FIRST_TOUCH
    assert provider.calls == ["beauty@firma80.cz"]
    assert (await state.get_outbox_item(o2))["status"] == "failed"
    stats = await gateway.daily_stats()
    assert stats["used"] == 1  # only the real send consumed a slot
    conn = sqlite3.connect(state.db_path)
    blocked = conn.execute(
        "SELECT count(*) FROM actions WHERE action_type='first_touch_blocked'"
    ).fetchone()[0]
    conn.close()
    assert blocked == 1


@pytest.mark.asyncio
async def test_gateway_daily_limit_denial_releases_first_touch(state):
    """Daily-limit denial happens after acquire but before the provider:
    the reservation must be released so tomorrow's retry can proceed."""
    from rflow.daily_guard import prague_date_for

    today = prague_date_for()
    guard = DailySendingGuard(
        state, schedule={"anchor": today.isoformat(), "ramp": [1], "permanent": 1})
    filler = guard.reserve(recipient="filler@example.com", kind="sequence", step=1)
    assert filler.allowed
    ft = FirstTouchGuard(db_path=state.db_path, environment="production")
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider,
                          daily_guard=guard, first_touch_guard=ft)
    _, oid = await seed_outbox(state, "victim@example.com", campaign_id="c1")
    await claim(state, oid)
    env = await gateway.send("victim@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_DAILY_LIMIT
    assert provider.calls == []
    assert ft.get("victim@example.com") is None  # released, provider never called
    assert (await state.get_outbox_item(oid))["status"] == "approved"

    guard.release(filler.reservation_id, failure_certainty="definite")
    await claim(state, oid)
    env2 = await gateway.send("victim@example.com", "s", "b", outbox_id=oid,
                              kind="sequence", step=1)
    assert env2.ok and provider.calls == ["victim@example.com"]
    assert ft.get("victim@example.com")["state"] == "sent"


@pytest.mark.asyncio
async def test_gateway_uncertain_outcome_blocks_retry_forever(state):
    provider = FakeProvider(raises=OSError("connection dropped mid-DATA"))
    gateway = SendGateway(state, make_config(), provider=provider)
    _, o1 = await seed_outbox(state, "uncertain@example.com", campaign_id="c1")
    await claim(state, o1)
    env1 = await gateway.send("uncertain@example.com", "s", "b", outbox_id=o1,
                              kind="sequence", step=1)
    assert not env1.ok and env1.uncertain
    ft = FirstTouchGuard(db_path=state.db_path, environment="production")
    assert ft.get("uncertain@example.com")["state"] == "uncertain"

    provider.raises = None
    _, o2 = await seed_outbox(state, "uncertain@example.com", campaign_id="c2")
    await claim(state, o2)
    env2 = await gateway.send("uncertain@example.com", "s", "b", outbox_id=o2,
                              kind="sequence", step=1)
    assert env2.decision == SendDecision.BLOCKED_DUPLICATE_FIRST_TOUCH
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_gateway_definite_failure_allows_later_send(state):
    provider = FakeProvider(result=SendResult(ok=False, error="550 no such user"))
    gateway = SendGateway(state, make_config(), provider=provider)
    _, o1 = await seed_outbox(state, "retryable@example.com", campaign_id="c1")
    await claim(state, o1)
    env1 = await gateway.send("retryable@example.com", "s", "b", outbox_id=o1,
                              kind="sequence", step=1)
    assert not env1.ok and not env1.uncertain
    ft = FirstTouchGuard(db_path=state.db_path, environment="production")
    assert ft.get("retryable@example.com")["state"] == "failed_definite"

    provider.result = SendResult(ok=True, message_id="<ok@x>")
    _, o2 = await seed_outbox(state, "retryable@example.com", campaign_id="c2")
    await claim(state, o2)
    env2 = await gateway.send("retryable@example.com", "s", "b", outbox_id=o2,
                              kind="sequence", step=1)
    assert env2.ok and len(provider.calls) == 2
    assert ft.get("retryable@example.com")["state"] == "sent"


@pytest.mark.asyncio
async def test_gateway_pause_and_unverified_never_reserve(state):
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    ft = FirstTouchGuard(db_path=state.db_path, environment="production")

    await state.set_setting("sending_paused", "test pause")
    _, o1 = await seed_outbox(state, "paused@example.com", campaign_id="c1")
    await claim(state, o1)
    env = await gateway.send("paused@example.com", "s", "b", outbox_id=o1,
                             kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_KILL_SWITCH
    assert provider.calls == [] and ft.get("paused@example.com") is None
    assert (await gateway.daily_stats())["used"] == 0
    # Test-DB only: lifting the pause here proves no stale reservation.
    await state.set_setting("sending_paused", "")

    _, o2 = await seed_outbox(state, "risky@example.com", campaign_id="c1",
                              estatus="risky")
    await claim(state, o2)
    env2 = await gateway.send("risky@example.com", "s", "b", outbox_id=o2,
                              kind="sequence", step=1)
    assert env2.decision == SendDecision.BLOCKED_GATE
    assert ft.get("risky@example.com") is None


@pytest.mark.asyncio
async def test_gateway_first_touch_unavailable_fails_closed(state):
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    gateway.first_touch_guard = None
    gateway._first_touch_unavailable = True
    _, oid = await seed_outbox(state, "closed@example.com", campaign_id="c1")
    await claim(state, oid)
    env = await gateway.send("closed@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_DUPLICATE_FIRST_TOUCH
    assert env.reason == "first_touch_unavailable"
    assert provider.calls == []
    assert (await gateway.daily_stats())["used"] == 0
    assert (await state.get_outbox_item(oid))["status"] == "approved"


@pytest.mark.asyncio
async def test_gateway_followup_and_reply_exempt_from_first_touch(state):
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    _, o1 = await seed_outbox(state, "flow@example.com", campaign_id="c1")
    await claim(state, o1)
    assert (await gateway.send("flow@example.com", "s", "b", outbox_id=o1,
                               kind="sequence", step=1)).ok

    _, o2 = await seed_outbox(state, "flow@example.com", campaign_id="c1",
                              step=2, kind="followup")
    await claim(state, o2)
    env2 = await gateway.send("flow@example.com", "s", "b", outbox_id=o2,
                              kind="followup", step=2)
    # Not a first-touch block: the 4-business-day eligibility check (6c)
    # is what stops it, exactly as designed.
    assert env2.decision == SendDecision.BLOCKED_FOLLOWUP_EARLY
    assert len(provider.calls) == 1

    _, o3 = await seed_outbox(state, "flow@example.com", campaign_id="c1",
                              step=1, kind="reply")
    await claim(state, o3)
    assert (await gateway.send("flow@example.com", "s", "b", outbox_id=o3,
                               kind="reply", step=1)).ok
    # step-1 + reply only; the follow-up never reached the provider.
    assert len(provider.calls) == 2


# ── Instantly deploy path ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_instantly_deploy_blocks_duplicate_prospect_row(state):
    from rflow.agents.sender import Sender
    from rflow.config import ComplianceConfig, EnvConfig
    from rflow.models.campaign import Campaign, EmailStep
    from rflow.state import Prospect as P

    config = SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(
            enabled=True, provider="instantly", require_approval=False,
            max_daily_sends=50, send_to_risky=False)),
        compliance=ComplianceConfig(postal_address="Acme Co, 1 Main St, Prague"),
    )
    sender = Sender(None, state, config, EnvConfig())
    sender.instantly = AsyncMock()
    sender.instantly.set_campaign_emails.return_value = {"ok": 1}
    sender.instantly.add_leads.return_value = {}
    sender.instantly.activate_campaign.return_value = {}

    async def deploy(campaign_id, email):
        pid = await state.add_prospect(P(
            first_name="Jane", last_name="Doe", company="Acme",
            email=email, email_status="verified", email_verified=True,
            status="new"))
        prospect = await state.get_prospect(pid)
        now = datetime.now(UTC)
        await state.save_company_verification_history(
            id=f"cv-{pid[:8]}",
            company_id=getattr(prospect, "company_id", "") or "",
            prospect_id=pid, identity_status="verified",
            activity_status="active", relevance_status="relevant",
            checked_at=now.isoformat(),
            expires_at="2027-01-01T00:00:00+00:00")
        await state.save_company_quality_gate_history(
            id=f"g-{pid[:8]}",
            company_id=getattr(prospect, "company_id", "") or "",
            prospect_id=pid, decision="APPROVED",
            checked_at=now.isoformat())
        campaign = Campaign(
            id=campaign_id, name=campaign_id,
            instantly_campaign_id=f"inst-{campaign_id}",
            sequence=[EmailStep(step=1, subject="a note",
                                body="Would this help?")],
            prospect_ids=[pid], status="draft")
        await sender._deploy_campaign(campaign)
        return pid

    pid1 = await deploy("camp-a", "dup@example.com")
    assert sender.instantly.add_leads.await_count == 1
    ft = FirstTouchGuard(db_path=state.db_path, environment="production")
    assert ft.get("dup@example.com")["state"] == "sent"
    assert ft.get("dup@example.com")["campaign_id"] == "camp-a"

    # Second campaign containing the same prospect whose status failed
    # to propagate ('new' again — the Fictional Company 177 failure mode): the
    # status filter passes, the first-touch guard must block.
    await state.update_prospect_status(pid1, "new")
    campaign_b = Campaign(
        id="camp-b", name="camp-b", instantly_campaign_id="inst-camp-b",
        sequence=[EmailStep(step=1, subject="a note", body="Would this help?")],
        prospect_ids=[pid1], status="draft")
    await sender._deploy_campaign(campaign_b)
    assert sender.instantly.add_leads.await_count == 1
    assert (await state.get_prospect(pid1)).status == "new"
    conn = sqlite3.connect(state.db_path)
    blocked = conn.execute(
        "SELECT count(*) FROM actions WHERE action_type='first_touch_blocked'"
    ).fetchone()[0]
    conn.close()
    assert blocked == 1
