"""v61/v62 tests: Czech business-day calendar, outbound ledger,
gateway follow-up eligibility (early + deferred), and the
schedule_followups backstop (strict sent_at, deferral, outbound-event
synthesis)."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from rflow.czech_calendar import (
    HolidayCalendarUnavailable,
    add_business_days,
    business_days_elapsed,
    calculate_eligibility,
    czech_public_holidays,
    holidays_between,
    is_business_day,
)
from rflow.integrations.mail_provider import SendResult
from rflow.send_gateway import SendDecision, SendGateway
from rflow.state import StateManager

PRAGUE = ZoneInfo("Europe/Prague")


def prague_dt(y, m, d, h=10):
    return datetime(y, m, d, h, tzinfo=PRAGUE)


# ── Calendar ───────────────────────────────────────────────────────────────

def test_friday_send_eligible_thursday_next_week():
    # Fri 2026-12-11 send -> Mon 14 d1, Tue 15 d2, Wed 16 d3, Thu 17 d4.
    elig = calculate_eligibility(prague_dt(2026, 12, 11, 14))
    assert elig.eligible_date == date(2026, 12, 17)
    assert elig.eligible_at_utc == datetime(2026, 12, 17, 8, 0, tzinfo=UTC)  # 09:00 CET
    assert [d.isoformat() for d in elig.excluded_weekends] == ["2026-12-12", "2026-12-13"]
    assert elig.excluded_holidays == ()


def test_christmas_holidays_excluded():
    # Wed 2026-12-23 -> 24/25/26 holidays, 27 Sun, 28 d1 .. 31 d4.
    elig = calculate_eligibility(prague_dt(2026, 12, 23))
    assert elig.eligible_date == date(2026, 12, 31)
    excluded = {d.isoformat() for d, _ in elig.excluded_holidays}
    assert {"2026-12-24", "2026-12-25"} <= excluded
    assert business_days_elapsed(date(2026, 12, 23), date(2026, 12, 31)) == 4


def test_easter_good_friday_and_monday_excluded():
    holidays = czech_public_holidays(2026)
    assert date(2026, 4, 3) in holidays   # Good Friday
    assert date(2026, 4, 6) in holidays   # Easter Monday
    # Thu 2026-04-02 send -> Tue 7 d1, Wed 8 d2, Thu 9 d3, Fri 10 d4.
    elig = calculate_eligibility(prague_dt(2026, 4, 2))
    assert elig.eligible_date == date(2026, 4, 10)


def test_dst_spring_forward_uses_prague_local_time():
    # CEST starts 2026-03-29: 09:00 Prague == 07:00 UTC.
    elig = calculate_eligibility(prague_dt(2026, 3, 27))
    assert elig.eligible_date == date(2026, 4, 2)
    assert elig.eligible_at_utc == datetime(2026, 4, 2, 7, 0, tzinfo=UTC)


def test_year_boundary_crossing():
    # Wed 2026-12-30 -> 31 d1, Jan 1 holiday, Jan 4 d2, 5 d3, 6 d4 (2027).
    elig = calculate_eligibility(prague_dt(2026, 12, 30))
    assert elig.eligible_date == date(2027, 1, 6)


def test_degenerate_window_moves_to_next_business_day():
    elig = calculate_eligibility(prague_dt(2026, 12, 11),
                                   window_start="20:00", window_end="09:00")
    assert elig.eligible_date == date(2026, 12, 18)  # Fri, next business day
    assert elig.window_adjustment


def test_unverified_years_raise():
    with pytest.raises(HolidayCalendarUnavailable):
        calculate_eligibility(datetime(1999, 6, 4, 10, tzinfo=UTC))
    with pytest.raises(HolidayCalendarUnavailable):
        is_business_day(date(2101, 1, 4))


def test_holidays_between_spans_years():
    found = holidays_between(date(2026, 12, 31), date(2027, 1, 2))
    assert date(2027, 1, 1) in found
    assert is_business_day(date(2026, 12, 28))       # Monday
    assert not is_business_day(date(2026, 12, 24))   # Christmas Eve
    assert add_business_days(date(2026, 12, 23), 2) == date(2026, 12, 29)


# ── Outbound ledger ────────────────────────────────────────────────────────

@pytest.fixture()
def outbound_db(tmp_path):
    return str(tmp_path / "outbound.db")


def test_outbound_event_lifecycle_timestamps(outbound_db):
    from rflow.outbound_ledger import OutboundLedger

    ledger = OutboundLedger(db_path=outbound_db)
    event_id = ledger.create_event(
        normalized_email="  Prospect@Example.COM ", email_type="sequence",
        sequence_number=1, subject="hi", idempotency_key="k-1")
    assert event_id
    sent_at = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    assert ledger.mark_sending(event_id)
    assert ledger.mark_sent(event_id, provider_message_id="<m-1@x>", sent_at=sent_at)
    event = ledger.get_event(event_id)
    assert event["delivery_status"] == "sent"
    assert event["normalized_email"] == "prospect@example.com"
    assert event["provider_message_id"] == "<m-1@x>"
    assert event["sent_at"] == "2026-12-11T14:00:00+00:00"
    assert event["sent_at_local"] == "2026-12-11T15:00:00+01:00"
    assert event["sending_date_local"] == "2026-12-11"
    assert ledger.count_by_status() == {"sent": 1}


def test_outbound_upsert_schedule_idempotent_and_immutable(outbound_db):
    from rflow.outbound_ledger import OutboundLedger

    ledger = OutboundLedger(db_path=outbound_db)
    sent_at = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    first = ledger.upsert_followup_schedule(
        normalized_email="prospect@example.com", provider_message_id="<m-1@x>",
        first_sent_at=sent_at)
    second = ledger.upsert_followup_schedule(
        normalized_email="prospect@example.com", provider_message_id="<m-1@x>",
        first_sent_at=sent_at + timedelta(days=3))
    assert first["id"] == second["id"]
    assert second["first_outreach_sent_at"] == first["first_outreach_sent_at"]
    assert second["calculated_followup_eligible_at"] == "2026-12-17T08:00:00+00:00"
    assert second["followup_status"] == "pending"


def test_outbound_uncertain_failure_status(outbound_db):
    from rflow.outbound_ledger import OutboundLedger

    ledger = OutboundLedger(db_path=outbound_db)
    event_id = ledger.create_event(normalized_email="a@example.com")
    ledger.mark_sending(event_id)
    assert ledger.mark_failed(event_id, "timeout", uncertain=True)
    assert ledger.get_event(event_id)["delivery_status"] == "uncertain"
    assert ledger.count_by_status() == {"uncertain": 1}


def test_outbound_reconcile_idempotent(outbound_db):
    from rflow.outbound_ledger import OutboundLedger

    ledger = OutboundLedger(db_path=outbound_db)
    assert ledger.reconcile() == {"events_from_reservations": 0,
                                   "events_from_outbox": 0,
                                   "schedules_created": 0,
                                   "events_updated": 0}
    event_id = ledger.create_event(normalized_email="b@example.com",
                                   email_type="sequence", sequence_number=1)
    ledger.mark_sending(event_id)
    ledger.mark_sent(event_id, provider_message_id="<m-2@x>",
                     sent_at=datetime(2026, 12, 11, 14, 0, tzinfo=UTC))
    first = ledger.reconcile()
    assert first["schedules_created"] == 1
    second = ledger.reconcile()
    assert second["schedules_created"] == 0


def test_reconcile_idempotent_without_provider_ids_multi_date(outbound_db):
    """Historical outbox events often lack provider ids; dedup must then
    key on (email, Prague sending date) across ALL schedules, not just
    the latest one per contact."""
    from rflow.outbound_ledger import OutboundLedger

    ledger = OutboundLedger(db_path=outbound_db)
    for sent_at in (datetime(2026, 12, 8, 10, 0, tzinfo=UTC),
                    datetime(2026, 12, 9, 10, 0, tzinfo=UTC),
                    datetime(2026, 12, 8, 15, 0, tzinfo=UTC)):
        event_id = ledger.create_event(
            normalized_email="multi@example.com", email_type="sequence",
            sequence_number=1)
        ledger.mark_sending(event_id)
        ledger.mark_sent(event_id, sent_at=sent_at)  # no provider_message_id

    first = ledger.reconcile()
    assert first["schedules_created"] == 2  # two distinct sending dates
    rows = ledger.list_followup_schedules(email="multi@example.com")
    assert len(rows) == 2
    assert ledger.reconcile()["schedules_created"] == 0
    assert len(ledger.list_followup_schedules(email="multi@example.com")) == 2


# ── Gateway eligibility (v62 check 6c) ─────────────────────────────────────

def make_config():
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


class FakeProvider:
    name = "fake_smtp"

    def __init__(self):
        self.calls = []

    async def send_email(self, to_email, subject, body, **kwargs):
        self.calls.append(to_email)
        return SendResult(ok=True, message_id="<fake-1@x>")


@pytest.fixture()
def gw_db(tmp_path):
    return str(tmp_path / "gateway.db")


@pytest_asyncio.fixture()
async def gw_state(gw_db):
    sm = StateManager(db_path=gw_db)
    await sm.init_db()
    return sm


async def seed_outbox(state, email, *, kind="followup", step=2):
    from rflow.state import Prospect
    existing = await state.get_prospect_by_email(email)
    pid = existing.id if existing else await state.add_prospect(
        Prospect(email=email, company="Acme s.r.o.", email_status="verified", email_verified=True))
    oid = await state.add_outbox_item(
        prospect_id=pid, to_email=email, kind=kind, step=step,
        subject="Re: spolupráce", body="Dobrý den…",
        status="approved", campaign_id="c1",
        send_at=datetime.now(UTC).replace(tzinfo=None).isoformat())
    await state.update_outbox_item(oid, status="sending")
    return pid, oid


def insert_schedule(db_path, email, *, eligible_at="", status="pending",
                    delay_reason=""):
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO followup_schedules
           (id, normalized_email, calculated_followup_eligible_at,
            followup_status, delay_reason, environment)
           VALUES (?, ?, ?, ?, ?, 'production')""",
        (uuid.uuid4().hex, email, eligible_at, status, delay_reason))
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_gateway_blocks_early_followup(gw_state, gw_db):
    future = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    insert_schedule(gw_db, "early@example.com", eligible_at=future)
    provider = FakeProvider()
    gateway = SendGateway(gw_state, make_config(), provider=provider)
    _, oid = await seed_outbox(gw_state, "early@example.com")
    env = await gateway.send("early@example.com", "s", "b", outbox_id=oid,
                             kind="followup", step=2)
    assert env.decision == SendDecision.BLOCKED_FOLLOWUP_EARLY
    assert env.reason == "followup_not_eligible"
    assert provider.calls == []
    assert (await gw_state.get_outbox_item(oid))["status"] == "approved"


