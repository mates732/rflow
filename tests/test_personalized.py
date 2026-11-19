"""Original review drafts use fictional facts and a mocked model only."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from sellbird import workspace_home
from sellbird.knowledge_ingest import (
    preview_knowledge_sources,
    stage_knowledge_candidates,
)
from sellbird.personalized import generate_previews, read_research, read_rules
from sellbird.workspace_home import Home
from tests.test_czech_outreach import config, env, seed, state  # noqa: F401


@pytest.fixture
def rules(tmp_path):
    path = tmp_path / "rules.md"
    path.write_text("---\nsignature: |\n  Example\n  sender.example\n---\n"
                    "Write every email independently. No templates or invented facts.")
    return str(path)


@pytest_asyncio.fixture(autouse=True)
async def individually_approved_source_knowledge(state, tmp_path, monkeypatch):
    root = tmp_path / "source-home"
    source = root / "docs" / "SOURCE_OF_TRUTH.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        "---\napproval_status: pending_human_review\nverification_status: unverified\n---\n"
        "# Knowledge review\n\n"
        "## Product information\n\n"
        "### Fictional service — produkt nabízený zákazníkům\n\n"
        "The fictional service offers individually designed virtual assistants.\n",
        encoding="utf-8",
    )
    config_fixture = Path(__file__).parent / "fixtures" / "sellbird.yaml"
    (root / "sellbird.yaml").write_text(config_fixture.read_text(encoding="utf-8"))
    home = Home.for_root(root)
    monkeypatch.setattr(workspace_home, "default_home", lambda: home)
    candidates = preview_knowledge_sources(root)["candidates"]
    await stage_knowledge_candidates(
        state, [item["candidate_id"] for item in candidates], root,
    )
    for entry in await state.list_knowledge_entries():
        assert await state.review_knowledge_entry(
            entry["id"], "approved", verification_status="operator_verified",
        )


async def lead(state, config, address="info@clinic.test"):
    _, prospect, _ = await seed(state, config, email=address, source=f"https://{address.split('@')[1]}/kontakt")
    await state.add_prospect(prospect)
    async with state._connect() as db:
        await db.execute("UPDATE companies SET website=? WHERE id=?",
                         (f"https://{address.split('@')[1]}", prospect.company_id))
        discovery = (await (await db.execute(
            "SELECT run_id FROM discovery_sources WHERE company_id=? ORDER BY rowid DESC LIMIT 1",
            (prospect.company_id,))).fetchone())[0]
        profile = (await (await db.execute(
            "SELECT run_id FROM profile_attempts WHERE company_id=? ORDER BY rowid DESC LIMIT 1",
            (prospect.company_id,))).fetchone())[0]
        await db.execute("UPDATE runs SET params_json=? WHERE id=?",
                         (json.dumps({"discovery_run_id": discovery}), profile))
        await db.commit()
    prospect.personalization_notes = json.dumps({"discovery_run_id": discovery})
    return prospect


@pytest.mark.asyncio
async def test_original_preview_signature_evidence_and_no_database_writes(state, config, rules):
    prospect = await lead(state, config)
    config.product.description = "UNVERIFIED_PRODUCT_CONFIG_CANARY"
    config.compliance.czech_outreach.value_proposition = "UNVERIFIED_VALUE_PROPOSITION_CANARY"
    config.product.offer.entry = "UNVERIFIED_OFFER_CANARY"
    prospect.personalization_notes = json.dumps({
        "discovery_run_id": json.loads(prospect.personalization_notes)["discovery_run_id"],
        "note": "UNVERIFIED_SCOUT_NOTE_CANARY",
    })
    model = AsyncMock(return_value={
        "subject": "Telefonicka recepce ordinace",
        "body": "Dobry den, pro zubni ordinaci v Praze muze byt virtualni recepce "
                "doplnkem obsluhy telefonu. Mate zajem zjistit, zda by byla vhodna i pro vas?",
        "evidence_ids": ["service", "location"],
    })
    async with state._connect() as db:
        before = await (await db.execute("SELECT COUNT(*) FROM actions")).fetchone()
    results = await generate_previews(state, config, SimpleNamespace(think_json=model), [prospect], rules)
    assert results[0]["body"].endswith("Example\nsender.example")
    assert results[0]["status"] == "draft_review_only"
    assert results[0]["factual_review_required"] and not results[0]["sending_enabled"]
    prompt = model.await_args.args[0]
    assert "Do not use any fixed email template" in prompt
    assert "APPROVED PRODUCT KNOWLEDGE" in prompt
    assert "Source: docs/SOURCE_OF_TRUTH.md" in prompt
    assert "UNVERIFIED_PRODUCT_CONFIG_CANARY" not in prompt
    assert "UNVERIFIED_VALUE_PROPOSITION_CANARY" not in prompt
    assert "UNVERIFIED_OFFER_CANARY" not in prompt
    assert "UNVERIFIED_SCOUT_NOTE_CANARY" not in prompt
    assert prospect.email not in prompt and "private://consent-record" not in prompt
    assert "evidence_ids" in prompt
    assert not await state.get_outbox()
    assert not await state.get_campaigns_by_status("draft")
    async with state._connect() as db:
        assert await (await db.execute("SELECT COUNT(*) FROM actions")).fetchone() == before


@pytest.mark.asyncio
async def test_personalized_preview_fails_closed_without_approved_source(state, config, rules, tmp_path):
    from sellbird.workspace_home import Home, use_home

    prospect = await lead(state, config)
    model = AsyncMock()
    with use_home(Home.for_root(tmp_path / "workspace-without-source")):
        with pytest.raises(ValueError, match="individually approved Source of Truth"):
            await generate_previews(
                state, config, SimpleNamespace(think_json=model), [prospect], rules,
            )
    model.assert_not_called()


@pytest.mark.asyncio
async def test_repeated_template_is_rejected_even_with_separate_model_calls(state, config, rules):
    one = await lead(state, config)
    two = await lead(state, config, "info@another.test")
    model = AsyncMock(return_value={"subject": "Example", "body": "Dobry den, nabizime virtualni recepci "
        "pro vasi zubni ordinaci. Chcete ji poznat?", "evidence_ids": ["service"]})
    with pytest.raises(ValueError, match="same email"):
        await generate_previews(state, config, SimpleNamespace(think_json=model), [one, two], rules)
    assert model.await_count == 2
    assert not await state.get_outbox()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"evidence_ids": ["invented"]}, {"evidence_ids": ["business"]},
    {"body": "AI assistant pro vas"}, {"body": "Kontaktujte invented@example.test"},
    {"body": "{{company}}"}, {"body": " \n "}, {"body": "slovo " * 101},
    {"body": "Example\nsender.example"},
    {"subject": "Example: recepce"}, {"body": "Sluzby: telefon. Nabidka: demo?"},
])
async def test_unusable_model_output_is_explicit_failure(state, config, rules, change):
    prospect = await lead(state, config)
    answer = {"subject": "Example", "body": "Dobry den, zajima vas virtualni recepce?",
              "evidence_ids": ["service"]}
    answer.update(change)
    model = AsyncMock(return_value=answer)
    with pytest.raises(ValueError):
        await generate_previews(state, config, SimpleNamespace(think_json=model), [prospect], rules)
    assert not await state.get_outbox()


@pytest.mark.asyncio
async def test_missing_provenance_never_calls_model(state, config, rules):
    prospect = await lead(state, config)
    prospect.personalization_notes = "{}"
    model = AsyncMock()
    with pytest.raises(ValueError, match="provenance"):
        await generate_previews(state, config, SimpleNamespace(think_json=model), [prospect], rules)
    model.assert_not_called()


def test_private_rules_loader_preserves_config_and_requires_signature(config, rules, tmp_path):
    before = config.model_dump()
    signature, instructions = read_rules(config, rules)
    assert signature == "Example\nsender.example" and "No templates" in instructions
    assert config.model_dump() == before
    broken = tmp_path / "broken.md"
    broken.write_text("No metadata")
    with pytest.raises(ValueError):
        read_rules(config, str(broken))


def research_file(tmp_path, prospect, **change):
    fact = {"id": "research_booking", "value": "Offers online booking for hygiene.",
            "source_url": f"https://{prospect.email.split('@')[1]}/booking",
            "fetched_at": "2026-01-01T10:00:00Z"}
    fact.update(change)
    other = dict(fact, id="research_reception", value="Has an existing human reception.")
    path = tmp_path / "research.json"
    path.write_text(json.dumps({prospect.company_id: [fact, other]}))
    return str(path)


def researched_answer():
    return {
        "subject": "Telefon jako doplnek rezervaci",
        "body": "Dobry den, nabizite online objednani na hygienu. Virtualni recepce muze "
                "doplnit tento zpusob rezervace. Jak dnes resite telefonicke dotazy?",
        "evidence_ids": ["research_booking"],
        "analysis": {
            "supported_details": ["Online hygiene booking and existing reception."],
            "fit_hypothesis": "Possible complement, not a replacement.",
            "uncertainties": ["Booking integration and current phone handling are unknown."],
        },
    }


@pytest.mark.asyncio
async def test_research_is_sourced_fenced_and_analyzed_without_reprofiling(state, config, rules, tmp_path):
    prospect = await lead(state, config)
    path = research_file(tmp_path, prospect)
    model = AsyncMock(return_value=researched_answer())
    result = await generate_previews(
        state, config, SimpleNamespace(think_json=model), [prospect], rules, path)
    assert result[0]["analysis"]["uncertainties"]
    assert result[0]["evidence"][0]["source_url"].endswith("/booking")
    assert result[0]["evidence"][0]["fetched_at"] == "2026-01-01T10:00:00Z"
    prompt = model.await_args.args[0]
    assert "Offers online booking for hygiene." in prompt
    assert "not a replacement" in prompt and "Medical advice" in prompt
    assert prospect.email not in prompt
    assert not await state.get_outbox()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"source_url": "https://different.example/booking"},
    {"source_url": "http://clinic.test/booking"},
    {"source_url": "https://secret@clinic.test/booking"},
    {"source_url": "https://clinic.test:8443/booking"},
    {"source_url": "https://clinic.test:notaport/booking"},
    {"id": "business"},
    {"fetched_at": "2026-01-01T10:00:00"},
    {"fetched_at": "2999-01-01T10:00:00Z"},
    {"value": " \n "},
    {"value": "Contact info@clinic.test"},
])
async def test_invalid_research_never_calls_model(state, config, rules, tmp_path, change):
    prospect = await lead(state, config)
    path = research_file(tmp_path, prospect, **change)
    model = AsyncMock()
    with pytest.raises(ValueError):
        await generate_previews(state, config, SimpleNamespace(think_json=model),
                                [prospect], rules, path)
    model.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"analysis": None}, {"evidence_ids": ["service"]},
])
async def test_researched_email_requires_analysis_and_specific_fact(
        state, config, rules, tmp_path, change):
    prospect = await lead(state, config)
    answer = researched_answer()
    answer.update(change)
    model = AsyncMock(return_value=answer)
    with pytest.raises(ValueError, match="analysis"):
        await generate_previews(state, config, SimpleNamespace(think_json=model),
                                [prospect], rules, research_file(tmp_path, prospect))


@pytest.mark.asyncio
async def test_researched_email_rejects_unconfirmed_demo_offer(state, config, rules, tmp_path):
    prospect = await lead(state, config)
    answer = researched_answer()
    answer["body"] = (
        "Dobry den, nabizite online objednani na hygienu. "
        "Meli byste zajem o demo verzi?"
    )
    model = AsyncMock(return_value=answer)
    with pytest.raises(ValueError, match="availability is not confirmed"):
        await generate_previews(
            state, config, SimpleNamespace(think_json=model), [prospect], rules,
            research_file(tmp_path, prospect),
        )


@pytest.mark.asyncio
async def test_research_scope_and_duplicates_are_rejected(state, config, rules, tmp_path):
    prospect = await lead(state, config)
    path = research_file(tmp_path, prospect)
    raw = json.loads(open(path).read())
    facts = raw.pop(prospect.company_id)
    raw["unselected"] = facts
    with open(path, "w") as file:
        json.dump(raw, file)
    model = AsyncMock()
    with pytest.raises(ValueError, match="exactly"):
        await generate_previews(state, config, SimpleNamespace(think_json=model),
                                [prospect], rules, path)
    model.assert_not_called()
    facts[1]["id"] = facts[0]["id"]
    with open(path, "w") as file:
        json.dump({prospect.company_id: facts}, file)
    with pytest.raises(ValueError, match="uniquely"):
        read_research(path)


@pytest.mark.asyncio
async def test_blank_location_cannot_be_cited_as_evidence(state, config, rules):
    prospect = await lead(state, config)
    async with state._connect() as db:
        await db.execute("UPDATE companies SET location='' WHERE id=?", (prospect.company_id,))
        await db.commit()
    model = AsyncMock(return_value={"subject": "Telefon",
        "body": "Dobry den, zajima vas demo?", "evidence_ids": ["location"]})
    with pytest.raises(ValueError, match="nonexistent"):
        await generate_previews(state, config, SimpleNamespace(think_json=model),
                                [prospect], rules)


@pytest.mark.asyncio
async def test_client_contexts_are_not_shared_between_model_calls(state, config, rules):
    one = await lead(state, config)
    two = await lead(state, config, "info@another.test")
    private_phrase = "UNIQUE_FIRST_CLIENT_CONTEXT"
    model = AsyncMock(side_effect=[
        {"subject": "One", "body": private_phrase + " Pro ordinaci mate otazku k recepci?",
         "evidence_ids": ["service"]},
        {"subject": "Two", "body": "Dobry den, mate zajem poznat telefonni recepci?",
         "evidence_ids": ["service"]},
    ])
    result = await generate_previews(state, config, SimpleNamespace(think_json=model),
                                    [one, two], rules)
    assert private_phrase not in model.await_args_list[1].args[0]
    assert result[1]["company_id"] == two.company_id


@pytest.mark.asyncio
async def test_second_initial_outreach_and_changed_identity_are_blocked(state, config, rules):
    prospect = await lead(state, config)
    model = AsyncMock()
    await state.update_prospect_status(prospect.id, "contacted")
    with pytest.raises(ValueError, match="already contacted"):
        await generate_previews(state, config, SimpleNamespace(think_json=model), [prospect], rules)
    prospect.email = "someone@another.test"
    with pytest.raises(ValueError, match="identity"):
        await generate_previews(state, config, SimpleNamespace(think_json=model), [prospect], rules)
    model.assert_not_called()
