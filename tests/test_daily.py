"""Daily orchestration uses scratch SQLite and fictional, mocked integrations."""

import asyncio
import json
import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import aiosmtplib
import pytest

from rflow.config import DailyWorkflowConfig
from rflow.daily import (
    LOCK,
    PAUSE,
    PREFIX,
    RESEARCH_LAST_KEY,
    DailyWorkflow,
    schedule_status,
)
from rflow.integrations.smtp_mail import SmtpImapProvider
from rflow.models import Company
from tests.test_czech_outreach import config, env, seed, state  # noqa: F401


@pytest.fixture
def daily_config(config):
    config.daily_workflow = DailyWorkflowConfig(enabled=True)
    config.daily_workflow.mode = "research"
    config.compliance.czech_outreach.auto_discover = True
    config.icp.industries = ["Fictional Company 151", "fyzioterapie"]
    config.channels.email.enabled = False
    config.usage.quiet_hours.timezone = "Europe/Prague"
    return config


@pytest.fixture(autouse=True)
def prevent_live_scout(monkeypatch):
    monkeypatch.setattr("rflow.agents.scout.Scout.run", AsyncMock(return_value=0))


@pytest.fixture
def collectors(monkeypatch):
    calls = []
    async def discover(state, config, provider, queries, *, daily_key, max_spend):
        calls.append("discover")
        assert len(queries) == 2 and provider == "serper" and max_spend == 0.10
        run = await state.start_run("discover", params={"daily_key": daily_key})
        company = await state.add_company(Company(name="Example Clinic", domain="clinic.test",
                                                  industry="Fictional Company 151"))
        await state.record_discovery_source(company, run, "Fictional Company 151 Praha, Czech Republic",
                                            "https://clinic.test", "fake", "Example", "",
                                            "review", "Praha, Czech Republic")
        await state.finish_run(run, status="completed", records=1)
        await asyncio.sleep(0)
        return SimpleNamespace(run_id=run, new_companies=1, found=1, queries_ran=2, errors=[])
    async def profile(state, **kwargs):
        calls.append("profile")
        run = await state.start_run("profile", params={"discovery_run_id": kwargs["discovery_run_id"]})
        await state.finish_run(run, status="completed")
        return 1, 0, run
    monkeypatch.setattr("rflow.collectors.discover.run_discovery", discover)
    monkeypatch.setattr("rflow.pipeline.run_profile_stage", profile)
    return calls


