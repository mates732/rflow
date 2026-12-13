"""The dashboard's Feedback buttons reach the Writer.

Campaign feedback is guidance for every email written next; feedback on a
contact is used when rFlow writes to that contact. Before this, the notes
were stored and nothing read them.
"""

from types import SimpleNamespace

import pytest
import pytest_asyncio

from rflow import workspace_home
from rflow.agents.writer import Writer
from rflow.knowledge_ingest import (
    preview_knowledge_sources,
    stage_knowledge_candidates,
)
from rflow.models.campaign import Campaign
from rflow.models.prospect import Prospect
from rflow.state import StateManager
from rflow.workspace_home import Home

SEQ = [{"step": 1, "subject": "quick one", "body": "Hi {{first_name}}, who answers at {{company}}?",
        "delay_days": 0}]


class RecordingBrain:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []
        self.prompt_contexts = []

    def load_skills_for_agent(self, name):
        return ""

    def load_prompt(self, name, **kw):
        self.prompt_contexts.append(kw)
        return kw.get("approved_product_knowledge", "prompt")

    async def think_json(self, prompt, **kw):
        self.prompts.append(prompt)
        if kw.get("task") == "research_to_email_strategy":
            return {
                "key_findings": ["A published customer-service line."],
                "primary_opportunity": "Routine phone questions",
                "product_connection": "A virtual receptionist can answer routine calls.",
                "value_proposition": "Less time on repeated questions.",
                "verified_vs_hypothesis": "The phone line is published.",
                "reason_to_respond": "The published line may receive routine questions.",
                "can_proceed": True,
            }
        return self.reply


def config(provider):
    return SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(provider=provider, require_approval=True)),
        product=SimpleNamespace(
            name="P", description="D", key_benefits=[], pricing="",
            offer=SimpleNamespace(entry=""),
        ),
        persona=SimpleNamespace(name="S", company="C", role="R", tone="t"),
        humanizer=SimpleNamespace(enabled=False),
    )


def writer(brain, state, provider):
    w = Writer(brain, state, config(provider))
    w.skills = ""   # run() loads these; the tests call the prompt builders directly
    return w


@pytest_asyncio.fixture
async def state(tmp_path):
    s = StateManager(str(tmp_path / "w.db"))
    await s.init_db()
    return s


@pytest_asyncio.fixture
async def approved_product_knowledge(state, tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    source = root / "docs" / "SOURCE_OF_TRUTH.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        "---\napproval_status: pending_human_review\nverification_status: unverified\n---\n"
        "# Knowledge review\n\n"
        "## Product information\n\n"
        "### Fictional service — produkt nabízený zákazníkům\n\n"
        "Confirmed information: the fictional service offers individually designed "
        "virtual assistants.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(workspace_home, "default_home", lambda: Home.for_root(root))
    candidates = preview_knowledge_sources(root)["candidates"]
    await stage_knowledge_candidates(
        state, [item["candidate_id"] for item in candidates], root,
    )
    [entry] = await state.list_knowledge_entries()
    assert entry["approved"] == 0
    assert await state.review_knowledge_entry(
        entry["id"], "approved", verification_status="operator_verified",
    )
    return root


async def prospect(state, first):
    return await state.add_prospect(Prospect(
        first_name=first, last_name="Doe", title="Owner", company=f"{first} Co",
        industry="Roofing", email=f"{first.lower()}@x.test", email_status="verified"))


@pytest.mark.asyncio
async def test_sequence_prompt_gets_campaign_notes_but_never_one_contacts(
        state, approved_product_knowledge):
    pid = await prospect(state, "Ana")
    other = await prospect(state, "Ben")
    cid = await state.add_campaign(Campaign(
        id="", name="Denver roofers", prospect_ids=[pid],
    ))
    await state.add_feedback("campaign", cid, "Too long.\nDrop the question about reviews.")
    await state.add_feedback("contact", pid, "She is the owner's daughter; keep it warm.")
    await state.add_feedback("contact", other, "Not relevant to Ana.")

    brain = RecordingBrain(SEQ)
    await writer(brain, state, "instantly")._write_sequence([await state.get_prospect(pid)])
    [prompt] = brain.prompts
    assert "OWNER FEEDBACK" in prompt
    assert "on campaign 'Denver roofers': Too long. Drop the question about reviews." in prompt
    # The template goes to the whole batch: a note about Ana must not reach it.
    assert "owner's daughter" not in prompt and "on Ana Doe" not in prompt


@pytest.mark.asyncio
async def test_personal_email_prompt_carries_that_contacts_feedback(
        state, approved_product_knowledge):
    pid = await prospect(state, "Cara")
    await state.add_feedback("contact", pid, "Met her at the expo in May.")
    brain = RecordingBrain({"subject": "hi", "body": "Hi Cara"})
    await writer(brain, state, "gmail")._write_personal_email(await state.get_prospect(pid))
    assert "on Cara Doe: Met her at the expo in May." in brain.prompts[-1]


@pytest.mark.asyncio
async def test_no_feedback_adds_nothing(state, approved_product_knowledge):
    pid = await prospect(state, "Dee")
    brain = RecordingBrain({"subject": "hi", "body": "Hi Dee"})
    await writer(brain, state, "gmail")._write_personal_email(await state.get_prospect(pid))
    assert "OWNER FEEDBACK" not in brain.prompts[-1]


@pytest.mark.asyncio
async def test_personal_prompt_skips_other_contacts_notes(
        state, approved_product_knowledge):
    pid = await prospect(state, "Eve")
    other = await prospect(state, "Fay")
    await state.add_feedback("contact", other, "Fay only.")
    brain = RecordingBrain({"subject": "hi", "body": "Hi Eve"})
    await writer(brain, state, "gmail")._write_personal_email(await state.get_prospect(pid))
    assert "Fay only" not in brain.prompts[-1]


@pytest.mark.asyncio
async def test_writer_uses_individually_approved_source_not_config_or_scout_notes(
        state, approved_product_knowledge):
    pid = await prospect(state, "Gio")
    contact = await state.get_prospect(pid)
    contact.personalization_notes = "UNVERIFIED_SCOUT_NOTE_CANARY"
    cfg = config("gmail")
    cfg.product.description = "UNVERIFIED_PRODUCT_CONFIG_CANARY"
    cfg.product.offer.entry = "UNVERIFIED_OFFER_CANARY"
    brain = RecordingBrain({"subject": "hi", "body": "Hi Gio"})

    await writer(brain, state, "gmail")._write_personal_email(contact)

    prompt = brain.prompts[-1]
    assert "Source: docs/SOURCE_OF_TRUTH.md" in prompt
    assert "UNVERIFIED_PRODUCT_CONFIG_CANARY" not in prompt
    assert "UNVERIFIED_OFFER_CANARY" not in prompt
    assert "UNVERIFIED_SCOUT_NOTE_CANARY" not in prompt
    assert brain.prompt_contexts[0]["approved_product_knowledge"] in prompt


@pytest.mark.asyncio
async def test_writer_does_not_call_model_without_approved_source(state, tmp_path):
    from rflow.workspace_home import Home, use_home

    pid = await prospect(state, "Hal")
    brain = RecordingBrain({"subject": "hi", "body": "Hi Hal"})
    with use_home(Home.for_root(tmp_path / "workspace-without-source")):
        result = await writer(brain, state, "gmail")._write_personal_email(
            await state.get_prospect(pid),
        )
    assert result is None
    assert not brain.prompts
    assert not brain.prompt_contexts
