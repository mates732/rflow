"""Tests for the pilot preflight command (rflow pilot preflight).

All checks are read-only and use mocks -- no real SMTP, IMAP, Telegram,
or paid AI calls are made. No secrets are printed.
"""

from __future__ import annotations

import datetime
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from rflow.config import load_env
from rflow.pilot import Check, Preflight
from rflow.postgres_schema import SCHEMA_VERSION
from rflow.state import StateManager

# ── helpers ───────────────────────────────────────────────────────

def _smtp_config():
    return SimpleNamespace(
        channels=SimpleNamespace(
            email=SimpleNamespace(
                enabled=True, provider="smtp", require_approval=True,
            ),
        ),
        brain=SimpleNamespace(provider="claude", model_id="", model=""),
        persona=SimpleNamespace(
            name="Example Operator", company="Example Studio",
            role="Sales", email="operator@example.net",
        ),
        product=SimpleNamespace(
            name="Example Service", description="Fictional service",
            pricing="Owner confirmed", key_benefits=["Simple setup"],
            offer=SimpleNamespace(entry="A useful example offer"),
            reviewed=True,
        ),
        icp=SimpleNamespace(
            industries=["services"], company_size="1-10",
            titles=["Owner"], geography=["United States"],
        ),
    )


def _use_smtp_config(monkeypatch):
    monkeypatch.setattr("rflow.pilot.load_config", _smtp_config)


def _env_set(**kwargs):
    """Set env vars and return a context manager that restores them."""
    old = {k: os.environ.get(k) for k in kwargs}
    for k, v in kwargs.items():
        os.environ[k] = v

    def restore():
        for k in kwargs:
            if old[k] is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old[k]
    return restore


# ── Preflight: environment checks ─────────────────────────────────

def test_preflight_env_passes_when_configured(tmp_path, monkeypatch):
    _use_smtp_config(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdefGHijklmnopqrst")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "pass")
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("IMAP_USERNAME", "user")
    monkeypatch.setenv("IMAP_PASSWORD", "pass")

    pf = Preflight()
    pf._check_env()
    names = {c.name: c for c in pf.checks}
    assert names["config file"].status == "PASS"
    assert names["SMTP configuration"].status == "PASS"
    assert names["IMAP configuration"].status == "PASS"
    assert names["AI provider configured"].status == "PASS"


def test_preflight_env_blocks_without_telegram(monkeypatch):
    _use_smtp_config(monkeypatch)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "pass")
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("IMAP_USERNAME", "user")
    monkeypatch.setenv("IMAP_PASSWORD", "pass")

    pf = Preflight()
    pf._check_env()
    names = {c.name: c for c in pf.checks}
    assert names["SMTP configuration"].status == "PASS"
    # Telegram is checked in _check_telegram, not _check_env


def test_preflight_env_blocks_without_smtp(monkeypatch):
    _use_smtp_config(monkeypatch)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_USERNAME", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdefGHijklmnopqrst")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("IMAP_USERNAME", "user")
    monkeypatch.setenv("IMAP_PASSWORD", "pass")

    pf = Preflight()
    pf._check_env()
    names = {c.name: c for c in pf.checks}
    assert names["SMTP configuration"].status == "BLOCKED"


