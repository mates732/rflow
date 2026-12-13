"""Controlled Recovery Protocol tests (dry-run engine only).

Temporary DBs and mocks only. These tests prove the decision engine
denies without explicit authorization and never touches the
``sending_paused`` latch or historical bounce data. No mail is sent.
"""

import json
import os
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from rflow.models.prospect import Prospect
from rflow.recovery_policy import (
    ALLOW_CANARY,
    DENY,
    evaluate_canary_decision,
    evaluate_recovery_for_prospect,
)
from rflow.state import StateManager

T0 = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
PAUSE = "30-day bounce rate 5/45 exceeded 5% — check list quality before resuming"


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


def full_authorization(**kw):
    auth = {
        "id": "rec-test-1",
        "authorized_by": "operator",
        "created_at": "2026-12-13T09:00:00+00:00",
        "expires_at": "2026-12-20T09:00:00+00:00",
        "max_messages": 3,
        "max_daily_messages": 1,
        "allowlist_prospect_ids": [],
        "prerequisites": {
            "root_causes_documented": True,
            "bounced_addresses_suppressed": True,
            "company_contact_verification_operational": True,
            "dkim_spf_evidence_available": True,
            "dmarc_monitoring_established": True,
            "compliance_requirements_satisfied": True,
        },
    }
    auth.update(kw)
    return auth


async def seed_eligible(sm, email="eligible@firma.cz", estatus="verified",
                        status="queued"):
    pid = await sm.add_prospect(Prospect(
        first_name="Jan", last_name="Novak", title="Owner",
        company="Firma", email=email, email_status=estatus,
        email_verified=(estatus == "verified"), status=status,
    ))
    return await sm.get_prospect(pid)


async def approve_gate(sm, prospect, decision="APPROVED", when=T0):
    await sm.save_company_quality_gate_history(
        id=f"g-{decision.lower()}-{prospect.id[:6]}",
        company_id=getattr(prospect, "company_id", "") or "",
        prospect_id=prospect.id, decision=decision,
        checked_at=when.isoformat())
    await sm.save_company_verification_history(
        id=f"cv-{prospect.id[:6]}",
        company_id=getattr(prospect, "company_id", "") or "",
        prospect_id=prospect.id,
        identity_status="verified", activity_status="active",
        relevance_status="relevant",
        checked_at=when.isoformat(),
        expires_at="2027-01-13T09:00:00+00:00")


