"""Phase 7.2: authoritative stage planner, dashboard/Go consistency, and idempotency.

All tests run against temporary SQLite databases with mocked providers. The live
database is never touched and no provider is contacted.
"""

import asyncio
import sqlite3

import pytest
from fastapi.testclient import TestClient

import sellbird.dashboard as dash
from sellbird.acquisition_engine import AcquisitionEngine
from sellbird.config import EnvConfig, load_config
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.signals import seed_signal_catalog
from sellbird.state import StateManager

ORIGIN = "http://127.0.0.1:5555"


async def _new_config(tmp_path):
    config_path = tmp_path / "sellbird.local.yaml"
    config_path.write_text(
        "persona:\n  name: Example Operator\n  company: Example Company\n"
        "  role: Owner\n  email: operator@example.com\n  linkedin: ''\n  tone: Professional\n"
        "product:\n  name: Example product\n  description: Example service\n"
        "  pricing: Example pricing\n  key_benefits: [Example benefit]\n"
        "  objection_responses: {example: Example response}\n"
        "icp:\n  industries: [example services]\n  company_size: any\n"
        "  geography: [Example City]\n  titles: [Owner]\n",
        encoding="utf-8",
    )
    return config_path


async def _engine_setup(tmp_path):
    db_path = tmp_path / "data" / "sellbird.db"
    config_path = await _new_config(tmp_path)
    state = StateManager(db_path=str(db_path))
    await state.init_db()
    config = load_config(str(config_path))
    config.compliance.czech_outreach.verifier = "reoon"
    config.compliance.czech_outreach.processor_reviewed = True
    config.compliance.czech_outreach.processor_evidence_ref = "https://example.com/review"
    env = EnvConfig(reoon_api_key="test-key")
    return state, AcquisitionEngine(state, config, env), config_path


async def _validated_profiled_company(state, company_id, domain="business.example", checked=False):
    """A company with a fresh, validated profile (eligible for contact extraction)."""
    await state.add_company(Company(
        id=company_id, name="Example Services", domain=domain,
        website=f"https://{domain}", industry="example services",
    ))
    async with state._connect() as db:
        await db.execute(
            "UPDATE companies SET profile_checked_at=CURRENT_TIMESTAMP, "
            "prospects_checked_at=NULL WHERE id=?", (company_id,))
        await db.execute(
            """INSERT INTO profile_attempts
               (id, company_id, run_id, status, identity_status)
               VALUES (?, ?, 'profile-run', 'completed', 'validated')""",
            (f"attempt-{company_id}", company_id),
        )
        await db.commit()
    if checked:
        await state.mark_prospects_checked(company_id)
    await seed_signal_catalog(state)
    await state.set_signal_status("BUSINESS_CONTACT", "confirmed")
    return company_id


async def _unprofiled_company(state, company_id, domain="needs-profile.example"):
    await state.add_company(Company(
        id=company_id, name="Needs Profile", domain=domain, website=f"https://{domain}",
        industry="example services",
    ))
    return company_id


# ── Planner selection ──


@pytest.mark.asyncio
async def test_planner_prioritizes_profiling_over_contact_extraction(tmp_path):
    state, engine, _ = await _engine_setup(tmp_path)
    await _unprofiled_company(state, "c1")
    await _validated_profiled_company(state, "c2")
    plan = await engine.plan()
    assert plan["next_stage"] == "profile"
    assert plan["eligible_ids"] == ["c1"]
    assert plan["eligible_count"] == 1
    assert plan["can_start"] is True


@pytest.mark.asyncio
async def test_planner_selects_find_emails_for_357_genuinely_eligible(tmp_path):
    """The 357-business scenario: every one profiled+validated, none needing
    profile, all due for contact extraction → email discovery is next."""
    state, engine, _ = await _engine_setup(tmp_path)
    ids = [f"c{i:03d}" for i in range(357)]
    for cid in ids:
        await _validated_profiled_company(state, cid)
    plan = await engine.plan()
    assert plan["next_stage"] == "find_emails"
    # The plan presents one profile_limit batch for approval; all 357 are
    # eligible for the stage, and the batch is drawn from them.
    assert plan["eligible_count"] == len(plan["eligible_ids"])
    assert plan["eligible_count"] <= 357
    assert set(plan["eligible_ids"]) <= set(ids)
    assert plan["can_start"] is True


@pytest.mark.asyncio
async def test_planner_does_not_reprocess_fresh_validated_profiles(tmp_path):
    state, engine, _ = await _engine_setup(tmp_path)
    await _validated_profiled_company(state, "c1")
    plan = await engine.plan()
    # Fresh validated profile: nothing to profile, contacts due → find_emails.
    assert plan["next_stage"] == "find_emails"
    assert plan["eligible_ids"] == ["c1"]