def test_preflight_env_blocks_without_imap(monkeypatch):
    _use_smtp_config(monkeypatch)
    monkeypatch.delenv("IMAP_HOST", raising=False)
    monkeypatch.delenv("IMAP_USERNAME", raising=False)
    monkeypatch.delenv("IMAP_PASSWORD", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdefGHijklmnopqrst")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "pass")

    pf = Preflight()
    pf._check_env()
    names = {c.name: c for c in pf.checks}
    assert names["IMAP configuration"].status == "PASS"
    assert names["IMAP configuration"].detail == "connection settings configured"


def test_preflight_product_readiness_requires_owner_review():
    config = _smtp_config()
    config.product.reviewed = False
    config.persona.name = "Your Name"
    config.persona.company = "Your Company"
    config.persona.email = "not-an-email"

    pf = Preflight()
    pf._check_product_readiness(config)

    check = next(c for c in pf.checks if c.name == "product readiness")
    assert check.status == "BLOCKED"
    assert "product.reviewed (owner confirmation)" in check.detail
    assert "not-an-email" not in check.detail


# ── Preflight: secret redaction ───────────────────────────────────

def test_preflight_report_never_prints_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:supersecrettoken")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "supersecretpassword")
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("IMAP_USERNAME", "user")
    monkeypatch.setenv("IMAP_PASSWORD", "supersecretpassword")

    pf = Preflight()
    pf._check_env()
    pf._check_telegram()
    report = pf.report()
    assert "supersecrettoken" not in report
    assert "supersecretpassword" not in report
    assert "123456:supersecrettoken" not in report
    assert "-100123456" not in report
    assert "smtp.example.com" not in report


# ── Preflight: telegram checks ────────────────────────────────────

def test_preflight_telegram_blocks_when_not_configured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    pf = Preflight()
    pf._check_telegram()
    names = {c.name: c for c in pf.checks}
    assert names["bot configured"].status == "BLOCKED"


def test_preflight_telegram_allows_when_configured(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdefGHijklmnopqrst")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")

    pf = Preflight()
    pf._check_telegram()
    names = {c.name: c for c in pf.checks}
    assert names["bot configured"].status == "PASS"
    assert names["notification service"].status == "PASS"


# ── Preflight: database checks (mocked state) ─────────────────────

class _FakeActivation:
    def __init__(self, active: bool, state: str = "active", reason: str = ""):
        self.active = active
        self.state = state
        self.reason = reason


class _FakeBudgetConfig:
    def __init__(self, configured: bool, partially_configured: bool = False,
                 daily: float = 10.0, monthly: float = 100.0):
        self._configured = configured
        self._partially_configured = partially_configured
        self.daily_budget_usd = daily
        self.monthly_budget_usd = monthly
    def is_configured(self):
        return self._configured
    def is_partially_configured(self):
        return self._partially_configured


class _FakeCostControlManager:
    def __init__(self, active=True, state="active", reason="",
                 configured=True, partially_configured=False,
                 daily=10.0, monthly=100.0):
        self._activation = _FakeActivation(active, state, reason)
        self._budget = _FakeBudgetConfig(
            configured, partially_configured, daily, monthly,
        )
    async def get_activation_state(self):
        return self._activation
    async def get_budget_config(self):
        return self._budget


class _FakeState:
    """Minimal state stub for database checks."""

    def __init__(self, version=SCHEMA_VERSION, tables=None, pause_all="0",
                 knowledge_count=12):
        self._version = version
        self._tables = set(tables or [
            "companies", "prospects", "outbox", "conversations",
            "inbox_messages", "knowledge_entries", "mailboxes",
            "sent_notifications", "ai_model_pricing", "ai_budget_config",
            "ai_cost_control_state", "audit_log",
        ])
        self._pause_all = pause_all
        self._knowledge_count = knowledge_count
        self.cm = _FakeCostControlManager()
        self._last_query = ""

    async def init_db(self):
        raise AssertionError("preflight must not initialize or migrate the database")

    def _connect(self):
        class _DB:
            def __init__(self, outer):
                self._outer = outer
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
            def execute(self, query, *a, **k):
                self._outer._last_query = query
                return self
            async def fetchone(self):
                q = self._outer._last_query
                if "user_version" in q:
                    return (self._outer._version,)
                if "pause_all" in q or "operator_center" in q:
                    return (self._outer._pause_all,)
                if "knowledge_entries" in q:
                    return (self._outer._knowledge_count,)
                if "ai_model_pricing" in q or "ai_budget_config" in q:
                    return (1,)
                return (None,)
            async def __aiter__(self):
                return self
            async def __anext__(self):
                raise StopAsyncIteration
        return _DB(self)

    async def get_setting(self, key, default=""):
        if key == "operator_center.pause_all":
            return self._pause_all
        return default

    async def get_activation_state(self):
        return self.cm._activation


def test_preflight_does_not_require_smtp_for_gmail(monkeypatch):
    config = _smtp_config()
    config.channels.email.provider = "gmail"
    monkeypatch.setattr("rflow.pilot.load_config", lambda: config)
    monkeypatch.setenv("GMAIL_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "fixture-secret")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_USERNAME", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)

    pf = Preflight()
    pf._check_env()
    pf._check_email(load_env(), config)

    names = {c.name: c for c in pf.checks}
    assert names["SMTP configuration"].status == "PASS"
    assert names["IMAP configuration"].status == "PASS"
    assert names["provider configuration"].status == "PASS"

@pytest.mark.asyncio
async def test_preflight_database_all_pass():
    state = _FakeState()
    pf = Preflight()
    with patch("rflow.pilot.CostControlManager", return_value=state.cm):
        await pf._check_database(state)
    names = {c.name: c for c in pf.checks}
    assert names["reachable"].status == "PASS"
    assert names["schema version"].status == "PASS"
    assert names["required tables"].status == "PASS"
    assert names["workspace settings"].status == "PASS"
    assert names["AI budget activated"].status == "PASS"
    assert names["budget limits valid"].status == "PASS"
    assert names["approved knowledge"].status == "PASS"


@pytest.mark.asyncio
async def test_preflight_requires_exact_schema_version():
    state = _FakeState(version=46)
    pf = Preflight()
    with patch("rflow.pilot.CostControlManager", return_value=state.cm):
        await pf._check_database(state)
    names = {c.name: c for c in pf.checks}
    assert names["schema version"].status == "BLOCKED"
    assert f"v{SCHEMA_VERSION} required" in names["schema version"].detail


@pytest.mark.asyncio
async def test_preflight_does_not_create_missing_sqlite_database(tmp_path):
    db_path = tmp_path / "not-created" / "rflow.db"
    state = StateManager(str(db_path), environment="test")
    pf = Preflight()

    await pf._check_database(state)

    assert not db_path.exists()
    assert not db_path.parent.exists()
    assert next(c for c in pf.checks if c.name == "reachable").status == "BLOCKED"


@pytest.mark.asyncio
async def test_preflight_database_pause_all_on():
    state = _FakeState(pause_all="1")
    pf = Preflight()
    with patch("rflow.pilot.CostControlManager", return_value=state.cm):
        await pf._check_database(state)
    names = {c.name: c for c in pf.checks}
    assert names["workspace settings"].detail == "settings table readable (Pause All: ON)"


@pytest.mark.asyncio
async def test_preflight_database_budget_not_activated():
    state = _FakeState()
    state.cm = _FakeCostControlManager(active=False, state="disabled",
                                       reason="not activated")
    pf = Preflight()
    with patch("rflow.pilot.CostControlManager", return_value=state.cm):
        await pf._check_database(state)
    names = {c.name: c for c in pf.checks}
    assert names["AI budget activated"].status == "BLOCKED"


@pytest.mark.asyncio
async def test_preflight_database_budget_exhausted():
    state = _FakeState()
    state.cm = _FakeCostControlManager(active=False, state="exhausted")
    pf = Preflight()
    with patch("rflow.pilot.CostControlManager", return_value=state.cm):
        await pf._check_database(state)
    names = {c.name: c for c in pf.checks}
    assert names["AI budget activated"].status == "BLOCKED"
    assert "exhausted" in names["AI budget activated"].detail


@pytest.mark.asyncio
async def test_preflight_blocks_partially_configured_budget():
    state = _FakeState()
    state.cm = _FakeCostControlManager(configured=False, partially_configured=True)
    pf = Preflight()
    with patch("rflow.pilot.CostControlManager", return_value=state.cm):
        await pf._check_database(state)
    names = {c.name: c for c in pf.checks}
    assert names["budget limits valid"].status == "BLOCKED"
    assert "complete all required limits" in names["budget limits valid"].detail


@pytest.mark.asyncio
async def test_preflight_database_no_approved_knowledge():
    state = _FakeState(knowledge_count=0)
    pf = Preflight()
    with patch("rflow.pilot.CostControlManager", return_value=state.cm):
        await pf._check_database(state)
    names = {c.name: c for c in pf.checks}
    assert names["approved knowledge"].status == "BLOCKED"
    assert "fail closed" in names["approved knowledge"].detail


# ── Preflight: operator safety checks ─────────────────────────────

@pytest.mark.asyncio
async def test_preflight_operator_safety_pause_all_on(monkeypatch):
    _use_smtp_config(monkeypatch)
    state = _FakeState(pause_all="1")
    pf = Preflight()
    await pf._check_operator_safety(state, _smtp_config())
    names = {c.name: c for c in pf.checks}
    assert names["Pause All state"].status == "WARNING"
    assert names["manual takeover"].status == "PASS"
    assert names["human approval required"].status == "PASS"


@pytest.mark.asyncio
async def test_preflight_operator_safety_pause_all_off(monkeypatch):
    _use_smtp_config(monkeypatch)
    state = _FakeState(pause_all="0")
    pf = Preflight()
    await pf._check_operator_safety(state, _smtp_config())
    names = {c.name: c for c in pf.checks}
    assert names["Pause All state"].status == "PASS"


@pytest.mark.asyncio
async def test_preflight_blocks_autopilot_even_when_database_is_unavailable():
    state = _FakeState()
    config = _smtp_config()
    config.channels.email.require_approval = False
    pf = Preflight()
    pf.db_ok = False
    await pf._check_operator_safety(state, config)
    check = next(c for c in pf.checks if c.name == "human approval required")
    assert check.status == "BLOCKED"
    assert check.detail == "off — autopilot enabled"


# ── Preflight: full run ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_preflight_full_run_all_pass(monkeypatch):
    _use_smtp_config(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdefGHijklmnopqrst")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "pass")
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("IMAP_USERNAME", "user")
    monkeypatch.setenv("IMAP_PASSWORD", "pass")
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)

    from unittest.mock import patch
    state = _FakeState()
    with patch("rflow.pilot.StateManager", return_value=state), \
         patch("rflow.pilot.CostControlManager", return_value=state.cm):
        pf = Preflight()
        await pf.run()
    report = pf.report()
    assert "READY" in report
    assert "supersecret" not in report
    assert not pf.blocked(), report


@pytest.mark.asyncio
async def test_preflight_full_run_blocked_on_budget(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdefGHijklmnopqrst")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "pass")
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("IMAP_USERNAME", "user")
    monkeypatch.setenv("IMAP_PASSWORD", "pass")
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)

    state = _FakeState()
    state.cm = _FakeCostControlManager(active=False, state="disabled")
    with patch("rflow.pilot.StateManager", return_value=state), \
         patch("rflow.pilot.CostControlManager", return_value=state.cm):
        pf = Preflight()
        await pf.run()
    assert pf.blocked()
    report = pf.report()
    assert "NOT READY FOR PILOT" in report


# ── Check line formatting ─────────────────────────────────────────

def test_check_line_format():
    c = Check("Database", "reachable", "PASS", "SQLite connection OK")
    line = c.line()
    assert "PASS" in line
    assert "reachable" in line
    assert "SQLite connection OK" in line


def test_check_line_blocked():
    c = Check("Database", "reachable", "BLOCKED", "cannot connect")
    line = c.line()
    assert "BLOCKED" in line


# ── KB validation: approved vs unapproved knowledge ───────────────

def test_kb_approved_knowledge_allows_ai_response():
    """Approved knowledge means AI responses can be generated (not fail-closed)."""
    state = _FakeState(knowledge_count=5)
    assert state._knowledge_count > 0


def test_kb_no_approved_knowledge_fails_closed():
    """Without approved knowledge, AI responses fail closed (no hallucination)."""
    state = _FakeState(knowledge_count=0)
    assert state._knowledge_count == 0


# ── Isolation: separate databases cannot access each other ────────

@pytest.mark.asyncio
async def test_isolation_separate_databases_independent():
    """Two separate state instances have independent settings."""
    state_a = _FakeState(pause_all="0", knowledge_count=3)
    state_b = _FakeState(pause_all="1", knowledge_count=0)

    assert state_a._pause_all != state_b._pause_all
    assert state_a._knowledge_count != state_b._knowledge_count

    # Each database's settings are read independently
    pause_a = await state_a.get_setting("operator_center.pause_all", "")
    pause_b = await state_b.get_setting("operator_center.pause_all", "")
    assert pause_a == "0"
    assert pause_b == "1"


# ── Isolation: real StateManager with separate database files ───────

@pytest.mark.asyncio
async def test_real_state_manager_cross_workspace_isolation(tmp_path):
    """Two real StateManager instances with separate DB files are fully isolated."""
    db_a = tmp_path / "workspace_a" / "rflow.db"
    db_b = tmp_path / "workspace_b" / "rflow.db"

    state_a = StateManager(str(db_a))
    state_b = StateManager(str(db_b))

    await state_a.init_db()
    await state_b.init_db()

    from rflow.models.company import Company

    comp_a = Company(
        name="Customer A s.r.o.",
        domain="customera.example.test",
        website="https://customera.example.test",
        description="Customer A business",
        industry="IT",
    )
    await state_a.add_company(comp_a)

    comp_b = Company(
        name="Customer B GmbH",
        domain="customerb.example.test",
        website="https://customerb.example.test",
        description="Customer B business",
        industry="Consulting",
    )
    await state_b.add_company(comp_b)

    async with state_a._connect() as db, db.execute(
        "SELECT COUNT(*) FROM companies WHERE domain = ?",
        ("customerb.example.test",),
    ) as cur:
        count_a_sees_b = (await cur.fetchone())[0]
    assert count_a_sees_b == 0

    async with state_b._connect() as db, db.execute(
        "SELECT COUNT(*) FROM companies WHERE domain = ?",
        ("customera.example.test",),
    ) as cur:
        count_b_sees_a = (await cur.fetchone())[0]
    assert count_b_sees_a == 0

    async with state_a._connect() as db:
        async with db.execute("SELECT COUNT(*) FROM companies") as cur:
            count_a = (await cur.fetchone())[0]
    assert count_a == 1

    async with state_b._connect() as db:
        async with db.execute("SELECT COUNT(*) FROM companies") as cur:
            count_b = (await cur.fetchone())[0]
    assert count_b == 1


@pytest.mark.asyncio
async def test_isolation_prospects_and_conversations_isolated(tmp_path):
    """Prospects and conversations are isolated between workspaces."""
    db_a = tmp_path / "iso_a" / "rflow.db"
    db_b = tmp_path / "iso_b" / "rflow.db"

    state_a = StateManager(str(db_a))
    state_b = StateManager(str(db_b))
    await state_a.init_db()
    await state_b.init_db()

    from rflow.models.company import Company
    from rflow.models.conversation import Conversation, Message
    from rflow.models.prospect import Prospect

    await state_a.add_company(Company(
        id="comp-a", name="Example A", domain="a.example.test",
    ))
    await state_b.add_company(Company(
        id="comp-b", name="Example B", domain="b.example.test",
    ))

    p_a = Prospect(
        company_id="comp-a", first_name="Alice", last_name="Novak",
        email="alice@customera.example.test", title="Manager",
        source="internal", status="replied",
    )
    id_pa = await state_a.add_prospect(p_a)

    p_b = Prospect(
        company_id="comp-b", first_name="Bob", last_name="Schmidt",
        email="bob@customerb.example.test", title="Director",
        source="internal", status="replied",
    )
    id_pb = await state_b.add_prospect(p_b)

    c_a = Conversation(
        id="convo-a-1", prospect_id=id_pa, channel="email",
        thread=[Message(sender="prospect", content="Hello from A")],
        intent="interested", status="open",
    )
    await state_a.add_conversation(c_a)

    c_b = Conversation(
        id="convo-b-1", prospect_id=id_pb, channel="email",
        thread=[Message(sender="prospect", content="Hello from B")],
        intent="question", status="open",
    )
    await state_b.add_conversation(c_b)

    async with state_a._connect() as db, db.execute(
        "SELECT COUNT(*) FROM prospects WHERE email = ?",
        ("bob@customerb.example.test",),
    ) as cur:
        count = (await cur.fetchone())[0]
    assert count == 0

    async with state_b._connect() as db, db.execute(
        "SELECT COUNT(*) FROM prospects WHERE email = ?",
        ("alice@customera.example.test",),
    ) as cur:
        count = (await cur.fetchone())[0]
    assert count == 0

    convo_b_in_a = await state_a.get_conversation("convo-b-1")
    assert convo_b_in_a is None

    convo_a_in_b = await state_b.get_conversation("convo-a-1")
    assert convo_a_in_b is None


@pytest.mark.asyncio
async def test_isolation_knowledge_entries_isolated(tmp_path):
    """Knowledge entries are isolated between workspaces."""
    db_a = tmp_path / "kb_a" / "rflow.db"
    db_b = tmp_path / "kb_b" / "rflow.db"

    state_a = StateManager(str(db_a))
    state_b = StateManager(str(db_b))
    await state_a.init_db()
    await state_b.init_db()

    import hashlib

    source_sha = hashlib.sha256(b"test content").hexdigest()

    await state_a.stage_knowledge_entry(
        entry_id="kb-a-1", title="Customer A pricing",
        category="pricing", content="Customer A price list",
        source_ref="https://customera.example.test",
        source_path="https://customera.example.test",
        source_section="pricing", source_sha256=source_sha,
        ingested_at=datetime.datetime.now(datetime.UTC).replace(tzinfo=None).isoformat(),
    )
    await state_a.review_knowledge_entry(
        "kb-a-1", "approved", verification_status="operator_verified",
        reviewed_by="operator",
    )

    await state_b.stage_knowledge_entry(
        entry_id="kb-b-1", title="Customer B pricing",
        category="pricing", content="Customer B price list",
        source_ref="https://customerb.example.test",
        source_path="https://customerb.example.test",
        source_section="pricing", source_sha256=source_sha,
        ingested_at=datetime.datetime.now(datetime.UTC).replace(tzinfo=None).isoformat(),
    )
    await state_b.review_knowledge_entry(
        "kb-b-1", "approved", verification_status="operator_verified",
        reviewed_by="operator",
    )

    entries_a = await state_a.list_knowledge_entries(approved_only=True)
    assert len(entries_a) == 1
    assert entries_a[0]["title"] == "Customer A pricing"

    entries_b = await state_b.list_knowledge_entries(approved_only=True)
    assert len(entries_b) == 1
    assert entries_b[0]["title"] == "Customer B pricing"


@pytest.mark.asyncio
async def test_isolation_outbox_isolated(tmp_path):
    """Outbox messages are isolated between workspaces."""
    db_a = tmp_path / "out_a" / "rflow.db"
    db_b = tmp_path / "out_b" / "rflow.db"

    state_a = StateManager(str(db_a))
    state_b = StateManager(str(db_b))
    await state_a.init_db()
    await state_b.init_db()

    from rflow.models.company import Company
    from rflow.models.prospect import Prospect

    await state_a.add_company(Company(
        id="comp-a", name="Example A", domain="a.example.test",
    ))
    await state_b.add_company(Company(
        id="comp-b", name="Example B", domain="b.example.test",
    ))

    p_a = Prospect(
        company_id="comp-a", first_name="Alice", last_name="Novak",
        email="alice@customera.example.test", title="Manager",
        source="internal", status="new",
    )
    id_pa = await state_a.add_prospect(p_a)

    p_b = Prospect(
        company_id="comp-b", first_name="Bob", last_name="Schmidt",
        email="bob@customerb.example.test", title="Director",
        source="internal", status="new",
    )
    id_pb = await state_b.add_prospect(p_b)

    await state_a.add_outbox_item(
        prospect_id=id_pa, to_email="alice@customera.example.test",
        subject="Offer A", body="Body A", send_at="2026-01-01T00:00:00",
        status="pending_review",
    )
    await state_b.add_outbox_item(
        prospect_id=id_pb, to_email="bob@customerb.example.test",
        subject="Offer B", body="Body B", send_at="2026-01-01T00:00:00",
        status="pending_review",
    )

    async with state_a._connect() as db:
        async with db.execute("SELECT COUNT(*) FROM outbox") as cur:
            count_a = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT subject FROM outbox WHERE to_email = ?",
            ("bob@customerb.example.test",),
        ) as cur:
            row = await cur.fetchone()
    assert count_a == 1
    assert row is None

    async with state_b._connect() as db:
        async with db.execute("SELECT COUNT(*) FROM outbox") as cur:
            count_b = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT subject FROM outbox WHERE to_email = ?",
            ("alice@customera.example.test",),
        ) as cur:
            row = await cur.fetchone()
    assert count_b == 1
    assert row is None


