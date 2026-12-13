"""channels.email.min_write_score: the writer leaves low-scored prospects alone.

Scout scores every prospect 0-100 for ICP fit, but the writer used to draft
for anyone with a deliverable address, whatever the score. With a threshold
set, a prospect below it keeps its address and stays 'new' (no sequence, no
Claude call); 0, the default, writes for everyone as before.
"""

import logging
from types import SimpleNamespace

import pytest

from rflow.agents.writer import Writer
from rflow.models.prospect import Prospect
from tests.test_writer_retry import GOOD, FakeBrain, state, status  # noqa: F401


def config(min_write_score=None):
    email = {"provider": "instantly", "require_approval": False}
    if min_write_score is not None:
        email["min_write_score"] = min_write_score
    return SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(**email)),
        product=SimpleNamespace(name="P", description="D", key_benefits=[], pricing=""),
        persona=SimpleNamespace(name="S", company="C", role="R", tone="t"),
    )


async def add(state, n, score):
    return await state.add_prospect(Prospect(
        first_name=f"P{n}", last_name="Doe", title="Owner", company=f"Co{n}",
        industry="Roofing", email=f"p{n}@co{n}.example", email_status="verified",
        score=score,
    ))


def test_the_option_defaults_to_zero():
    from rflow.config import EmailChannelConfig
    assert EmailChannelConfig().min_write_score == 0
    assert EmailChannelConfig(min_write_score=60).min_write_score == 60


@pytest.mark.asyncio
async def test_prospects_below_the_threshold_are_left_new(state, caplog, approved_product_knowledge):
    low = await add(state, 1, 30)
    high = await add(state, 2, 80)
    brain = FakeBrain(reply=GOOD)
    caplog.set_level(logging.INFO, logger="rflow.writer")
    await Writer(brain, state, config(min_write_score=60), None).run()
    assert await status(state, high) == "queued"
    assert await status(state, low) == "new"
    assert "Skipping 1 prospect(s) scored below channels.email.min_write_score (60)" in caplog.text


@pytest.mark.asyncio
async def test_nothing_above_the_threshold_means_no_model_call(state):
    low = await add(state, 1, 10)
    brain = FakeBrain(reply=GOOD)
    await Writer(brain, state, config(min_write_score=50), None).run()
    assert brain.calls == 0
    assert await status(state, low) == "new"


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", [None, 0])
async def test_zero_or_unset_writes_for_everyone(state, threshold, approved_product_knowledge):
    low = await add(state, 1, 0)
    await Writer(FakeBrain(reply=GOOD), state, config(threshold), None).run()
    assert await status(state, low) == "queued"


@pytest.mark.asyncio
async def test_personal_writer_receives_full_recent_company_and_contact_history(
    state, approved_product_knowledge, monkeypatch,
):
    prospect_id = await add(state, 30, 80)
    prospect = await state.get_prospect(prospect_id)
    context = {
        "eligible": True, "blockers": [],
        "profile": {"summary": "Current verified profile"},
        "profile_facts": [{
            "fact_key": "service", "value_json": '"Fictional service"',
            "classification": "verified",
        }],
        "profile_history": [{
            "version": 1, "profile_json": '{"summary":"Earlier verified profile"}',
            "source": "website", "source_url": "https://example.test/about",
            "created_at": "2026-01-01T00:00:00",
        }],
        "messages": [{
            "id": f"message-{index:02}", "direction": "outbound",
            "subject": f"subject-{index:02}", "body": f"body-{index:02}",
            "sent_at": f"2026-01-01T00:{index:02}:00",
        } for index in range(25)],
        "inbox_history": [{
            "id": "inbox-reply", "subject": "customer reply",
            "body": "The latest fictional reply", "received_at": "2026-01-02T00:00:00",
        }],
        "outbox_history": [{
            "id": "pending-follow-up", "subject": "pending follow-up",
            "body": "A draft awaiting review", "status": "pending_review",
            "created_at": "2026-01-03T00:00:00",
        }],
        "conversations": [{
            "id": "conversation-1", "intent": "question",
            "stage": "qualifying", "status": "needs_human",
            "updated_at": "2026-01-04T00:00:00",
        }],
    }

    async def get_context(_prospect_id):
        return context

    monkeypatch.setattr("rflow.agents.writer.manages_schema", lambda _path: True)
    monkeypatch.setattr(state, "get_outreach_context_for_draft", get_context)

    class PromptBrain:
        prompt = ""

        def load_prompt(self, *_args, **_kwargs):
            return "writer prompt"

        async def think_json(self, prompt, **_kwargs):
            if _kwargs.get("task") == "research_to_email_strategy":
                return {
                    "key_findings": ["A verified service fact."],
                    "primary_opportunity": "Handling routine phone questions",
                    "product_connection": "A virtual receptionist can answer routine calls.",
                    "value_proposition": "Less time on repeated questions.",
                    "verified_vs_hypothesis": "The service fact is verified.",
                    "reason_to_respond": "The service fact may be useful to discuss.",
                    "can_proceed": True,
                }
            self.prompt = prompt
            return {"subject": "quick question", "body": "A fictional question?"}

    brain = PromptBrain()
    writer = Writer(brain, state, config(), None)
    writer.skills = ""
    writer.email_rules = ""
    assert await writer._write_personal_email(prospect)
    for expected in (
        "body-00", "body-24", "customer reply",
        "pending follow-up", "needs_human", "Earlier verified profile",
    ):
        assert expected in brain.prompt