@pytest.mark.asyncio
async def test_planner_skips_stages_without_eligible_work(tmp_path):
    """Every real stage has no executable work → falls back to discovery."""
    state, engine, _ = await _engine_setup(tmp_path)
    await _validated_profiled_company(state, "c1", checked=True)
    plan = await engine.plan()
    assert plan["next_stage"] == "discover"
    assert plan["eligible_ids"] == []
    assert plan["can_start"] is True


@pytest.mark.asyncio
async def test_planner_verified_addresses_are_not_verified_again(tmp_path):
    state, engine, _ = await _engine_setup(tmp_path)
    await _validated_profiled_company(state, "c1", checked=True)
    await state.mark_prospects_checked("c1")
    pid = await state.add_prospect(Prospect(
        company_id="c1", email="owner@business.example", email_status="verified",
        email_verified=True, source="company_inbox", source_url="https://business.example/contact",
        company="Example Services", title="Public mailbox",
    ))
    await state.store_outreach_email_check(
        "c1", "owner@business.example", "https://business.example/contact",
        True, True, "verified", verifier="reoon",
    )
    await state.update_prospect_email(pid, "owner@business.example", "verified")
    plan = await engine.plan()
    # Verified addresses are not offered to verification again; the pipeline
    # moves on (here to draft, since the verified contact is writable).
    assert plan["next_stage"] == "draft"
    assert plan["next_stage"] != "verify_emails"
    assert plan["eligible_ids"] == [pid]


# ── Dashboard and backend select the same stage ──


@pytest.fixture
def plan_env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "sellbird.db"
    config_path = asyncio.run(_new_config(tmp_path))
    monkeypatch.setattr(dash, "DB_PATH", db_path)
    monkeypatch.setattr(dash, "_resolve_config_file", lambda: config_path)
    monkeypatch.setattr(dash, "_acquisition_task", None)
    monkeypatch.setattr(dash, "_acquisition_report", None)
    dash.token_store.configure(data / "dashboard-token")
    asyncio.run(StateManager(db_path=str(db_path)).init_db())
    return {"db": db_path, "config": config_path, "token": dash.token_store.get()}


@pytest.fixture
def plan_client(plan_env):
    with TestClient(
        dash.app,
        base_url=ORIGIN,
        headers={"Authorization": f"Bearer {plan_env['token']}"},
    ) as test_client:
        yield test_client


def _add_companies_direct(plan_env, company_ids):
    async def _go():
        state = StateManager(db_path=str(plan_env["db"]))
        await state.init_db()
        for cid in company_ids:
            await _validated_profiled_company(state, cid)
    asyncio.run(_go())


def test_backend_plan_and_dashboard_live_status_select_same_stage(plan_env, plan_client):
    _add_companies_direct(plan_env, ["c1", "c2"])
    backend = plan_client.get("/api/acquisition/plan").json()
    live = plan_client.get("/api/live-status").json()
    assert backend["next_stage"] == live["plan"]["next_stage"]
    assert backend["eligible_count"] == live["plan"]["eligible_count"]
    assert set(backend["eligible_ids"]) == set(live["plan"]["eligible_ids"])
    assert backend["next_stage"] == "find_emails"
    assert live["next_tab"] == "controls"


# ── Go executes exactly the stage displayed ──


@pytest.fixture
def go_env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "sellbird.db"
    config_path = asyncio.run(_new_config(tmp_path))
    monkeypatch.setattr(dash, "DB_PATH", db_path)
    monkeypatch.setattr(dash, "_resolve_config_file", lambda: config_path)
    monkeypatch.setattr(dash, "_acquisition_task", None)
    monkeypatch.setattr(dash, "_acquisition_report", None)
    dash.token_store.configure(data / "dashboard-token")
    asyncio.run(StateManager(db_path=str(db_path)).init_db())
    return {"db": db_path, "config": config_path, "token": dash.token_store.get()}


@pytest.fixture
def go_client(go_env, monkeypatch):
    started = []

    async def run(self, job_id):
        started.append(job_id)

    monkeypatch.setattr(AcquisitionEngine, "run", run)
    with TestClient(
        dash.app,
        base_url=ORIGIN,
        headers={"Authorization": f"Bearer {go_env['token']}"},
    ) as test_client:
        yield test_client, started


def _seed_find_emails(go_env):
    async def _go():
        state = StateManager(db_path=str(go_env["db"]))
        await state.init_db()
        await _validated_profiled_company(state, "c1")
    asyncio.run(_go())


