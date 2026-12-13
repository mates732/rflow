"""Phase 6.3 regression tests for email writing quality.

Tests that the Writer pipeline produces natural, human-like Czech B2B outreach
emails with correct greetings, product positioning, personalization, and CTA.
"""

import pytest
from rflow.email_style import style_problems, _FORBIDDEN_GREETINGS, _DEFAULT_GREETING
from rflow.quality_gate import (
    _check_greeting_quality,
    _check_product_positioning,
    _check_naturalness,
    _check_cta_naturalness,
)


# ── Greeting tests ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("forbidden", _FORBIDDEN_GREETINGS)
def test_forbidden_greetings_are_refused(forbidden):
    """Vážení, Vážená společnost, Vážený týme must never appear."""
    body = f"{forbidden},\n\nVšiml jsem si vaší nonstop linky. Kdo ji obsluhuje?"
    reasons = style_problems("linka", body)
    assert any("forbidden greeting" in r or "Zakázaný pozdrav" in r for r in reasons), reasons


def test_dobry_den_is_default_greeting():
    """Dobrý den, without a name is the default greeting."""
    body = "Dobrý den,\n\nVšiml jsem si, že máte nonstop linku. Kdo ji obsluhuje po 17:00?"
    reasons = style_problems("linka", body)
    assert not any("greeting" in r.lower() for r in reasons), reasons


def test_name_based_greeting_is_ok():
    """Dobrý den, pane Nováku, is acceptable."""
    body = "Dobrý den, pane Nováku,\n\nVšiml jsem si vaší nonstop linky. Kdo ji obsluhuje?"
    reasons = style_problems("linka", body, names=["Nováku"])
    assert not any("greeting" in r.lower() for r in reasons), reasons


# ── Product positioning tests ───────────────────────────────────────────────

def test_owner_domain_not_mentioned_twice():
    """rflow-owner.example is the brand, not the product; max one mention allowed."""
    ok, reason = _check_product_positioning(
        "dotaz", "Dobrý den, nabízíme virtuálního telefonního asistenta."
    )
    assert ok

    ok, reason = _check_product_positioning(
        "dotaz",
        "Dobrý den, rflow-owner.example nabízí rflow-owner.example služby pro vaši firmu.",
    )
    assert not ok
    assert "značka poskytovatele" in reason


def test_virtual_telephone_assistant_described():
    """Product described as virtual telephone assistant, not just 'recepce'."""
    body = ("Dobrý den, nabízíme virtuálního telefonního asistenta, "
            "který vyřizuje příchozí hovory i mimo otevírací dobu.")
    ok, reason = _check_product_positioning("dotaz", body)
    assert ok, reason


# ── Naturalness tests ───────────────────────────────────────────────────────

def test_robotic_opening_is_flagged():
    """Robotic openings like 'Vážení,' or 'V dnešní době' are flagged."""
    ok, reason = _check_naturalness(
        "dotaz", "Vážení,\nV dnešní dynamické době nabízíme řešení."
    )
    assert not ok
    assert "roboticky" in reason.lower() or "šablonově" in reason.lower()


def test_natural_czech_passes():
    """Natural Czech without robotic phrases passes."""
    body = ("Dobrý den,\n\nVšiml jsem si, že máte nonstop linku. "
            "Virtuální asistent by mohl přebírat hovory po 17:00. "
            "Dávalo by vám smysl se na to podívat?")
    ok, reason = _check_naturalness("dotaz", body)
    assert ok, reason


# ── CTA tests ───────────────────────────────────────────────────────────────

def test_natural_cta_passes():
    """Natural low-pressure CTA passes."""
    body = ("Dobrý den,\n\nVšiml jsem si vaší linky. "
            "Dávalo by vám smysl se na to krátce podívat?")
    ok, reason = _check_cta_naturalness(body)
    assert ok, reason


def test_no_question_is_flagged():
    """Email without any question fails CTA check."""
    body = "Dobrý den,\n\nNabízíme virtuálního asistenta pro vaši firmu."
    ok, reason = _check_cta_naturalness(body)
    assert not ok
    assert "otázka" in reason.lower()


def test_pressure_cta_is_flagged():
    """Aggressive/pressure CTAs are flagged."""
    body = ("Dobrý den,\n\nVšiml jsem si vaší linky. "
            "Stojí to za krátký rozhovor?")
    ok, reason = _check_cta_naturalness(body)
    assert not ok
    assert "agresivní" in reason.lower()


# ── email_style greeting function tests ─────────────────────────────────────

def test_greeting_line_extraction():
    """greeting_line extracts the first greeting-like line."""
    from rflow.email_style import greeting_line

    body = "Dobrý den,\n\nVšiml jsem si vaší linky. Kdo ji obsluhuje?"
    assert greeting_line(body) == "Dobrý den,"

    body = "Vážení,\n\nTěmto e-mailem vám nabízíme služby."
    assert greeting_line(body) == "Vážení,"

    body = "Všiml jsem si vaší linky. Kdo ji obsluhuje?"
    assert greeting_line(body) == ""


# ── Quality Gate integration tests ──────────────────────────────────────────

