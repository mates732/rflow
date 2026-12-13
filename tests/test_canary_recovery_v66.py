"""Controlled Recovery canary (v66) integration tests.

Gateway-level tests with a fake provider and a temporary DB. The
production pause is simulated on the temp DB; no real authorization
is created in production and no mail leaves the process.
"""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio

from rflow.daily_guard import DailySendingGuard
from rflow.first_touch import FirstTouchGuard
from rflow.integrations.mail_provider import SendResult
from rflow.recovery_policy import classify_pause_source
from rflow.send_gateway import SendDecision, SendGateway
from rflow.state import Prospect, StateManager

BOUNCE_PAUSE = "30-day bounce rate 5/45 exceeded 5% — check list quality before resuming"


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


@pytest_asyncio.fixture()
async def state(tmp_path):
    sm = StateManager(db_path=str(tmp_path / "canary.db"))
    await sm.init_db()
    return sm


async def seed_eligible(state, email, *, gate="APPROVED"):
    pid = await state.add_prospect(Prospect(
        email=email, company="Acme s.r.o.", email_status="verified",
        email_verified=True, status="queued"))
    prospect = await state.get_prospect(pid)
    if gate is not None:
        now = datetime.now(UTC)
        await state.save_company_verification_history(
            id=f"cv-{pid[:8]}", company_id=getattr(prospect, "company_id", "") or "",
            prospect_id=pid, identity_status="verified", activity_status="active",
            relevance_status="relevant", checked_at=now.isoformat(),
            expires_at=(now + timedelta(days=30)).isoformat())
        await state.save_company_quality_gate_history(
            id=f"g-{pid[:8]}", company_id=getattr(prospect, "company_id", "") or "",
            prospect_id=pid, decision=gate, checked_at=now.isoformat())
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email=email, kind="sequence", step=1,
        subject="hello", body="Dobrý den, krátká zpráva.", status="approved",
        campaign_id="canary-camp",
        send_at=datetime.now(UTC).replace(tzinfo=None).isoformat())
    await state.update_outbox_item(oid, status="sending")
    return pid, oid


async def authorize(state, prospect_ids, *, created=None, expires=None):
    created = created or datetime.now(UTC)
    expires = expires or created + timedelta(days=7)
    await state.create_canary_authorization(
        authorization_id="auth-1", operator="operator@test",
        max_total_messages=3, max_daily_messages=1,
        allowlist_prospect_ids=list(prospect_ids),
        approval_reason="test authorization",
        created_at=created.isoformat(), expires_at=expires.isoformat())


async def pause_bounce(state):
    await state.set_setting("sending_paused", BOUNCE_PAUSE)
    await state.set_setting("sending_paused_source", "")


def canary_rows(state):
    conn = sqlite3.connect(state.db_path)
    try:
        return conn.execute(
            "SELECT authorization_id, prospect_id, state FROM canary_reservations ORDER BY created_at"
        ).fetchall()
    finally:
        conn.close()