@pytest.mark.asyncio
async def test_gateway_blocks_deferred_followup(gw_state, gw_db):
    insert_schedule(gw_db, "deferred@example.com", status="deferred",
                    delay_reason="first_outreach_sent_at missing")
    provider = FakeProvider()
    gateway = SendGateway(gw_state, make_config(), provider=provider)
    _, oid = await seed_outbox(gw_state, "deferred@example.com")
    env = await gateway.send("deferred@example.com", "s", "b", outbox_id=oid,
                             kind="followup", step=2)
    assert env.decision == SendDecision.BLOCKED_FOLLOWUP_EARLY
    assert env.reason == "followup_deferred"
    assert provider.calls == []
    assert (await gw_state.get_outbox_item(oid))["status"] == "approved"


@pytest.mark.asyncio
async def test_gateway_allows_eligible_followup(gw_state, gw_db):
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    insert_schedule(gw_db, "ready@example.com", eligible_at=past)
    provider = FakeProvider()
    gateway = SendGateway(gw_state, make_config(), provider=provider)
    _, oid = await seed_outbox(gw_state, "ready@example.com")
    env = await gateway.send("ready@example.com", "s", "b", outbox_id=oid,
                             kind="followup", step=2)
    assert env.ok, env.error
    assert provider.calls == ["ready@example.com"]