class MockBrain:
    async def think(self, prompt, **kwargs):
        return '{"decision": "PASS", "risk_level": "LOW", "confidence": 0.95, '
        '"issues": [], "required_changes": [], "reasoning_summary": "OK", '
        '"approved_response": "", "checks": {}}'


class PassingMockBrain:
    async def think(self, prompt, **kwargs):
        return '{"decision":"PASS","risk_level":"LOW","checks":{},"issues":[],"required_changes":[]}'


class MockState:
    async def init_db(self):
        pass


class MockConfig:
    class Brain:
        provider = "claude"
        model = "test"
        model_id = ""
    brain = Brain()


@pytest.mark.asyncio
async def test_qg_forbidden_greeting_blocks_cold_email():
    """Cold email with 'Vážení,' must be NEEDS_REVISION."""
    from rflow.quality_gate import EmailQualityGate, QGDecision

    gate = EmailQualityGate(PassingMockBrain(), MockState(), MockConfig())
    result = await gate.review_email(
        to_email="jan@test.cz",
        subject="dotaz",
        body="Vážení,\n\nnabízíme virtuálního asistenta. Kdo rozhoduje?",
        kind="cold",
        company_name="Test s.r.o.",
        research_facts="verified: nonstop linka",
    )
    assert result.decision == QGDecision.NEEDS_REVISION
    assert any("pozdrav" in i.lower() for i in result.issues)


@pytest.mark.asyncio
async def test_qg_dobry_den_passes_cold_email():
    """Cold email with 'Dobrý den,' and all required elements passes."""
    from rflow.quality_gate import EmailQualityGate, QGDecision

    gate = EmailQualityGate(PassingMockBrain(), MockState(), MockConfig())
    result = await gate.review_email(
        to_email="jan@test.cz",
        subject="dotaz",
        body=("Dobrý den,\n\nVšiml jsem si, že máte nonstop linka po 17:00. "
              "Virtuální telefonní asistent by mohl přebírat hovory. "
              "Dávalo by vám smysl se na to krátce podívat?"),
        kind="cold",
        company_name="Test s.r.o.",
        research_facts="verified: Nonstop linka po 17:00, adresa: Praha 1",
    )
    assert result.decision == QGDecision.PASS, result.issues


@pytest.mark.asyncio
async def test_qg_owner_domain_as_product_blocks():
    """rflow-owner.example presented as the product (2+ mentions) blocks."""
    from rflow.quality_gate import EmailQualityGate, QGDecision

    gate = EmailQualityGate(PassingMockBrain(), MockState(), MockConfig())
    result = await gate.review_email(
        to_email="jan@test.cz",
        subject="dotaz",
        body=("Dobrý den,\n\nrflow-owner.example nabízí rflow-owner.example služby. "
              "Kdo rozhoduje?"),
        kind="cold",
        company_name="Test s.r.o.",
        research_facts="verified: none",
    )
    assert result.decision == QGDecision.NEEDS_REVISION
    assert any("značka" in i.lower() for i in result.issues)


@pytest.mark.asyncio
async def test_qg_no_cta_blocks_cold_email():
    """Cold email without a question/CTA blocks."""
    from rflow.quality_gate import EmailQualityGate, QGDecision

    gate = EmailQualityGate(PassingMockBrain(), MockState(), MockConfig())
    result = await gate.review_email(
        to_email="jan@test.cz",
        subject="dotaz",
        body="Dobrý den,\n\nNabízíme virtuálního asistenta pro vaši firmu.",
        kind="cold",
        company_name="Test s.r.o.",
        research_facts="verified: none",
    )
    assert result.decision == QGDecision.NEEDS_REVISION
    assert any("otázka" in i.lower() or "výzvu" in i.lower() for i in result.issues)


@pytest.mark.asyncio
async def test_qg_pressure_cta_blocks_cold_email():
    """Cold email with pressure CTA blocks."""
    from rflow.quality_gate import EmailQualityGate, QGDecision

    gate = EmailQualityGate(PassingMockBrain(), MockState(), MockConfig())
    result = await gate.review_email(
        to_email="jan@test.cz",
        subject="dotaz",
        body=("Dobrý den,\n\nVšiml jsem si vaší linky. "
              "Stojí to za krátký rozhovor?"),
        kind="cold",
        company_name="Test s.r.o.",
        research_facts="verified: none",
    )
    assert result.decision == QGDecision.NEEDS_REVISION
    assert any("agresivní" in i.lower() for i in result.issues)


# ── No unsupported facts ────────────────────────────────────────────────────

def test_no_invented_missed_calls():
    """Email must not invent missed calls without evidence."""
    # This is tested via evidence validation in the Writer pipeline
    # The Quality Gate's research_usage check ensures research backing
    body = "Dobrý den,\n\nVšiml jsem si, že máte 50 neodpovězených hovorů denně. Dává vám to smysl?"
    # "50 neodpovězených hovorů" is a specific claim that needs research backing
    # Without research_facts, _check_research_usage should flag it
    from rflow.quality_gate import _check_research_usage
    ok, reason, _ = _check_research_usage(body, "")
    assert not ok
    assert "výzkumné údaje" in reason.lower()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