@pytest.mark.asyncio
async def test_canary_send_succeeds_and_consumes_budget(state):
    await pause_bounce(state)
    pid, oid = await seed_eligible(state, "canary1@example.com")
    await authorize(state, [pid])
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    env = await gateway.send("canary1@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.ok, env.error
    assert provider.calls == ["canary1@example.com"]
    rows = canary_rows(state)
    assert rows == [("auth-1", pid, "sent")]
    guard = DailySendingGuard(state)
    counts = guard.canary_counts("auth-1")
    assert counts["total_used"] == 1 and counts["today_used"] == 1
    active = await state.get_active_canary_authorization()
    assert active and active["id"] == "auth-1"
    # latch untouched, metric still visible
    assert await state.get_setting("sending_paused") == BOUNCE_PAUSE


@pytest.mark.asyncio
async def test_no_authorization_blocks(state):
    await pause_bounce(state)
    pid, oid = await seed_eligible(state, "noauth@example.com")
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    env = await gateway.send("noauth@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_KILL_SWITCH
    assert provider.calls == [] and canary_rows(state) == []


@pytest.mark.asyncio
async def test_manual_pause_never_canary_bypassed(state):
    await state.set_setting("sending_paused", "paused manually")
    await state.set_setting("sending_paused_source", "MANUAL_OPERATOR")
    pid, oid = await seed_eligible(state, "manual@example.com")
    await authorize(state, [pid])
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    env = await gateway.send("manual@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_KILL_SWITCH
    assert provider.calls == []


@pytest.mark.asyncio
async def test_not_allowlisted_and_missing_gate_block(state):
    await pause_bounce(state)
    pid, oid = await seed_eligible(state, "other@example.com")
    pid2, oid2 = await seed_eligible(state, "nogate@example.com", gate=None)
    await authorize(state, [pid2])  # only pid2 allowlisted, but pid2 has no gate
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    env = await gateway.send("other@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_KILL_SWITCH
    env2 = await gateway.send("nogate@example.com", "s", "b", outbox_id=oid2,
                              kind="sequence", step=1)
    assert env2.decision == SendDecision.BLOCKED_KILL_SWITCH
    assert provider.calls == [] and canary_rows(state) == []


@pytest.mark.asyncio
async def test_one_per_prague_day_budget(state):
    await pause_bounce(state)
    pid1, oid1 = await seed_eligible(state, "day1@example.com")
    pid2, oid2 = await seed_eligible(state, "day2@example.com")
    await authorize(state, [pid1, pid2])
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    assert (await gateway.send("day1@example.com", "s", "b", outbox_id=oid1,
                               kind="sequence", step=1)).ok
    env2 = await gateway.send("day2@example.com", "s", "b", outbox_id=oid2,
                              kind="sequence", step=1)
    # denied by the recovery policy pre-check (daily budget exhausted)
    assert env2.decision == SendDecision.BLOCKED_KILL_SWITCH
    assert env2.reason == "sending_paused"
    assert provider.calls == ["day1@example.com"]
    # first-touch of the denied prospect was released (provider never called)
    ft = FirstTouchGuard(db_path=state.db_path, environment="production")
    assert ft.get("day2@example.com") is None


@pytest.mark.asyncio
async def test_definite_failure_revokes_and_releases(state):
    await pause_bounce(state)
    pid, oid = await seed_eligible(state, "definite@example.com")
    await authorize(state, [pid])
    provider = FakeProvider(result=SendResult(ok=False, error="550 no such user"))
    gateway = SendGateway(state, make_config(), provider=provider)
    env = await gateway.send("definite@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert not env.ok and not env.uncertain
    assert canary_rows(state) == [("auth-1", pid, "failed_definite")]
    assert await state.get_active_canary_authorization() is None
    status = await state.get_latest_canary_status()
    assert status["state"] == "revoked" and status["revocation_reason"] == "provider_rejection"
    assert (await gateway.daily_stats())["used"] == 0  # daily slot freed


@pytest.mark.asyncio
async def test_uncertain_outcome_consumes_and_revokes(state):
    await pause_bounce(state)
    pid, oid = await seed_eligible(state, "uncertain@example.com")
    await authorize(state, [pid])
    provider = FakeProvider(raises=OSError("connection dropped mid-DATA"))
    gateway = SendGateway(state, make_config(), provider=provider)
    env = await gateway.send("uncertain@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert not env.ok and env.uncertain
    assert canary_rows(state) == [("auth-1", pid, "uncertain")]
    counts = DailySendingGuard(state).canary_counts("auth-1")
    assert counts["total_used"] == 1  # uncertain consumes budget
    assert await state.get_active_canary_authorization() is None


@pytest.mark.asyncio
async def test_expired_authorization_blocks(state):
    await pause_bounce(state)
    pid, oid = await seed_eligible(state, "expired@example.com")
    created = datetime.now(UTC) - timedelta(days=8)
    await authorize(state, [pid], created=created, expires=created + timedelta(days=7))
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    env = await gateway.send("expired@example.com", "s", "b", outbox_id=oid,
                             kind="sequence", step=1)
    assert env.decision == SendDecision.BLOCKED_KILL_SWITCH
    assert provider.calls == []


@pytest.mark.asyncio
async def test_bounce_after_authorization_revokes(state):
    await pause_bounce(state)
    pid, oid = await seed_eligible(state, "bounce1@example.com")
    pid2, oid2 = await seed_eligible(state, "bounce2@example.com")
    await authorize(state, [pid, pid2])
    provider = FakeProvider()
    gateway = SendGateway(state, make_config(), provider=provider)
    assert (await gateway.send("bounce1@example.com", "s", "b", outbox_id=oid,
                               kind="sequence", step=1)).ok
    conn = sqlite3.connect(state.db_path)
    conn.execute(
        "INSERT INTO actions (id, action_type, agent, details_json, created_at, environment) VALUES (?,?,?,?,?,?)",
        ("b-after", "bounce", "handler", '{"prospect": "bounce1@example.com", "bounce_class": "hard"}',
         datetime.now(UTC).isoformat(), state.environment))
    conn.commit(); conn.close()
    env2 = await gateway.send("bounce2@example.com", "s", "b", outbox_id=oid2,
                              kind="sequence", step=1)
    assert env2.decision == SendDecision.BLOCKED_KILL_SWITCH
    assert provider.calls == ["bounce1@example.com"]
    assert await state.get_active_canary_authorization() is None  # lazily revoked


def test_canary_atomic_budget_under_concurrency(tmp_path):
    db = str(tmp_path / "conc.db")
    sm = StateManager(db_path=db)
    import asyncio as _asyncio
    _asyncio.run(sm.init_db())
    guard = DailySendingGuard(db_path=db, environment="production")
    barrier = threading.Barrier(10)

    def attempt(i):
        g = DailySendingGuard(db_path=db, environment="production")
        barrier.wait(timeout=30)
        return g.try_reserve(
            f"race{i}@example.com", outbox_id=f"o{i}", kind="sequence", step=1,
            canary_authorization_id="auth-x", canary_prospect_id=f"p{i}",
            canary_max_total=3, canary_max_daily=1)

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(attempt, range(10)))
    allowed = [r for r in results if r.allowed]
    assert len(allowed) == 1  # 1/day hard cap wins under concurrency
    assert all(r.reason == "canary_limit" for r in results if not r.allowed)
    counts = guard.canary_counts("auth-x")
    assert counts["total_used"] == 1 and counts["today_used"] == 1


def test_canary_total_cap_across_days(tmp_path):
    db = str(tmp_path / "total.db")
    sm = StateManager(db_path=db)
    import asyncio as _asyncio
    _asyncio.run(sm.init_db())
    guard = DailySendingGuard(db_path=db, environment="production")
    days = ["2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16"]
    results = [
        guard.try_reserve(
            f"d{i}@example.com", outbox_id=f"od{i}", kind="sequence", step=1,
            prague_date=d, canary_authorization_id="auth-y",
            canary_prospect_id=f"p{i}", canary_max_total=99, canary_max_daily=99)
        for i, d in enumerate(days)
    ]
    assert [r.allowed for r in results] == [True, True, True, False]
    assert results[-1].reason == "canary_limit"  # clamped to hard total 3


def test_pause_source_classifier():
    assert classify_pause_source(BOUNCE_PAUSE, "") == "BOUNCE_GUARD"
    assert classify_pause_source("paused manually", "") == "MANUAL_OPERATOR"
    assert classify_pause_source("paused from dashboard", "") == "DASHBOARD_OPERATOR"
    assert classify_pause_source(BOUNCE_PAUSE, "MANUAL_OPERATOR") == "MANUAL_OPERATOR"
    assert classify_pause_source("anything", "SECURITY") == "SECURITY"
    assert classify_pause_source("unrecognised", "") == "UNKNOWN"
    assert classify_pause_source("", "") == "UNKNOWN"