# ── schedule_followups backstop ────────────────────────────────────────────

def window_config():
    return SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(
        send_window=SimpleNamespace(start="09:00", end="20:00"))))


def test_schedule_followups_defers_on_missing_sent_at(tmp_path):
    from rflow.outreach_ledger import OutreachLedger, schedule_followups

    db_path = str(tmp_path / "sched.db")
    ledger = OutreachLedger(db_path)
    reservation = ledger.reserve_first_email("missing@example.com")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE outreach_messages SET status='sent', sent_at='' WHERE id=?",
        (reservation.message_id,))
    conn.commit()
    conn.close()

    scheduled = schedule_followups(SimpleNamespace(db_path=db_path), window_config())
    assert scheduled == 0
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM followup_schedules").fetchall()
    assert len(rows) == 1
    assert rows[0]["followup_status"] == "deferred"
    assert "missing" in rows[0]["delay_reason"]
    assert conn.execute("SELECT COUNT(*) FROM outreach_followups").fetchone()[0] == 0
    conn.close()


def test_schedule_followups_from_actual_sent_at(tmp_path):
    from rflow.outreach_ledger import OutreachLedger, schedule_followups

    db_path = str(tmp_path / "sched2.db")
    ledger = OutreachLedger(db_path)
    reservation = ledger.reserve_first_email("actual@example.com")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE outreach_messages SET status='sent', sent_at=? WHERE id=?",
        ("2026-12-11T14:00:00+00:00", reservation.message_id))
    conn.commit()
    conn.close()

    scheduled = schedule_followups(SimpleNamespace(db_path=db_path), window_config())
    assert scheduled == 1
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    schedule = conn.execute("SELECT * FROM followup_schedules").fetchone()
    assert schedule["calculated_followup_eligible_at"] == "2026-12-17T08:00:00+00:00"
    assert schedule["first_outreach_sent_at"] == "2026-12-11T14:00:00+00:00"
    followup = conn.execute("SELECT * FROM outreach_followups").fetchone()
    assert followup["due_at"] == "2026-12-17T08:00:00+00:00"
    assert followup["eligible_date"] == "2026-12-17"
    conn.close()

    # Idempotent: a second run schedules nothing new.
    assert schedule_followups(SimpleNamespace(db_path=db_path), window_config()) == 0


def test_schedule_followups_backstop_from_outbound_event(tmp_path):
    from rflow.outbound_ledger import OutboundLedger
    from rflow.outreach_ledger import OutreachLedger, schedule_followups

    db_path = str(tmp_path / "sched3.db")
    OutreachLedger(db_path)  # ledger tables only; no message marked sent
    outbound = OutboundLedger(db_path=db_path)
    event_id = outbound.create_event(
        normalized_email="only-event@example.com", email_type="sequence",
        sequence_number=1, subject="first")
    outbound.mark_sending(event_id)
    outbound.mark_sent(event_id, provider_message_id="<m-9@x>",
                       sent_at=datetime(2026, 12, 11, 14, 0, tzinfo=UTC))

    scheduled = schedule_followups(SimpleNamespace(db_path=db_path), window_config())
    assert scheduled == 1
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    assert conn.execute(
        "SELECT COUNT(*) FROM outreach_messages WHERE status='sent'").fetchone()[0] == 1
    schedule = conn.execute("SELECT * FROM followup_schedules").fetchone()
    assert schedule["calculated_followup_eligible_at"] == "2026-12-17T08:00:00+00:00"
    assert schedule["provider_message_id"] == "<m-9@x>"
    conn.close()