NOW = datetime(2026, 1, 15, 8, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_disabled_scheduler_has_no_side_effects(state, daily_config, env, collectors):
    daily_config.daily_workflow.enabled = False
    assert await DailyWorkflow(state, daily_config, env).tick() is None
    assert collectors == []
    assert not await state.get_setting(LOCK)


@pytest.mark.asyncio
async def test_future_start_date_blocks_research_and_dispatch(state, daily_config, env, monkeypatch):
    daily_config.daily_workflow.mode = "outreach"
    daily_config.daily_workflow.start_date = datetime.now(ZoneInfo("Europe/Prague")).date() + timedelta(days=1)
    workflow = DailyWorkflow(state, daily_config, env, brain=SimpleNamespace())
    workflow._research_tick = AsyncMock()
    handler = AsyncMock()
    monkeypatch.setattr("rflow.agents.handler.Handler.run", handler)
    assert await workflow.tick() is None
    workflow._research_tick.assert_not_awaited()
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_once_concurrent_and_next_day(state, daily_config, env, collectors):
    one, two = await asyncio.gather(
        DailyWorkflow(state, daily_config, env).run_due(now=NOW),
        DailyWorkflow(state, daily_config, env).run_due(now=NOW))
    assert sum(r is not None for r in (one, two)) == 1
    report = one or two
    assert report["status"] == "completed"
    assert report["counts"]["contact_blocks"] == 0
    assert collectors == ["discover", "profile"]
    assert await DailyWorkflow(state, daily_config, env).run_due(now=NOW) is None
    next_day = NOW.replace(day=16)
    assert await DailyWorkflow(state, daily_config, env).run_due(now=next_day)
    assert collectors == ["discover", "profile", "discover", "profile"]


@pytest.mark.asyncio
async def test_daily_discovery_uses_expanded_icp_with_configured_spend_cap(
        state, daily_config, env, monkeypatch):
    from rflow.collectors.discover import PROVIDERS
    daily_config.icp.industries.append("example specialty")
    daily_config.icp.geography.append("Example City, Czech Republic")
    queries_seen = []

    async def discover(state, config, provider, queries, *, daily_key, max_spend):
        queries_seen.extend(queries)
        assert provider == "serper" and max_spend == daily_config.daily_workflow.max_spend
        assert daily_key == PREFIX + "2026-01-15"
        return SimpleNamespace(run_id="run-example", new_companies=0, found=0,
                               queries_ran=len(queries), errors=[])

    monkeypatch.setattr("rflow.collectors.discover.run_discovery", discover)
    workflow = DailyWorkflow(state, daily_config, env)
    workflow.record = {"day": "2026-01-15", "counts": {}}
    await workflow._discover()
    assert len(queries_seen) == 6
    assert PROVIDERS["serper"].estimate(queries_seen) <= daily_config.daily_workflow.max_spend
    assert workflow.record["stage"] == "profile"


@pytest.mark.asyncio
async def test_daily_test_run_limits_discovery_to_one_result(
        state, daily_config, env, monkeypatch):
    async def discover(state, config, provider, queries, *, daily_key, max_spend, max_results):
        assert max_results == 1
        return SimpleNamespace(run_id="run-example", new_companies=1, found=1,
                               queries_ran=1, errors=[])

    monkeypatch.setattr("rflow.collectors.discover.run_discovery", discover)
    workflow = DailyWorkflow(state, daily_config, env, discovery_limit=1)
    workflow.record = {"day": "2026-01-15", "counts": {}}
    await workflow._discover()
    assert workflow.record["counts"]["discovery_results"] == 1


@pytest.mark.asyncio
async def test_paid_discovery_respects_daily_cap_and_falls_back_to_osm(state, daily_config, env):
    from rflow import outreach
    from rflow.collectors.discover import build_queries
    run_id = await state.start_run("discover", provider="serper")
    await state.finish_run(run_id, status="completed", cost_usd=daily_config.daily_workflow.max_spend)
    queries = build_queries(daily_config, depth=10, limit=10)
    provider, budget = await outreach._discovery_budget(
        state, daily_config, env, queries, datetime.now(UTC),
    )
    assert provider == "osm" and budget == 0


@pytest.mark.asyncio
async def test_paid_discovery_uses_only_remaining_daily_budget(state, daily_config, env):
    from rflow import outreach
    from rflow.collectors.discover import build_queries
    run_id = await state.start_run("discover", provider="serper")
    await state.finish_run(run_id, status="completed", cost_usd=0.04)
    queries = build_queries(daily_config, depth=10, limit=10)
    provider, budget = await outreach._discovery_budget(
        state, daily_config, env, queries, datetime.now(UTC),
    )
    assert provider == "serper"
    assert budget == pytest.approx(daily_config.daily_workflow.max_spend - 0.04)


@pytest.mark.asyncio
async def test_draft_mode_prepares_ten_and_never_runs_sender(
        state, daily_config, env, monkeypatch):
    from rflow.agents.writer import Writer
    daily_config.daily_workflow.mode = "draft"
    daily_config.channels.email.enabled = True
    writer_run = AsyncMock(return_value=10)
    monkeypatch.setattr(Writer, "run", writer_run)
    brain = SimpleNamespace()
    workflow = DailyWorkflow(state, daily_config, env, brain)
    workflow.record = {"counts": {}}
    await workflow._draft()
    writer_run.assert_awaited_once_with(max_prospects=10)
    assert workflow.record["counts"] == {"emails_generated": 10}

    workflow.run_due = AsyncMock(return_value=None)
    workflow._research_tick = AsyncMock()
    sender = AsyncMock()
    monkeypatch.setattr("rflow.agents.sender.Sender.run", sender)
    await workflow.tick()
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_research_tick_scouts_even_with_an_existing_prospect(
        state, daily_config, env, monkeypatch):
    from rflow.agents.scout import Scout
    from tests.test_czech_outreach import seed
    daily_config.channels.email.enabled = True
    _, prospect, _ = await seed(state, daily_config)
    await state.add_prospect(prospect)
    previous = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
    await state.set_setting(RESEARCH_LAST_KEY, previous)
    workflow = DailyWorkflow(state, daily_config, env, brain=SimpleNamespace())
    workflow._claim_dispatch = AsyncMock(return_value=True)
    workflow._release = AsyncMock()

    async def scout(scout_agent):
        assert await state.get_setting(RESEARCH_LAST_KEY) == previous
        await state.set_setting(RESEARCH_LAST_KEY, datetime.now(UTC).isoformat())

    monkeypatch.setattr(Scout, "run", scout)
    await workflow._research_tick()
    assert await state.get_setting(RESEARCH_LAST_KEY) != previous


@pytest.mark.asyncio
async def test_schedule_time_pause_and_manual(state, daily_config, env, collectors):
    workflow = DailyWorkflow(state, daily_config, env)
    assert await workflow.run_due(now=NOW.replace(hour=7)) is None
    await state.set_setting(PAUSE, "operator")
    assert await workflow.run_due(now=NOW, manual=True) is None
    await state.set_setting(PAUSE, "")
    assert await workflow.run_due(now=NOW.replace(hour=7), manual=True)


@pytest.mark.asyncio
async def test_restart_never_rebuys_completed_discovery(state, daily_config, env, collectors, monkeypatch):
    real = __import__("rflow.collectors.discover", fromlist=["run_discovery"]).run_discovery
    async def interrupted(*args, **kwargs):
        await real(*args, **kwargs)
        raise asyncio.CancelledError
    monkeypatch.setattr("rflow.collectors.discover.run_discovery", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await DailyWorkflow(state, daily_config, env).run_due(now=NOW)
    monkeypatch.setattr("rflow.collectors.discover.run_discovery",
                        AsyncMock(side_effect=AssertionError("Paid repeat")))
    report = await DailyWorkflow(state, daily_config, env).run_due(now=NOW)
    assert report["status"] == "partial" and report["discovery_run_id"]
    assert collectors == ["discover", "profile"]


@pytest.mark.asyncio
async def test_restart_without_discovery_receipt_does_not_retry(state, daily_config, env, collectors, monkeypatch):
    monkeypatch.setattr("rflow.collectors.discover.run_discovery",
                        AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await DailyWorkflow(state, daily_config, env).run_due(now=NOW)
    report = await DailyWorkflow(state, daily_config, env).run_due(now=NOW)
    assert report["status"] == "partial"
    assert collectors == []


@pytest.mark.asyncio
async def test_foreign_live_owner_blocks_and_dead_owner_recovers(state, daily_config, env, collectors, monkeypatch):
    await state.set_setting(LOCK, json.dumps({"pid": 123, "host": "other-host", "token": "other"}))
    assert await DailyWorkflow(state, daily_config, env).run_due(now=NOW) is None
    await state.set_setting(LOCK, json.dumps({"pid": 999999, "host": socket.gethostname(), "token": "dead"}))
    monkeypatch.setattr("rflow.daily._alive", lambda owner: False)
    assert await DailyWorkflow(state, daily_config, env).run_due(now=NOW)


@pytest.mark.asyncio
async def test_profile_failure_does_not_retry_paid_discovery(state, daily_config, env, collectors, monkeypatch):
    monkeypatch.setattr("rflow.pipeline.run_profile_stage", AsyncMock(side_effect=RuntimeError("mock failure")))
    report = await DailyWorkflow(state, daily_config, env).run_due(now=NOW)
    assert report["status"] == "failed" and collectors == ["discover"]
    assert await DailyWorkflow(state, daily_config, env).run_due(now=NOW) is None


@pytest.mark.asyncio
async def test_contact_collection_does_not_require_authorization_or_verification(
        state, daily_config, env, monkeypatch):
    daily_config.channels.email.enabled = True
    _cid, prospect, _grant = await seed(state, daily_config)
    async with state._connect() as db:
        await db.execute("DELETE FROM outreach_authorizations")
        await db.commit()
    from rflow import outreach
    verifier = AsyncMock(side_effect=AssertionError("Unapproved recipient"))
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", verifier)
    assert await outreach.collect_public_contacts(state, daily_config, env) == 1
    verifier.assert_not_called()
    assert await state.get_outreach_authorization(prospect.email) is None


@pytest.mark.asyncio
async def test_campaign_creation_atomic_idempotent(state, config):
    _cid, prospect, _grant = await seed(state, config)
    await state.add_prospect(prospect)
    results = await asyncio.gather(
        state.add_outreach_campaign_once(prospect, "Example subject", "Example body"),
        state.add_outreach_campaign_once(prospect, "Example subject", "Example body"))
    assert sum(bool(r) for r in results) == 1
    assert len(await state.get_campaigns_by_status("draft")) == 1
    assert (await state.get_prospect(prospect.id)).status == "queued"


@pytest.mark.asyncio
async def test_status_is_read_only_and_prague_day_metrics(state, daily_config, env, collectors):
    await DailyWorkflow(state, daily_config, env).run_due(now=NOW)
    status = schedule_status(state.db_path, daily_config, NOW)
    assert status["next_run"].startswith("2026-01-16T09:00")
    assert status["last_run"]["outcomes"]["sent_emails"] == 0
    assert status["daily_limit"] == 5
    daily_config.daily_workflow.mode = "outreach"
    daily_config.channels.email.max_daily_sends = 50
    assert schedule_status(state.db_path, daily_config, NOW)["daily_limit"] == 5
    daily_config.compliance.czech_outreach.reviewed_sending.enabled = True
    ramped = schedule_status(state.db_path, daily_config, NOW)
    assert ramped["daily_limit"] is None
    assert ramped["daily_limit_reason"] == "reviewed_ramp"
    assert ramped["daily_ceiling"] == 50
    # DST offsets are calculated for the scheduled calendar day.
    daily_config.daily_workflow.weekdays = (0, 1, 2, 3, 4, 5, 6)
    await state.set_setting(PREFIX + "2026-03-28", json.dumps({"day": "2026-03-28", "status": "completed"}))
    next_run = schedule_status(state.db_path, daily_config,
                              datetime(2026, 3, 28, 10, tzinfo=UTC))["next_run"]
    assert next_run == "2026-03-29T09:00:00+02:00"


@pytest.mark.asyncio
async def test_daily_report_counts_deduplicated_replies_and_positive_intents(state, daily_config):
    now = datetime.now(UTC)
    day = now.astimezone(ZoneInfo("Europe/Prague")).date().isoformat()
    await state.set_setting(PREFIX + day, json.dumps({
        "day": day, "status": "completed", "counts": {"emails_generated": 1},
    }))
    assert await state.log_inbound_reply_once("provider-message-1", "interested")
    assert not await state.log_inbound_reply_once("provider-message-1", "interested")
    assert await state.log_inbound_reply_once("provider-message-2", "unsubscribe")
    item = await state.add_outbox_item(
        prospect_id="", to_email="team@example.test", subject="Example",
        body="Fictional test message.", send_at=now.isoformat())
    assert item and await state.approve_outbox(item) == 1

    report = schedule_status(state.db_path, daily_config, now)

    assert report["last_run"]["outcomes"]["replies"] == 2
    assert report["last_run"]["outcomes"]["positive_responses"] == 1
    assert report["last_run"]["outcomes"]["approved_emails"] == 1
    assert report["last_run"]["counts"]["emails_generated"] == 1


@pytest.mark.parametrize("update", [
    {"start_time": "25:00"}, {"start_time": "9:00"},
    {"max_spend": 1}, {"profile_limit": 21}, {"timezone": "UTC"},
])
def test_invalid_schedule_config(update):
    with pytest.raises(ValueError):
        DailyWorkflowConfig(**update)


@pytest.mark.asyncio
async def test_workdays_skip_weekend_even_manual_and_next_run_monday(state, daily_config, env, collectors):
    daily_config.daily_workflow.weekdays = (0, 1, 2, 3, 4)
    saturday = datetime(2026, 3, 28, 10, tzinfo=UTC)
    assert await DailyWorkflow(state, daily_config, env).run_due(now=saturday, manual=True) is None
    assert collectors == []
    assert schedule_status(state.db_path, daily_config, saturday)["next_run"] == "2026-03-30T09:00:00+02:00"


def test_daily_schedule_defaults_to_every_day():
    assert DailyWorkflowConfig().weekdays == (0, 1, 2, 3, 4, 5, 6)


@pytest.mark.asyncio
async def test_start_date_holds_schedule_until_configured_day(state, daily_config, env, collectors):
    from datetime import date

    daily_config.daily_workflow.start_date = date(2026, 1, 16)
    assert await DailyWorkflow(state, daily_config, env).run_due(now=NOW, manual=True) is None
    assert collectors == []
    assert schedule_status(state.db_path, daily_config, NOW)["next_run"] == \
        "2026-01-16T09:00:00+01:00"
    assert await DailyWorkflow(state, daily_config, env).run_due(
        now=datetime(2026, 1, 16, 8, tzinfo=UTC), manual=True)
    assert collectors == ["discover", "profile"]


@pytest.mark.parametrize("weekdays", [[], [0, 0], [7]])
def test_invalid_weekdays(weekdays):
    with pytest.raises(ValueError):
        DailyWorkflowConfig(weekdays=weekdays)


@pytest.mark.parametrize("sources", [[], ["osm", "osm"], ["unknown"]])
def test_invalid_allowed_sources(sources):
    with pytest.raises(ValueError):
        DailyWorkflowConfig(allowed_sources=sources)


@pytest.mark.asyncio
async def test_connect_only_backoff_and_reply_to(config, env, monkeypatch):
    config.compliance.czech_outreach.enabled = False
    config.icp.country_code = ""; config.icp.language_code = ""; config.icp.geography = ["Example"]
    monkeypatch.setattr("rflow.outreach.transport_required", AsyncMock(return_value=False))
    smtp = AsyncMock(side_effect=[aiosmtplib.SMTPConnectError("mock"), ({}, "OK")])
    sleep = AsyncMock()
    monkeypatch.setattr("aiosmtplib.send", smtp)
    monkeypatch.setattr("rflow.integrations.smtp_mail.asyncio.sleep", sleep)
    result = await SmtpImapProvider(config, env).send_email("recipient@example.test", "Example", "Example body")
    assert result.ok and result.smtp_attempts == 2
    sleep.assert_awaited_once_with(1)
    first, second = [call.args[0] for call in smtp.await_args_list]
    assert first["Message-ID"] == second["Message-ID"]
    assert first["Reply-To"] == config.persona.email


@pytest.mark.asyncio
@pytest.mark.parametrize("error,uncertain", [
    (aiosmtplib.SMTPDataError(451, "mock"), False),
    (aiosmtplib.SMTPAuthenticationError(535, "mock"), False),
    (TimeoutError("mock"), True),
])
async def test_no_smtp_transaction_retry_or_secret_logging(config, env, monkeypatch, error, uncertain, caplog):
    monkeypatch.setattr("rflow.outreach.transport_required", AsyncMock(return_value=False))
    smtp = AsyncMock(side_effect=error)
    monkeypatch.setattr("aiosmtplib.send", smtp)
    result = await SmtpImapProvider(config, env).send_email("recipient@example.test", "Example", "Example")
    assert not result.ok and result.uncertain is uncertain
    assert smtp.await_count == 1
    assert env.smtp_password not in caplog.text


@pytest.mark.asyncio
async def test_connect_retry_is_bounded(config, env, monkeypatch):
    monkeypatch.setattr("rflow.outreach.transport_required", AsyncMock(return_value=False))
    smtp = AsyncMock(side_effect=aiosmtplib.SMTPConnectError("mock"))
    monkeypatch.setattr("aiosmtplib.send", smtp)
    sleep = AsyncMock()
    monkeypatch.setattr("rflow.integrations.smtp_mail.asyncio.sleep", sleep)
    result = await SmtpImapProvider(config, env).send_email("recipient@example.test", "Example", "Example")
    assert not result.ok and not result.uncertain and smtp.await_count == 3
    assert [c.args[0] for c in sleep.await_args_list] == [1, 2]


def test_mismatched_sender_stays_blocked(config, env):
    from rflow.outreach import sender_problem
    env.smtp_username = "other@sender.example"
    assert sender_problem(SmtpImapProvider(config, env), config)


@pytest.mark.asyncio
async def test_stale_preclaim_block_cannot_overwrite_sent_outbox(state, config):
    _, prospect, _ = await seed(state, config)
    await state.add_prospect(prospect)
    item = await state.add_outbox_item(
        prospect_id=prospect.id, to_email=prospect.email, subject="Example", body="Example",
        send_at="2020-01-01", status="approved")
    assert await state.claim_outbox_item(item)
    await state.update_outbox_item(item, status="sent", sent_at="2026-01-15T08:00:00")
    await state.update_outbox_item(item, expected_status="approved", status="failed", error="stale worker")
    row = await state.get_outbox_item(item)
    assert row["status"] == "sent" and row["error"] == ""


@pytest.mark.asyncio
async def test_sending_requires_successful_imap_phase(state, daily_config, env, monkeypatch):
    from tests.test_czech_outreach import activate
    daily_config.daily_workflow.mode = "outreach"
    daily_config.channels.email.enabled = True
    await activate(state, daily_config)
    monkeypatch.setattr("rflow.main.in_quiet_hours", lambda c: False)
    brain = SimpleNamespace(preflight=AsyncMock(return_value=""),
                            is_within_budget=AsyncMock(return_value=True))
    monkeypatch.setattr(DailyWorkflow, "run_due", AsyncMock(return_value=None))
    handler = AsyncMock(return_value=False)
    sender = AsyncMock()
    monkeypatch.setattr("rflow.agents.handler.Handler.run", handler)
    monkeypatch.setattr("rflow.agents.sender.Sender.run", sender)
    workflow = DailyWorkflow(state, daily_config, env, brain)
    await workflow.tick()
    sender.assert_not_called()
    handler.return_value = True
    await workflow.tick()
    sender.assert_awaited_once()
    await state.set_setting("sending_paused", "operator")
    await workflow.tick()
    assert sender.await_count == 1


@pytest.mark.asyncio
async def test_database_error_never_reaches_sender(state, daily_config, env, monkeypatch):
    import sqlite3
    daily_config.channels.email.enabled = True
    monkeypatch.setattr(DailyWorkflow, "_claim", AsyncMock(side_effect=sqlite3.OperationalError("mock")))
    sender = AsyncMock()
    monkeypatch.setattr("rflow.agents.sender.Sender.run", sender)
    with pytest.raises(sqlite3.OperationalError):
        await DailyWorkflow(state, daily_config, env).tick()
    sender.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_is_serialized_and_scheduler_pause_stops_after_imap(state, daily_config, env, monkeypatch):
    from tests.test_czech_outreach import activate
    daily_config.daily_workflow.mode = "outreach"
    daily_config.channels.email.enabled = True
    await activate(state, daily_config)
    monkeypatch.setattr("rflow.main.in_quiet_hours", lambda c: False)
    monkeypatch.setattr(DailyWorkflow, "run_due", AsyncMock(return_value=None))
    brain = SimpleNamespace(preflight=AsyncMock(return_value=""),
                            is_within_budget=AsyncMock(return_value=True))
    entered, release = asyncio.Event(), asyncio.Event()
    async def inbox(*args):
        entered.set()
        await release.wait()
        await state.set_setting(PAUSE, "operator")
        return True
    handler = AsyncMock(side_effect=inbox)
    sender = AsyncMock()
    monkeypatch.setattr("rflow.agents.handler.Handler.run", handler)
    monkeypatch.setattr("rflow.agents.sender.Sender.run", sender)
    first = asyncio.create_task(DailyWorkflow(state, daily_config, env, brain).tick())
    await entered.wait()
    await DailyWorkflow(state, daily_config, env, brain).tick()
    assert handler.await_count == 1
    release.set()
    await first
    sender.assert_not_called()
    assert not await state.get_setting(LOCK)


@pytest.mark.asyncio
async def test_heartbeat_daily_mode_never_falls_back_to_legacy_after_disable(state, daily_config, env, monkeypatch):
    from rflow import main
    stop = asyncio.Event()
    daily_config._source_path = None
    monkeypatch.setattr(main, "load_config", lambda: daily_config)
    monkeypatch.setattr(main, "load_env", lambda: env)
    monkeypatch.setattr(main, "StateManager", lambda: state)
    monkeypatch.setattr(main, "Brain", lambda *a: SimpleNamespace(provider_label="mock", model="mock"))
    monkeypatch.setattr(main, "sync_sending_mode", AsyncMock())
    monkeypatch.setattr(main, "_interruptible_sleep", AsyncMock(return_value=False))
    legacy = AsyncMock(side_effect=AssertionError("Legacy acquisition must not run"))
    monkeypatch.setattr("rflow.agents.scout.Scout.run", legacy)
    ticks = []
    async def tick(workflow):
        ticks.append(workflow.config.daily_workflow.enabled)
        if len(ticks) == 1:
            daily_config.daily_workflow.enabled = False
        else:
            stop.set()
    monkeypatch.setattr(DailyWorkflow, "tick", tick)
    await main.heartbeat(stop)
    assert ticks == [True, False]
    legacy.assert_not_called()


def test_login_plan_for_heartbeat_is_retired():
    from rflow.daily import launch_plan
    with pytest.raises(ValueError, match="does not support scheduled heartbeat jobs"):
        launch_plan("/example/python", "/example/bin")


@pytest.mark.asyncio
async def test_daily_only_disabled_never_runs_legacy(state, daily_config, env, monkeypatch):
    from rflow import main
    stop = asyncio.Event()
    daily_config._source_path = None
    daily_config.daily_workflow.enabled = False
    monkeypatch.setattr(main, "load_config", lambda: daily_config)
    monkeypatch.setattr(main, "load_env", lambda: env)
    monkeypatch.setattr(main, "StateManager", lambda: state)
    monkeypatch.setattr(main, "Brain", lambda *a: SimpleNamespace(provider_label="mock", model="mock"))
    monkeypatch.setattr(main, "sync_sending_mode", AsyncMock())
    sleep = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "_interruptible_sleep", sleep)
    tick = AsyncMock()
    monkeypatch.setattr(DailyWorkflow, "tick", tick)
    legacy = AsyncMock(side_effect=AssertionError("No legacy path from daily-only mode"))
    monkeypatch.setattr("rflow.agents.scout.Scout.run", legacy)
    await main.heartbeat(stop, daily_only=True)
    tick.assert_awaited_once()
    legacy.assert_not_called()


@pytest.mark.asyncio
async def test_only_scoped_category_one_enters_contact_creation(state, config, env, monkeypatch):
    from rflow import outreach
    from tests.test_czech_outreach import activate
    await seed(state, config)
    await activate(state, config)
    dns = AsyncMock(side_effect=AssertionError("No eligible scoped company"))
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", dns)
    assert await outreach.collect_public_contacts(state, config, env, company_ids=set()) == 0
    dns.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["pause", "suppression"])
async def test_strict_connection_backoff_rechecks_live_guards(state, config, env, monkeypatch, block):
    from rflow import outreach
    from rflow.agents.sender import Sender
    from rflow.operator_center import set_automation

    await set_automation(state, "initial_cold_outreach", True)
    _, prospect, _ = await seed(state, config)
    pid = await state.add_prospect(prospect)
    # Universal Quality Gate: seeded prospect represents a researched company.
    await state.save_company_quality_gate_history(
        id=f"gate-{pid[:12]}",
        company_id=getattr(prospect, "company_id", "") or "",
        prospect_id=pid, decision="APPROVED",
        checked_at=datetime.now(UTC).isoformat())
    await outreach.write_campaigns(state, config)
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat()}))
    smtp = AsyncMock(side_effect=aiosmtplib.SMTPConnectError("mock"))
    monkeypatch.setattr("aiosmtplib.send", smtp)
    monkeypatch.setattr("rflow.agents.sender.sync_sending_mode", AsyncMock())
    async def sleep(_):
        if block == "pause":
            await state.set_setting("sending_paused", "operator")
        else:
            await state.add_suppression("email", prospect.email, reason="opted_out")
    monkeypatch.setattr("rflow.integrations.smtp_mail.asyncio.sleep", sleep)
    sender = Sender(None, state, config, env)
    sender.send_pacing = False
    await sender.run()
    assert smtp.await_count == 1
    assert not await state.get_outbox(status="sent")
