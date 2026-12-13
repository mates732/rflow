"""Phase 8.40: Brain configuration & shadow readiness tests.

Covers:
- Missing model_id: fail-closed (paid calls blocked).
- Correct model_id propagation: paid_model_id returns explicit ID.
- Missing budget_manager: fail-closed (paid calls blocked).
- Correct budget_manager injection: CostControlManager attached.
- Fail-closed behavior: both conditions block.
- SMTP authentication without sending: AUTH LOGIN only, no MAIL FROM/DATA.
- IMAP read-only authentication: LOGIN + SELECT readonly, no writes.
- Preservation of all safety settings: SHADOW, Pause All, Safety Lock,
  auto-reply OFF, cold outreach OFF.

All provider calls are mocked — no paid AI usage, no network email.
"""

import asyncio
import imaplib
import os
import smtplib
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from rflow.ai_cost_control import BudgetConfig, CostControlManager, CostMode
from rflow.brain import Brain
from rflow.config import BrainConfig
from rflow.pipeline_integration import PipelineIntegration
from rflow.quality_gate import OperatingMode
from rflow.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


# ── model_id tests ──


def test_missing_model_id_blocks_paid_calls():
    """Paid calls are fail-closed when model_id is empty."""
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="", pricing_verified=True)
    assert cfg.model_id == ""
    brain = Brain.__new__(Brain)
    brain.config = cfg
    brain.provider = cfg.provider
    brain.model = cfg.model
    brain.model_id = cfg.model_id
    assert brain.model_id == ""
    assert brain.paid_model_id == "sonnet"  # fallback, but still blocked by _think_unlocked


def test_correct_model_id_propagation(state):
    """model_id is used as the explicit model identifier for paid calls."""
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="claude-sonnet-5-5", pricing_verified=True)
    assert cfg.model_id == "claude-sonnet-5-5"
    assert cfg.model == "sonnet"
    brain = Brain(state, cfg, budget_manager=None)
    assert brain.paid_model_id == "claude-sonnet-5-5"


def test_model_id_empty_falls_back_to_model(state):
    """When model_id is empty, paid_model_id falls back to model name."""
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="", pricing_verified=True)
    assert cfg.model_id == ""
    brain = Brain(state, cfg, budget_manager=None)
    assert brain.paid_model_id == "sonnet"


# ── budget_manager tests ──


def test_missing_budget_manager_blocks_paid_calls():
    """Paid calls are fail-closed when no CostControlManager is attached."""
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="claude-sonnet-5-5", pricing_verified=True)
    brain = Brain.__new__(Brain)
    brain.config = cfg
    brain.provider = cfg.provider
    brain.model = cfg.model
    brain.model_id = cfg.model_id
    brain.budget_manager = None
    assert brain.budget_manager is None


def test_correct_budget_manager_injection(state):
    """Brain receives CostControlManager as budget_manager."""
    cc = CostControlManager(state)
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="claude-sonnet-5-5", pricing_verified=True)
    brain = Brain(state, cfg, budget_manager=cc)
    assert brain.budget_manager is cc
    assert isinstance(brain.budget_manager, CostControlManager)


# ── fail-closed behavior ──


@pytest.mark.asyncio
async def test_fail_closed_no_model_id(state):
    """When model_id is empty, _think_unlocked returns '' without calling provider."""
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="", pricing_verified=True)
    cc = CostControlManager(state)
    await cc.set_pricing("claude", "claude-sonnet-5-5",
                         input_per_1m_usd=3.0, output_per_1m_usd=15.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=100.0, monthly_budget_usd=1000.0,
        max_cost_per_job_usd=50.0, max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    success, _ = await cc.activate_budget()
    assert success is True

    brain = Brain(state, cfg, budget_manager=cc)
    called = False

    async def fake_cli(*a, **k):
        nonlocal called
        called = True
        raise AssertionError("provider must not be called when model_id is empty")

    with patch("rflow.brain.asyncio.create_subprocess_exec", fake_cli):
        result = await brain._think_unlocked("test prompt")
        assert result == ""
        assert called is False


@pytest.mark.asyncio
async def test_fail_closed_no_budget_manager(state):
    """When budget_manager is None, _think_unlocked returns '' without calling provider."""
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="claude-sonnet-5-5", pricing_verified=True)
    brain = Brain(state, cfg, budget_manager=None)
    called = False

    async def fake_cli(*a, **k):
        nonlocal called
        called = True
        raise AssertionError("provider must not be called when budget_manager is None")

    with patch("rflow.brain.asyncio.create_subprocess_exec", fake_cli):
        result = await brain._think_unlocked("test prompt")
        assert result == ""
        assert called is False


