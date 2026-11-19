"""Pre-launch research stays separate from authorization and sending."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from sellbird import outreach
from sellbird.prospecting import add_drafts, build_queue, write_private_queue
from tests.test_czech_outreach import config, env, seed, state  # noqa: F401
from tests.test_personalized import research_file, researched_answer, rules  # noqa: F401


async def scoped_company(state, config):
    cid, prospect, _ = await seed(state, config)
    async with state._connect() as db:
        await db.execute("UPDATE companies SET website=? WHERE id=?", ("https://clinic.test", cid))
        discovery = (await (await db.execute(
            "SELECT run_id FROM discovery_sources WHERE company_id=?", (cid,))).fetchone())[0]
        await db.execute("DELETE FROM outreach_authorizations")
        await db.execute("UPDATE outreach_policy SET activation_json='' WHERE id=1")
        await db.commit()
    config.channels.email.enabled = False
    config.channels.email.require_approval = True
    config.compliance.czech_outreach.legal_name = ""
    config.compliance.czech_outreach.processor_reviewed = False
    return cid, prospect, discovery


@pytest.mark.asyncio
async def test_queue_research_without_sender_or_permission(state, config):
    cid, prospect, run_id = await scoped_company(state, config)
    before = await state.get_outbox()
    queue = await build_queue(state, config, run_id)
    item = queue["items"][0]
    assert item["company_id"] == cid
    assert item["contact_email"] == prospect.email
    assert item["contact_source"] == prospect.source_url
    assert item["public_contacts"][0]["email"] == prospect.email
    assert item["preparation_status"] == "research_ready"
    assert not item["approved_for_sending"]
    assert item["verification_provider"] == "not_recorded"
    assert "no documented contact authorization" in item["outstanding_requirements"]
    assert "Czech sending has not been activated" in item["outstanding_requirements"]
    assert queue["report"]["qualified_prospects"] == 1
    assert queue["report"]["new_companies"] is None
    assert await state.get_outbox() == before
    assert not await state.get_outreach_activation()
    assert not await state.get_outreach_authorization(prospect.email)


@pytest.mark.asyncio
async def test_report_uses_recorded_discovery_counts(state, config):
    _, _, run_id = await scoped_company(state, config)
    await state.log_action("prospecting_discovery_summary", "discover", {
        "run_id": run_id, "found": 3, "new_companies": 1, "known_companies": 2,
    })
    report = (await build_queue(state, config, run_id))["report"]
    assert report["discovery_results"] == 3
    assert report["new_companies"] == 1
    assert report["already_known_companies"] == 2


@pytest.mark.asyncio
async def test_private_draft_remains_non_sendable_and_excludes_contact_from_prompt(
        state, config, rules, approved_product_knowledge):
    cid, prospect, run_id = await scoped_company(state, config)
    queue = await build_queue(state, config, run_id)
    brain = SimpleNamespace(think_json=AsyncMock(return_value={
        "subject": "Telefonní recepce ordinace",
        "body": "Dobrý den, pro zubní ordinaci může být virtuální recepce doplňkem "
                "vyřizování hovorů. Zajímalo by vás toto řešení?",
        "evidence_ids": ["service"],
    }))
    await add_drafts(state, config, brain, run_id, queue, rules, 1)
    item = queue["items"][0]
    assert item["company_id"] == cid and item["preparation_status"] == "draft_ready"
    assert item["draft"]["evidence"] and not item["approved_for_sending"]
    assert prospect.email not in brain.think_json.await_args.args[0]
    assert queue["report"]["drafts_prepared"] == 1
    assert not await state.get_outbox()
    assert not await state.get_prospect_by_email(prospect.email)


@pytest.mark.asyncio
async def test_research_draft_retains_source_and_analysis(
        state, config, rules, tmp_path, approved_product_knowledge):
    _, prospect, run_id = await scoped_company(state, config)
    queue = await build_queue(state, config, run_id)
    brain = SimpleNamespace(think_json=AsyncMock(return_value=researched_answer()))
    path = research_file(tmp_path, prospect)
    await add_drafts(state, config, brain, run_id, queue, rules, 1, path)
    draft = queue["items"][0]["draft"]
    assert draft["analysis"]["uncertainties"]
    assert draft["evidence"][0]["source_url"] == "https://clinic.test/booking"
    assert not queue["items"][0]["approved_for_sending"]


@pytest.mark.asyncio
async def test_suppressed_address_never_gets_a_draft(state, config, rules):
    _, prospect, run_id = await scoped_company(state, config)
    await state.add_suppression("address", prospect.email, "opted_out", "test")
    queue = await build_queue(state, config, run_id)
    brain = SimpleNamespace(think_json=AsyncMock())
    with pytest.raises(ValueError, match="No qualified"):
        await add_drafts(state, config, brain, run_id, queue, rules, 1)
    brain.think_json.assert_not_called()


@pytest.mark.asyncio
async def test_queue_keeps_suppressed_contacts_but_selects_unsuppressed_one(state, config):
    cid, prospect, run_id = await scoped_company(state, config)
    async with state._connect() as db:
        profile_run = (await (await db.execute(
            "SELECT run_id FROM profile_attempts WHERE company_id=?", (cid,))).fetchone())[0]
    source = "https://clinic.test/kontakt"
    await state.add_observation(
        company_id=cid, signal_code="BUSINESS_CONTACT", collector="profile", run_id=profile_run,
        value_text=json.dumps({"kind": "email", "value": "office@clinic.test", "evidence_url": source}),
        evidence_url=source,
    )
    await state.add_suppression("address", prospect.email, "opted_out", "test")
    item = (await build_queue(state, config, run_id))["items"][0]
    assert item["contact_email"] == "office@clinic.test"
    assert {contact["email"]: contact["suppressed"] for contact in item["public_contacts"]} == {
        prospect.email: True, "office@clinic.test": False,
    }


@pytest.mark.asyncio
async def test_unreviewed_verifier_does_not_disclose_contact(state, config, env, monkeypatch):
    _, _, run_id = await scoped_company(state, config)
    forbidden = AsyncMock(side_effect=AssertionError("No external disclosure"))
    monkeypatch.setattr("sellbird.integrations.email_finder.verify_reoon", forbidden)
    assert await outreach.collect_public_contacts(
        state, config, env, discovery_run_id=run_id, verify=True) == 1
    forbidden.assert_not_called()
    prospect = (await state.get_prospects_by_status("new"))[0]
    assert prospect.email_status == "guess" and not prospect.email_verified


@pytest.mark.asyncio
async def test_guarded_reoon_records_provider_and_timestamp(state, config, env, monkeypatch):
    cid, prospect, _ = await seed(state, config)
    async with state._connect() as db:
        run_id = (await (await db.execute(
            "SELECT run_id FROM discovery_sources WHERE company_id=?", (cid,))).fetchone())[0]
    monkeypatch.setattr("sellbird.integrations.email_finder.get_mx_host", AsyncMock(return_value="mx.example"))
    verifier = AsyncMock(return_value={"status": "safe", "catch_all": False})
    monkeypatch.setattr("sellbird.integrations.email_finder.verify_reoon", verifier)
    assert await outreach.collect_public_contacts(
        state, config, env, discovery_run_id=run_id, verify=True) == 1
    queue = await build_queue(state, config, run_id)
    item = queue["items"][0]
    assert item["verification_provider"] == "reoon"
    assert item["verification_result"] == "verified"
    assert item["verification_checked_at"]
    assert queue["report"]["reoon_verified_addresses"] == 1
    assert not item["approved_for_sending"]
    verifier.assert_awaited_once_with(prospect.email, env.reoon_api_key)
    await state.store_outreach_email_check(cid, prospect.email, prospect.source_url, True, True, "guess")
    item = (await build_queue(state, config, run_id))["items"][0]
    assert item["verification_provider"] == "not_recorded"
    assert item["verification_result"] == "guess"


def test_private_queue_never_overwrites_existing_file(tmp_path):
    path = tmp_path / "queue.json"
    write_private_queue(path, {"items": []})
    assert json.loads(path.read_text()) == {"items": []}
    assert path.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        write_private_queue(path, {"items": ["replacement"]})
    assert json.loads(path.read_text()) == {"items": []}


def test_existing_output_fails_before_model_call(tmp_path, monkeypatch, config):
    from sellbird import brain, cli
    from sellbird import config as config_module
    from sellbird import state as state_module

    database = tmp_path / "existing.db"
    database.touch()
    output = tmp_path / "queue.json"
    output.write_text("unchanged")
    monkeypatch.setattr(state_module, "StateManager", lambda: SimpleNamespace(db_path=str(database)))
    monkeypatch.setattr(config_module, "load_config", lambda: config)
    model = Mock()
    monkeypatch.setattr(brain, "Brain", model)
    args = SimpleNamespace(prospecting_action="draft", run_id="run", limit=1,
                           output=str(output), rules="", research="")
    with pytest.raises(SystemExit):
        cli.cmd_prospecting(args)
    model.assert_not_called()
    assert output.read_text() == "unchanged"