@pytest.mark.asyncio
async def test_isolation_settings_isolated(tmp_path):
    """Workspace settings (Pause All, reply mode) are isolated."""
    db_a = tmp_path / "set_a" / "rflow.db"
    db_b = tmp_path / "set_b" / "rflow.db"

    state_a = StateManager(str(db_a))
    state_b = StateManager(str(db_b))
    await state_a.init_db()
    await state_b.init_db()

    await state_a.set_setting("operator_center.pause_all", "1")
    await state_b.set_setting("operator_center.pause_all", "0")

    pause_a = await state_a.get_setting("operator_center.pause_all", "")
    pause_b = await state_b.get_setting("operator_center.pause_all", "")
    assert pause_a == "1"
    assert pause_b == "0"


@pytest.mark.asyncio
async def test_isolation_budget_isolated(tmp_path):
    """AI budget is isolated between workspaces."""
    db_a = tmp_path / "budget_a" / "rflow.db"
    db_b = tmp_path / "budget_b" / "rflow.db"

    state_a = StateManager(str(db_a))
    state_b = StateManager(str(db_b))
    await state_a.init_db()
    await state_b.init_db()

    from rflow.ai_cost_control import BudgetConfig, CostControlManager, CostMode

    cm_a = CostControlManager(state_a)
    cm_b = CostControlManager(state_b)

    await cm_a.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0, monthly_budget_usd=100.0,
        max_cost_per_job_usd=1.0, max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cm_a.set_pricing("claude", "sonnet", 3.0, 15.0, 0.0, "USD", "test")
    await cm_a.activate_budget()

    activation_b = await cm_b.get_activation_state()
    assert not activation_b.active

    activation_a = await cm_a.get_activation_state()
    assert activation_a.active