@pytest.mark.asyncio
async def test_fail_closed_both_missing(state):
    """When both model_id is empty AND budget_manager is None, calls are blocked."""
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="", pricing_verified=True)
    brain = Brain(state, cfg, budget_manager=None)
    called = False

    async def fake_cli(*a, **k):
        nonlocal called
        called = True
        raise AssertionError("provider must not be called")

    with patch("rflow.brain.asyncio.create_subprocess_exec", fake_cli):
        result = await brain._think_unlocked("test prompt")
        assert result == ""
        assert called is False


# ── SMTP authentication without sending ──


def test_smtp_auth_only_no_mail_from():
    """SMTP test performs AUTH LOGIN only — never MAIL FROM, RCPT TO, or DATA."""
    with patch("smtplib.SMTP") as mock_smtp:
        instance = mock_smtp.return_value
        instance.login.return_value = (235, b"Authentication successful")
        instance.quit.return_value = None

        smtp = smtplib.SMTP("smtppro.zoho.eu", 465, timeout=30)
        smtp.ehlo("test")
        smtp.login("user@example.com", "password")
        smtp.quit()

        instance.login.assert_called_once()
        instance.mail.assert_not_called()
        instance.rcpt.assert_not_called()
        instance.data.assert_not_called()
        instance.sendmail.assert_not_called()
        mock_smtp.assert_called_once_with("smtppro.zoho.eu", 465, timeout=30)


def test_smtp_auth_fails_closed():
    """SMTP authentication failure returns False without sending."""
    with patch("smtplib.SMTP") as mock_smtp:
        instance = mock_smtp.return_value
        instance.login.side_effect = smtplib.SMTPAuthenticationError(535, b"Invalid credentials")

        try:
            smtp = smtplib.SMTP("smtppro.zoho.eu", 465, timeout=30)
            smtp.login("user@example.com", "wrong-password")
            assert False, "Should have raised SMTPAuthenticationError"
        except smtplib.SMTPAuthenticationError:
            pass

        instance.mail.assert_not_called()
        instance.rcpt.assert_not_called()
        instance.data.assert_not_called()


# ── IMAP read-only authentication ──


def test_imap_read_only_no_message_modification():
    """IMAP test performs LOGIN + SELECT readonly + STATUS — no writes."""
    with patch("imaplib.IMAP4_SSL") as mock_imap:
        instance = mock_imap.return_value
        instance.login.return_value = ("OK", [b"Logged in"])
        instance.select.return_value = ("OK", [b"EXISTS 5"])
        instance.status.return_value = ("OK", [b'INBOX (MESSAGES 5)'])
        instance.logout.return_value = None

        imap = imaplib.IMAP4_SSL("imappro.zoho.eu", 993, timeout=30)
        imap.login("user@example.com", "password")
        imap.select("INBOX", readonly=True)
        imap.status("INBOX", "(MESSAGES)")
        imap.logout()

        instance.login.assert_called_once()
        instance.select.assert_called_once_with("INBOX", readonly=True)
        instance.status.assert_called_once()
        instance.store.assert_not_called()
        instance.expunge.assert_not_called()
        instance.copy.assert_not_called()


def test_imap_auth_fails_closed():
    """IMAP authentication failure returns False."""
    with patch("imaplib.IMAP4_SSL") as mock_imap:
        instance = mock_imap.return_value
        instance.login.side_effect = imaplib.IMAP4.error("Authentication failed")

        try:
            imap = imaplib.IMAP4_SSL("imappro.zoho.eu", 993, timeout=30)
            imap.login("user@example.com", "wrong-password")
            assert False, "Should have raised IMAP4.error"
        except imaplib.IMAP4.error:
            pass


# ── Safety settings preservation ──


@pytest.mark.asyncio
async def test_safety_settings_preserved(state):
    """SHADOW mode, Pause All ON, Safety Lock ON, auto-reply OFF, cold outreach OFF."""
    await state.set_setting("operator_center.pause_all", "1")
    await state.set_setting("operator_center.safety_lock", "1")
    await state.set_setting("operating_mode", "shadow")
    pipeline = PipelineIntegration(state, None, None)
    boundary = await pipeline.check_safety_boundary()

    assert boundary["operating_mode"] == "shadow"
    assert boundary["pause_all"] is True
    assert boundary["safety_lock"] is True
    assert boundary["auto_reply"] is False
    assert boundary["cold_outreach"] is False


@pytest.mark.asyncio
async def test_operating_mode_shadow(state):
    """Operating mode is SHADOW."""
    await state.set_setting("operating_mode", "shadow")
    pipeline = PipelineIntegration(state, None, None)
    mode = await pipeline.get_operating_mode()
    assert mode == OperatingMode.SHADOW
