"""Tests for R FLOW pipeline integration (Quality Gate + SafetyPolicy)."""

import asyncio
import json
import pytest
import pytest_asyncio

from rflow.quality_gate import (
    EmailQualityGate, QGDecision, QGRiskLevel, OperatingMode,
)
from rflow.safety_policy import SafetyPolicy, SafetyDecision
from rflow.pipeline_integration import PipelineIntegration, PipelineResult
from tests.test_quality_gate import MockBrain, MockState, MockConfig, safe_brain


@pytest_asyncio.fixture
async def state(tmp_path):
    from rflow.state import StateManager
    manager = StateManager(str(tmp_path / "rflow.db"))
    await manager.init_db()
    return manager


@pytest_asyncio.fixture
async def pipeline(state, safe_brain):
    config = MockConfig()
    return PipelineIntegration(state, safe_brain, config)


@pytest.mark.asyncio
async def test_shadow_mode_blocks_send(pipeline):
    """SHADOW mode must never send."""
    await pipeline.set_operating_mode(
        __import__('rflow.quality_gate', fromlist=['OperatingMode']).OperatingMode.SHADOW,
        actor="test", confirmation="")
    result = await pipeline.process_draft(
        to_email="jan@test.example.test",
        subject="Re: Dotaz",
        body="Dobrý den, děkujeme za Váš dotaz.",
        category="service_question",
        company_id="rflow-owner.example",
    )
    assert result.blocked is True


@pytest.mark.asyncio
async def test_missing_company_id_fails_closed(pipeline):
    """Missing company_id must fail closed."""
    result = await pipeline.process_draft(
        to_email="jan@test.example.test",
        subject="Re: Dotaz",
        body="Dobrý den.",
        category="question",
        company_id="",
    )
    assert result.blocked is True
    assert "company_id" in result.block_reason.lower() or result.block_reason != ""


@pytest.mark.asyncio
async def test_quality_gate_executed(pipeline):
    """Quality Gate must be executed for every draft."""
    result = await pipeline.process_draft(
        to_email="jan@test.example.test",
        subject="Re: Dotaz",
        body="Dobrý den, děkujeme za Váš dotaz.",
        category="service_question",
        company_id="rflow-owner.example",
    )
    assert result.quality_decision is not None
    assert result.risk_level is not None


@pytest.mark.asyncio
async def test_safety_boundary_check(pipeline):
    """Safety boundary check returns correct state."""
    status = await pipeline.check_safety_boundary()
    assert "pause_all" in status
    assert "safety_lock" in status
    assert "operating_mode" in status


@pytest.mark.asyncio
async def test_operating_mode_default_manual_review(pipeline):
    """Default operating mode must be MANUAL_REVIEW."""
    mode = await pipeline.get_operating_mode()
    assert mode == OperatingMode.MANUAL_REVIEW


@pytest.mark.asyncio
async def test_operating_mode_transition_requires_confirmation(pipeline):
    """Transition to autonomous mode requires confirmation."""
    with pytest.raises(ValueError):
        await pipeline.set_operating_mode(
            OperatingMode.AUTONOMOUS, actor="test", confirmation=""
        )


@pytest.mark.asyncio
async def test_shadow_record_created(pipeline):
    """Shadow record must be created for every draft."""
    result = await pipeline.process_draft(
        to_email="jan@test.example.test",
        subject="Re: Dotaz",
        body="Dobrý den.",
        category="question",
        company_id="rflow-owner.example",
    )
    assert result.shadow_record is not None
    assert "quality_decision" in result.shadow_record
    assert "risk_level" in result.shadow_record
    assert "operating_mode" in result.shadow_record


@pytest.mark.asyncio
async def test_audit_entries_created(pipeline):
    """Audit entries must be created."""
    result = await pipeline.process_draft(
        to_email="jan@test.example.test",
        subject="Re: Dotaz",
        body="Dobrý den.",
        category="question",
        company_id="rflow-owner.example",
    )
    assert len(result.audit_entries) > 0


@pytest.mark.asyncio
async def test_invalid_recipient_blocked(pipeline):
    """Invalid recipient must be blocked."""
    result = await pipeline.process_draft(
        to_email="not-an-email",
        subject="Test",
        body="Test body",
        category="question",
        company_id="rflow-owner.example",
    )
    assert result.blocked is True
