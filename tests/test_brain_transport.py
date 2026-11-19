"""A server running Sellbird for others plugs its own model calls in through
``Brain(transport=...)``, and a home with no prompts folder still gets the
shipped prompts and skills."""

import asyncio
from pathlib import Path

import pytest

from sellbird.brain import Brain
from sellbird.config import BrainConfig
from sellbird.workspace_home import Home, use_home


class Transport:
    def __init__(self, answer="ok", paused=""):
        self.answer, self.paused_reason, self.calls = answer, paused, []

    async def __call__(self, prompt, *, agent, task, timeout, expect_json):
        self.calls.append((prompt, agent, task, expect_json))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class _TestBudget:
    async def get_budget_config(self):
        return type("Budget", (), {"max_output_tokens": 4096})()

    async def get_pricing(self, *_args, **_kwargs):
        return object()

    def estimate_cost(self, *_args):
        return 0.01, "test"

    async def reserve(self, **_kwargs):
        return "test-reservation"

    async def reconcile(self, *_args):
        return None


def _brain(transport):
    return Brain(
        state=None,
        brain_config=BrainConfig(model_id="test-model", pricing_verified=True),
        transport=transport,
        budget_manager=_TestBudget(),
    )


@pytest.mark.asyncio
async def test_think_goes_through_the_transport():
    t = Transport('{"subject": "a b", "body": "hi"}')
    brain = _brain(t)
    assert await brain.think_json("write", agent="writer", task="personal_email") == {
        "subject": "a b", "body": "hi"}
    prompt, agent, task, _ = t.calls[0]
    assert prompt.startswith("write") and (agent, task) == ("writer", "personal_email")


@pytest.mark.asyncio
async def test_a_failing_transport_answers_empty_not_raises():
    brain = _brain(Transport(RuntimeError("api down")))
    assert await brain.think("x") == ""


@pytest.mark.asyncio
async def test_a_slow_transport_times_out():
    class Slow(Transport):
        async def __call__(self, prompt, **kw):
            await asyncio.sleep(5)
            return "late"
    assert await _brain(Slow()).think("x", timeout=0.05) == ""


@pytest.mark.asyncio
async def test_a_paused_transport_pauses_the_brain():
    t = Transport(paused="daily AI budget reached")
    brain = _brain(t)
    assert brain.paused_reason == "daily AI budget reached"
    assert await brain.think("x") == "" and t.calls == []


def test_a_home_without_prompts_gets_the_shipped_ones(tmp_path):
    nowhere = tmp_path / "nonexistent"
    home = Home.for_root(nowhere)
    with use_home(home):
        brain = Brain(state=None)
        assert "{{persona_company}}" in brain.load_prompt("writer")
        assert brain.load_skill("email_frameworks")
        assert brain.load_skill("product_knowledge_that_does_not_exist") == ""


def test_unreviewed_fact_skills_never_enter_agent_prompts(tmp_path):
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "product_knowledge.md").write_text(
        "UNREVIEWED_PRODUCT_SENTINEL: every integration is supported.",
        encoding="utf-8",
    )
    (skills / "competitive_intel.md").write_text(
        "UNREVIEWED_COMPETITIVE_SENTINEL: all competitors are inferior.",
        encoding="utf-8",
    )
    with use_home(Home.for_root(tmp_path)):
        brain = Brain(state=None)
        for skill in ("product_knowledge", "competitive_intel"):
            assert brain.load_skill(skill) == ""
        assert brain.load_skill("../skills/product_knowledge") == ""
        assert brain.load_skill(r"..\skills\product_knowledge") == ""
        for agent in ("scout", "writer", "handler", "sender", "linkedin"):
            prompt_skills = brain.load_skills_for_agent(agent)
            assert "UNREVIEWED_PRODUCT_SENTINEL" not in prompt_skills
            assert "UNREVIEWED_COMPETITIVE_SENTINEL" not in prompt_skills


def test_the_homes_own_prompt_wins(tmp_path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "writer.md").write_text("mine {{x}}")
    with use_home(Home.for_root(Path(tmp_path))):
        assert Brain(state=None).load_prompt("writer", x="1") == "mine 1"