def test_go_executes_exactly_the_displayed_stage(go_client, go_env):
    client, started = go_client
    _seed_find_emails(go_env)
    plan = client.get("/api/acquisition/plan").json()
    assert plan["next_stage"] == "find_emails"
    assert plan["eligible_ids"] == ["c1"]

    response = client.post(
        "/api/acquisition/start/next",
        json={"planned": plan},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["stage"] == "find_emails"
    assert body["job_id"]
    assert started == [body["job_id"]]
    with sqlite3.connect(go_env["db"]) as db:
        row = db.execute(
            "SELECT stage, progress_json FROM acquisition_jobs WHERE id=?",
            (body["job_id"],)).fetchone()
    assert row[0] == "find_emails"
    import json
    progress = json.loads(row[1])
    assert progress["eligible_ids"] == ["c1"]
    assert progress["processed"] == 0
    assert progress["remaining"] == 1
    status = client.get("/api/acquisition/status").json()["job"]
    assert status["stage"] == "find_emails"


def test_stale_plan_cannot_silently_execute_a_different_stage(go_client, go_env):
    """The plan displayed (find_emails) is stale: a business needing profiling
    appeared, so recalculating selects profile. Go must refuse and return the
    updated plan."""
    client, started = go_client
    asyncio.run(StateManager(db_path=str(go_env["db"])).set_setting(
        "operator_center.pause_all", ""))
    # Plan displayed: find_emails (c1 is profiled+validated, due for contacts).
    _seed_find_emails(go_env)
    displayed = client.get("/api/acquisition/plan").json()
    assert displayed["next_stage"] == "find_emails"

    # Eligibility changes before Go: c2 needs profiling first.
    async def _add():
        state = StateManager(db_path=str(go_env["db"]))
        await state.init_db()
        await _unprofiled_company(state, "c2")
    asyncio.run(_add())
    updated = client.get("/api/acquisition/plan").json()
    assert updated["next_stage"] == "profile"

    response = client.post(
        "/api/acquisition/start/next",
        json={"planned": displayed},
    )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["success"] is False
    assert "plan" in body
    assert body["plan"]["next_stage"] == "profile"
    assert started == []  # nothing executed


def test_permission_changes_between_planning_and_execution_are_respected(
    go_client, go_env, monkeypatch
):
    from sellbird.operator_center import set_automation

    client, started = go_client
    _seed_find_emails(go_env)
    plan = client.get("/api/acquisition/plan").json()
    assert plan["can_start"] is True
    assert plan["next_stage"] == "find_emails"

    async def _revoke():
        state = StateManager(db_path=str(go_env["db"]))
        await state.init_db()
        await set_automation(state, "lead_discovery", False)
    asyncio.run(_revoke())

    response = client.post(
        "/api/acquisition/start/next",
        json={"planned": plan},
    )
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["success"] is False
    assert "permission" in body["message"].lower()
    assert started == []


def test_pause_all_blocks_go(go_client, go_env):
    client, started = go_client
    asyncio.run(StateManager(db_path=str(go_env["db"])).set_setting(
        "operator_center.pause_all", "1"))
    _seed_find_emails(go_env)
    plan = client.get("/api/acquisition/plan").json()

    response = client.post(
        "/api/acquisition/start/next",
        json={"planned": plan},
    )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["success"] is False
    assert "Pause All" in body["message"]
    assert started == []


def test_concurrent_go_is_refused_while_a_job_is_active(go_client, go_env):
    client, started = go_client
    _seed_find_emails(go_env)
    first = client.post(
        "/api/acquisition/start/next",
        json={"planned": client.get("/api/acquisition/plan").json()},
    )
    assert first.status_code == 200
    second = client.post(
        "/api/acquisition/start/next",
        json={"planned": client.get("/api/acquisition/plan").json()},
    )
    assert second.status_code == 409
    assert "already active" in second.json()["message"]
    assert started == [first.json()["job_id"]]


# ── Idempotency / persisted progress ──


@pytest.mark.asyncio
async def test_draft_generation_does_not_create_duplicates(tmp_path):
    state, _engine, _ = await _engine_setup(tmp_path)
    await _validated_profiled_company(state, "c1", checked=True)
    await state.mark_prospects_checked("c1")
    pid = await state.add_prospect(Prospect(
        company_id="c1", email="owner@business.example", email_status="verified",
        email_verified=True, source="company_inbox", source_url="https://business.example/contact",
        company="Example Services", title="Public mailbox",
    ))
    from sellbird.models.campaign import Campaign, EmailStep

    def campaign():
        return Campaign(
            id="", name="Draft", prospect_ids=[pid],
            sequence=[EmailStep(step=1, subject="S", body="B")], status="draft",
        )

    saved = await state.add_private_draft_once(
        campaign(), await state.get_prospect(pid),
        subject="S", body="B", send_at="2025-01-01T00:00:00", provider="smtp",
    )
    repeated = await state.add_private_draft_once(
        campaign(), await state.get_prospect(pid),
        subject="S", body="B", send_at="2025-01-01T00:00:00", provider="smtp",
    )
    assert saved
    assert not repeated