def raw(sm, sql, params):
    conn = sqlite3.connect(sm.db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


async def evaluate(sm, auth, prospect, **kw):
    kw.setdefault("now", T0 + timedelta(hours=1))
    return await evaluate_recovery_for_prospect(sm, auth, prospect, **kw)




@pytest.mark.asyncio
async def test_no_authorization_denies_and_pause_untouched(state):
    await state.set_setting("sending_paused", PAUSE)
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    result = await evaluate(state, None, prospect)
    assert result["decision"] == DENY
    assert "no explicit operator" in result["reasons"][0]
    assert await state.get_setting("sending_paused") == PAUSE


@pytest.mark.asyncio
async def test_complete_authorization_allows_canary_decision_only(state):
    await state.set_setting("sending_paused", PAUSE)
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    auth = full_authorization(allowlist_prospect_ids=[prospect.id])
    result = await evaluate(state, auth, prospect)
    assert result["decision"] == ALLOW_CANARY
    assert result["canary_remaining"] == 3
    # dry-run: latch untouched even when the decision is ALLOW
    assert await state.get_setting("sending_paused") == PAUSE


@pytest.mark.asyncio
async def test_missing_prerequisite_denies(state):
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    auth = full_authorization()
    auth["prerequisites"]["dmarc_monitoring_established"] = False
    result = await evaluate(state, auth, prospect)
    assert result["decision"] == DENY
    assert any("dmarc_monitoring_established" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_expired_authorization_denies(state):
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    result = await evaluate(
        state, full_authorization(), prospect,
        now=datetime(2026, 12, 21, tzinfo=UTC))
    assert result["decision"] == DENY
    assert any("expired" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_unverified_and_catchall_denied(state):
    prospect = await seed_eligible(state, email="risky@firma.cz", estatus="risky")
    await approve_gate(state, prospect)
    result = await evaluate(state, full_authorization(), prospect)
    assert result["decision"] == DENY
    assert any("not VERIFIED" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_contacted_not_first_touch_eligible(state):
    prospect = await seed_eligible(state, email="done@firma.cz", status="contacted")
    await approve_gate(state, prospect)
    result = await evaluate(state, full_authorization(), prospect)
    assert result["decision"] == DENY
    assert any("not eligible for a first touch" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_suppressed_denied(state):
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    await state.add_suppression("address", "eligible@firma.cz")
    result = await evaluate(state, full_authorization(), prospect)
    assert result["decision"] == DENY
    assert any("suppressed" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_first_touch_consumed_denied(state):
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    raw(state,
        "INSERT INTO first_touch_reservations (id, environment, normalized_email, state) VALUES (?,?,?,?)",
        ("ft1", state.environment, "eligible@firma.cz", "sent"))
    result = await evaluate(state, full_authorization(), prospect)
    assert result["decision"] == DENY
    assert any("first-touch" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_gate_not_approved_denied(state):
    prospect = await seed_eligible(state)
    # no gate row at all
    result = await evaluate(state, full_authorization(), prospect)
    assert result["decision"] == DENY
    await approve_gate(state, prospect, decision="MANUAL_REVIEW",
                       when=T0 + timedelta(hours=2))
    result = await evaluate(state, full_authorization(), prospect)
    assert result["decision"] == DENY
    assert any("MANUAL_REVIEW" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_canary_budget_exhausted_denies(state):
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    for i, pdate in enumerate(("2026-12-13", "2026-12-12", "2026-12-11")):
        raw(state,
            "INSERT INTO canary_reservations (id, authorization_id, prospect_id, prague_date, state, environment) VALUES (?,?,?,?,?,?)",
            (f"cr-{i}", "rec-test-1", prospect.id, pdate, "sent", state.environment))
    auth = full_authorization(allowlist_prospect_ids=[prospect.id])
    result = await evaluate(state, auth, prospect)
    assert result["decision"] == DENY
    assert result["canary_remaining"] == 0
    assert any("budget exhausted" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_bounce_after_authorization_stops_canary(state):
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    raw(state,
        "INSERT INTO actions (id, action_type, agent, details_json, created_at, environment) VALUES (?,?,?,?,?,?)",
        ("b-after", "bounce", "handler",
         json.dumps({"prospect": "eligible@firma.cz", "bounce_class": "hard"}),
         "2026-12-13T11:00:00+00:00", state.environment))
    result = await evaluate(state, full_authorization(), prospect)
    assert result["decision"] == DENY
    assert any("bounce recorded after authorization" in r for r in result["reasons"])


@pytest.mark.asyncio
async def test_historical_data_unchanged_and_metric_verbatim(state):
    # historical bounce + sends BEFORE authorization
    raw(state,
        "INSERT INTO actions (id, action_type, agent, details_json, created_at, environment) VALUES (?,?,?,?,?,?)",
        ("b-hist", "bounce", "handler",
         json.dumps({"prospect": "old@firma.cz", "bounce_class": "hard"}),
         "2026-12-11T12:40:49", state.environment))
    for i in range(3):
        raw(state,
            "INSERT INTO outbox (id, to_email, kind, step, status, sent_at, environment) VALUES (?,?,?,?,?,?,?)",
            (f"hist-{i}", f"h{i}@firma.cz", "sequence", 1, "sent",
             "2026-12-10T08:39:28+00:00", state.environment))
    before = await state.recent_delivery_feedback(window_days=30)
    prospect = await seed_eligible(state)
    await approve_gate(state, prospect)
    result = await evaluate(state, full_authorization(), prospect)
    after = await state.recent_delivery_feedback(window_days=30)
    assert before == after  # evaluation changed nothing
    assert result["metric"] == after  # reported verbatim, not discounted
    assert result["metric"]["bounces"] >= 1
    count = state  # actions rows still exactly the historical one
    conn = sqlite3.connect(state.db_path)
    n = conn.execute("SELECT count(*) FROM actions WHERE action_type='bounce'").fetchone()[0]
    conn.close()
    assert n == 1


def test_pure_zero_budget_and_gate_override():
    facts = {
        "prospect_id": "p1", "pause_source": "BOUNCE_GUARD",
        "gate_current": True,
        "email_status": "verified", "prospect_status": "queued",
        "suppressed": False, "first_touch_state": "",
        "quality_gate_decision": "", "canary_sent_count": 0,
        "bounce_after_authorization": False, "metric": None,
    }
    auth = full_authorization(max_messages=0, require_gate_approval=False,
                              allowlist_prospect_ids=["p1"])
    assert evaluate_canary_decision(auth, facts, now=T0)["decision"] == DENY
    auth = full_authorization(require_gate_approval=False,
                              allowlist_prospect_ids=["p1"])
    assert evaluate_canary_decision(auth, facts, now=T0)["decision"] == ALLOW_CANARY

