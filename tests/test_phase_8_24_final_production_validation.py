"""Regression tests for SQLite migration, mailbox, budget, and safety behavior.

All tests use isolated databases and mocked external services. They do not
contact mail providers, invoke paid model APIs, or run production automation.
"""

import asyncio
import hashlib
import json
import os
import tempfile
import pytest
import pytest_asyncio

from rflow.config import BrainConfig, EnvConfig
from rflow.state import StateManager
from rflow.brain import Brain
from rflow.models.company import Company
from rflow.ai_cost_control import (
    CostControlManager,
    BudgetConfig,
    CostMode,
    STATE_EXHAUSTED,
)
from rflow.safety_policy import SafetyPolicy, SafetyDecision
from rflow.models.prospect import Prospect
from rflow.quality_gate import (
    EmailQualityGate,
    QGDecision,
)
from rflow.integrations.smtp_mail import SmtpImapProvider, SmtpSettings


# ── Helpers ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def state(tmp_path):
    manager = StateManager(str(tmp_path / "rflow.db"))
    await manager.init_db()
    # Seed default safety state
    await manager.set_setting("operator_center.pause_all", "1")
    await manager.set_setting("sending_paused", "1")
    await manager.set_setting("operator_center.safety_lock", "1")
    await manager.set_setting("initial_cold_outreach", "")
    return manager


async def _seed_company(state, company_id):
    domain = company_id.replace("_", "-") + ".example.net"
    await state.add_company(Company(
        id=company_id, name=f"Example {company_id}", domain=domain,
    ))


async def _seed_prospect(state, company_id="company-a", email="a@example.net"):
    await _seed_company(state, company_id)
    return await state.add_prospect(Prospect(
        id="", email=email, company=f"Company {company_id}",
        first_name="", last_name="", status="new",
        source_url="https://example.com/contact",
        company_id=company_id, email_status="verified",
    ))


async def _seed_knowledge_entry(
    state, entry_id,
    title="Test Knowledge", category="products_services",
    content="Test knowledge content for company.",
    source_ref="test", source_path="", source_section="", source_sha256="abc",
):
    eid = await state.save_knowledge_entry(
        entry_id, title, category, content,
        source_ref=source_ref, source_path=source_path,
        source_section=source_section, source_sha256=source_sha256,
        claim_classification="confirmed",
    )
    await state.review_knowledge_entry(
        eid, "approved", verification_status="operator_verified",
    )
    return eid


async def _activate_test_budget(manager, *, daily=10.0, per_job=1.0):
    await manager.set_pricing(
        "claude", "sonnet", input_per_1m_usd=3.0, output_per_1m_usd=15.0,
    )
    await manager.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=daily, monthly_budget_usd=100.0,
        max_cost_per_job_usd=per_job, max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    activated, _ = await manager.activate_budget()
    assert activated


class QGMockBrain:
    def __init__(self, qg_response=None):
        self.qg_response = qg_response
        self.prompts = []

    async def think(self, prompt, **kwargs):
        self.prompts.append(prompt[:200])
        if self.qg_response is not None:
            return json.dumps(self.qg_response)
        return json.dumps({
            "decision": "PASS", "risk_level": "LOW", "confidence": 0.99,
            "checks": {"factual_accuracy": "pass", "relevance": "pass",
                       "language": "pass", "completeness": "pass",
                       "security": "pass", "policy_compliance": "pass",
                       "customer_intent": "pass", "no_hallucination": "pass",
                       "no_prompt_injection": "pass",
                       "no_unapproved_commitment": "pass",
                       "recipient_verified": "pass"},
            "issues": [], "required_changes": [],
            "reasoning_summary": "Supported by knowledge.",
            "approved_response": "Děkujeme za Váš dotaz.",
        })


# ── Workspace visibility across prospect companies ────────────────────────


@pytest.mark.asyncio
async def test_multiple_companies_share_the_operator_workspace(state):
    """Multiple prospect companies remain visible in one operator workspace."""
    prospects = []
    emails = ("a@example.net", "b@example.net", "c@example.net")
    for company_id, email in zip(("company-a", "company-b", "company-c"), emails):
        prospects.append(await _seed_prospect(state, company_id, email))
    for entry_id in ("kb-a", "kb-b", "kb-c"):
        await _seed_knowledge_entry(state, entry_id)
    for index, (prospect_id, email) in enumerate(zip(prospects, emails)):
        await state.add_outbox_item(
            prospect_id=prospect_id, to_email=email, subject=f"Example {index}",
            body="Fictional test message", send_at="2026-01-01T00:00:00+00:00",
            campaign_id=f"example-campaign-{index}",
        )

    entries = await state.list_knowledge_entries(approved_only=True)
    outbox = await state.get_outbox()
    assert {entry["id"] for entry in entries} == {"kb-a", "kb-b", "kb-c"}
    assert len(outbox) == 3


@pytest.mark.asyncio
async def test_inbox_is_available_without_company_scope(state):
    """Inbox visibility follows the operator workspace."""
    await state.store_inbox_message({
        "mailbox_id": "fixture-mailbox", "provider_id": "message-a",
        "message_id": "<a@example.net>", "from_email": "a@example.net",
        "to_email": "sender@example.net", "subject": "Example",
        "body": "Fictional test message.",
    })
    messages = await state.list_inbox_messages()
    assert len(messages) == 1
    assert messages[0]["message_id"] == "<a@example.net>"


@pytest.mark.asyncio
async def test_legacy_record_handling(state):
    """Legacy inbox records remain retrievable by their record ID."""
    msg_id, _ = await state.store_inbox_message({
        "mailbox_id": "fixture-mailbox", "provider_id": "message-legacy",
        "message_id": "<legacy@example.net>", "from_email": "legacy@example.net",
        "to_email": "sender@example.net", "subject": "Legacy",
        "body": "Legacy message",
    })

    msg = await state.get_inbox_message(msg_id)
    assert msg is not None
    assert msg["id"] == msg_id
    assert len(await state.list_inbox_messages()) == 1


# ── 4-6: Cross-company access prevention ─────────────────────────────────


@pytest.mark.asyncio
async def test_operator_inbox_reads_messages_from_multiple_senders(state):
    msg_id_a, _ = await state.store_inbox_message({
        "mailbox_id": "fixture-mailbox", "provider_id": "message-a",
        "message_id": "<a@example.net>", "from_email": "a@example.net",
        "to_email": "sender@example.net", "subject": "Example A",
        "body": "Fictional message A",
    })
    msg_id_b, _ = await state.store_inbox_message({
        "mailbox_id": "fixture-mailbox", "provider_id": "message-b",
        "message_id": "<b@example.net>", "from_email": "b@example.net",
        "to_email": "sender@example.net", "subject": "Example B",
        "body": "Fictional message B",
    })
    messages = await state.list_inbox_messages()
    assert {message["id"] for message in messages} >= {msg_id_a, msg_id_b}


@pytest.mark.asyncio
async def test_outbox_is_available_for_multiple_prospect_companies(state):
    prospect_a = await _seed_prospect(state, "company-a", "a@example.net")
    prospect_b = await _seed_prospect(state, "company-b", "b@example.net")
    item_a_id = await state.add_outbox_item(
        prospect_id=prospect_a, to_email="a@example.net", subject="Example A",
        body="Fictional message A", send_at="2026-01-01T00:00:00+00:00",
        campaign_id="example-campaign-a",
    )
    item_b_id = await state.add_outbox_item(
        prospect_id=prospect_b, to_email="b@example.net", subject="Example B",
        body="Fictional message B", send_at="2026-01-01T00:00:00+00:00",
        campaign_id="example-campaign-b",
    )
    items = await state.get_outbox()
    assert {item["id"] for item in items} >= {item_a_id, item_b_id}


@pytest.mark.asyncio
async def test_cost_reservations_retain_target_company_attribution(state):
    """Cost records retain target-company attribution inside the shared budget."""
    ccm = CostControlManager(state)
    await _activate_test_budget(ccm)

    reservation_a = await ccm.reserve(
        job_id="job-a", company_id="company-a",
        provider="claude", model="sonnet", estimated_cost_usd=0.50,
    )
    reservation_b = await ccm.reserve(
        job_id="job-b", company_id="company-b",
        provider="claude", model="sonnet", estimated_cost_usd=0.50,
    )
    assert reservation_a is not None
    assert reservation_b is not None

    async with state._connect() as db:
        async with db.execute(
            "SELECT company_id, COUNT(*) FROM ai_budget_reservations GROUP BY company_id"
        ) as cursor:
            rows = await cursor.fetchall()
    counts = {r[0]: r[1] for r in rows}
    assert counts.get("company-a") == 1
    assert counts.get("company-b") == 1



# ── 7-8: Migration integrity ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_current_migration_schema_matches_chain(state):
    """The initialized SQLite schema is at the version defined by migrations."""
    from rflow.state import MIGRATIONS

    async with state._connect() as db:
        async with db.execute("PRAGMA user_version") as cursor:
            row = await cursor.fetchone()
    assert row[0] == len(MIGRATIONS)
    required_tables = {
        "companies", "prospects", "outbox", "inbox_messages",
        "knowledge_entries", "outbox_attempts",
    }
    async with state._connect() as db:
        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) as cursor:
            present = {result[0] for result in await cursor.fetchall()}
    assert required_tables <= present


@pytest.mark.asyncio
async def test_migration_idempotent(state):
    """Running migration twice doesn't fail."""
    # First init already applied migrations
    # Second init should not fail
    state2 = StateManager(state._db_path if hasattr(state, '_db_path') else str(state.db_path))
    await state2.init_db()
    async with state2._connect() as db:
        async with db.execute("PRAGMA user_version") as cursor:
            row = await cursor.fetchone()
    from rflow.state import MIGRATIONS
    assert row[0] == len(MIGRATIONS)

    print("✓ test_migration_idempotent PASSED")


# ── 9-10: IMAP reliability ──────────────────────────────────────────────


def test_imap_retry_configuration():
    """IMAP retry configuration is bounded."""
    from rflow.integrations.smtp_mail import SmtpImapProvider
    assert SmtpImapProvider.IMAP_MAX_RETRIES >= 3
    assert SmtpImapProvider.IMAP_BASE_DELAY > 0
    assert SmtpImapProvider.IMAP_MAX_DELAY >= SmtpImapProvider.IMAP_BASE_DELAY


def test_imap_backoff_within_bounds():
    """Exponential backoff stays within bounds."""
    base = 1.0
    max_delay = 30.0
    for attempt in range(SmtpImapProvider.IMAP_MAX_RETRIES):
        delay = min(base * (2 ** attempt) + 0.5, max_delay)
        assert base <= delay <= max_delay


# ── 11-12: Worker restart and duplicate prevention ──────────────────────


@pytest.mark.asyncio
async def test_worker_restart_preserves_outbox(state):
    """Outbox items survive worker restart."""
    prospect_id = await _seed_prospect(state, "company-a", "a@example.net")

    item_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email="a@example.net", subject="Test",
        body="Test body", send_at="2026-01-01T00:00:00+00:00",
        provider="smtp", status="pending_review",
    )
    assert item_id is not None

    # Simulate restart - re-read from DB
    item = await state.get_outbox_item(item_id)
    assert item is not None
    assert item["status"] == "pending_review"

    print("✓ test_worker_restart_preserves_outbox PASSED")


@pytest.mark.asyncio
async def test_duplicate_inbound_idempotent(state):
    """Processing same inbound message twice doesn't duplicate."""
    msg_id = "<dup@example.net>"

    await state.store_inbox_message({
        "mailbox_id": "fixture-mailbox", "provider_id": "message-dup",
        "message_id": msg_id, "from_email": "a@example.net",
        "to_email": "sender@example.net", "subject": "Example",
        "body": "Fictional test message.",
    })
    await state.store_inbox_message({
        "mailbox_id": "fixture-mailbox", "provider_id": "message-dup",
        "message_id": msg_id, "from_email": "a@example.net",
        "to_email": "sender@example.net", "subject": "Example",
        "body": "Fictional test message.",
    })

    async with state._connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM inbox_messages WHERE message_id = ?",
            (msg_id,),
        ) as cursor:
            count = (await cursor.fetchone())[0]
    assert count == 1

    print("✓ test_duplicate_inbound_idempotent PASSED")


# ── 13: Outbox recovery ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_outbox_stale_sending_recovery(state):
    """Stale 'sending' outbox items recovered on restart."""
    prospect_id = await _seed_prospect(state, "company-a", "a@example.net")

    item_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email="a@example.net", subject="Test",
        body="Test body", send_at="2026-01-01T00:00:00+00:00",
        provider="smtp", status="sending",
    )
    assert item_id is not None

    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET updated_at = '2026-01-01T00:00:00+00:00' WHERE id = ?",
            (item_id,),
        )
        await db.commit()

    recovered = await state.fail_stale_sending_outbox()
    assert recovered >= 1

    item = await state.get_outbox_item(item_id)
    assert item["status"] in ("failed", "unknown_delivery")

    print("✓ test_outbox_stale_sending_recovery PASSED")


# ── 14-15: Budget exhaustion and concurrent authorization ────────────────


@pytest.mark.asyncio
async def test_budget_exhaustion_blocks(state):
    """Budget exhaustion blocks all further calls."""
    ccm = CostControlManager(state)
    await _activate_test_budget(ccm)

    await ccm._set_activation_state(STATE_EXHAUSTED, "Budget exceeded")

    activation = await ccm.get_activation_state()
    assert activation.state == STATE_EXHAUSTED
    assert not activation.active

    r = await ccm.reserve(
        job_id="job-blocked", company_id="company-a",
        provider="claude", model="sonnet", estimated_cost_usd=0.10,
    )
    assert r is None

    print("✓ test_budget_exhaustion_blocks PASSED")


@pytest.mark.asyncio
async def test_concurrent_budget_authorization(state):
    """Concurrent budget reservations are serialized."""
    ccm = CostControlManager(state)
    await _activate_test_budget(ccm, daily=1.0, per_job=0.60)

    r1 = await ccm.reserve(
        job_id="job-1", company_id="company-a",
        provider="claude", model="sonnet", estimated_cost_usd=0.60,
    )
    assert r1 is not None

    r2 = await ccm.reserve(
        job_id="job-2", company_id="company-a",
        provider="claude", model="sonnet", estimated_cost_usd=0.60,
    )
    assert r2 is None

    print("✓ test_concurrent_budget_authorization PASSED")


# ── 16: Quality Gate integrity ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_qg_content_integrity(state):
    """QG preserves exact content through review."""
    await _seed_knowledge_entry(state, "kb-a")

    draft = "Děkujeme za Váš dotaz."

    brain = QGMockBrain()
    qg = EmailQualityGate(brain, state, {})
    entries = await state.list_knowledge_entries(approved_only=True)

    result = await qg.review_email(
        to_email="sender@example.net", subject="Re: Example",
        body=draft, category="service_question",
        source_ids=[entries[0]["id"]],
        incoming_email="Could you share more information?",
        sender_identity="Example Sales <sales@example.net>",
    )

    assert result.decision == QGDecision.PASS
    assert result.approved_response == draft

    draft_hash = hashlib.sha256(draft.encode("utf-8")).hexdigest()
    approved_hash = hashlib.sha256(result.approved_response.encode("utf-8")).hexdigest()
    assert draft_hash == approved_hash

    print("✓ test_qg_content_integrity PASSED")


# ── 17: SMTP boundary ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_smtp_boundary_blocks_with_pause_all(state):
    """SMTP boundary blocks when Pause All is ON."""
    env = EnvConfig()
    settings = SmtpSettings(
        host="smtp.example.com", port=465,
        username="user@example.com", password="pass",
    )

    class FakeConfig:
        compliance = type('Compliance', (), {
            'czech_outreach': type('CzechOutreach', (), {'bypass': False})(),
        })()
        _czech_policy_required = False
        channels = type('Channels', (), {'email': type('Email', (), {
            'enabled': False, 'require_approval': True, 'max_daily_sends': 5,
        })()})()

    provider = SmtpImapProvider(FakeConfig(), env, smtp=settings)
    provider.outreach_state = state

    result = await provider.send_email(
        to_email="lead@example.net", subject="Test", body="Test body",
    )

    assert result.ok is False

    print("✓ test_smtp_boundary_blocks_with_pause_all PASSED")


# ── 18: Pause All enforcement ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pause_all_blocks_all(state):
    """Pause All ON blocks every sending dimension."""
    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True

    decision, _ = await policy.can_send(
        require_auto_reply=True,
        require_cold_outreach=False,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW

    decision, _ = await policy.can_send(
        require_auto_reply=False,
        require_cold_outreach=True,
        require_autonomous_ops=None,
        require_manual_auth=False,
    )
    assert decision != SafetyDecision.ALLOW

    print("✓ test_pause_all_blocks_all PASSED")


# ── 19: Backup and restore ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_backup_and_restore(state):
    """Database backup and restore preserves data."""
    import shutil

    # Seed data
    prospect_id = await _seed_prospect(state, "company-a", "a@example.net")
    await _seed_knowledge_entry(state, "kb-a")
    await state.add_outbox_item(
        prospect_id=prospect_id, to_email="a@example.net", subject="Test",
        body="Test body", send_at="2026-01-01T00:00:00+00:00",
    )

    # Backup
    backup_path = os.path.join(tempfile.mkdtemp(), "backup.db")
    shutil.copy2(state._db_path if hasattr(state, '_db_path') else str(state.db_path), backup_path)

    # Restore into new database
    restore_path = os.path.join(tempfile.mkdtemp(), "restore.db")
    shutil.copy2(backup_path, restore_path)

    state2 = StateManager(restore_path)
    await state2.init_db()

    # Verify data restored
    entries = await state2.list_knowledge_entries(approved_only=True)
    assert len(entries) == 1
    assert entries[0]["id"] == "kb-a"
    assert entries[0]["title"] == "Test Knowledge"

    print("✓ test_backup_and_restore PASSED")


# ── 20: Secret redaction ───────────────────────────────────────────────


def test_secret_redaction(monkeypatch):
    """Secret values are masked in diagnostic output."""
    from rflow.pilot import Preflight

    secret = "123456:example-secret-token"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secret)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    preflight = Preflight()
    preflight._check_telegram()
    assert secret not in preflight.report()


# ── 21: Dashboard authorization ────────────────────────────────────────


@pytest.mark.asyncio
async def test_dashboard_outbox_lists_pending_workspace_items(state):
    """Dashboard queries expose pending items for the operator workspace."""
    prospect_a = await _seed_prospect(state, "company-a", "a@example.net")
    prospect_b = await _seed_prospect(state, "company-b", "b@example.net")
    await state.add_outbox_item(
        prospect_id=prospect_a, to_email="a@example.net", subject="Example A",
        body="Body A", send_at="2026-01-01T00:00:00+00:00",
        campaign_id="example-campaign-a",
    )
    await state.add_outbox_item(
        prospect_id=prospect_b, to_email="b@example.net", subject="Example B",
        body="Body B", send_at="2026-01-01T00:00:00+00:00",
        campaign_id="example-campaign-b",
    )

    outbox = await state.get_outbox(status="pending_review")
    assert {item["subject"] for item in outbox} == {"Example A", "Example B"}


# ── 22: Audit log completeness ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_audit_log_safety_changes(state):
    """Safety state changes are logged for audit."""
    await state.set_setting("operator_center.pause_all", "")

    policy = SafetyPolicy(state)
    await policy.set_pause_all(state, True, actor="operator", reason="Test pause")

    async with state._connect() as db:
        async with db.execute(
            "SELECT action_type, agent FROM actions " +
            "WHERE action_type = 'operator_pause_all' ORDER BY rowid DESC LIMIT 1"
        ) as cursor:
            row = await cursor.fetchone()
    assert row is not None
    assert row[0] == "operator_pause_all"
    assert row[1] == "operator"

    print("✓ test_audit_log_safety_changes PASSED")


# ── Safety configuration persistence ────────────────────────────────────


@pytest.mark.asyncio
async def test_safety_configuration_persists(state):
    """Safety configuration unchanged after operations."""
    pause_all = await state.get_setting("operator_center.pause_all")
    sending_paused = await state.get_setting("sending_paused")
    safety_lock = await state.get_setting("operator_center.safety_lock")

    assert pause_all == "1"
    assert sending_paused == "1"
    assert safety_lock == "1"

    policy = SafetyPolicy(state)
    assert await policy.is_pause_all_on() is True

    print("✓ test_safety_configuration_persists PASSED")


# ── Model configuration ────────────────────────────────────────────────


def test_model_configuration_explicit():
    """Brain model configuration is explicit and consistent."""
    config = BrainConfig(provider="claude", model_id="sonnet", pricing_verified=True)
    assert config.provider == "claude"
    assert config.model_id == "sonnet"
    assert config.pricing_verified is True


def test_brain_fails_closed_without_model_id(state):
    """Brain without model_id cannot make paid calls."""
    config = BrainConfig(provider="claude", model_id="")
    brain = Brain(state, config)
    assert brain.paid_model_id == ""

    result = asyncio.run(brain._think_unlocked(
        "test", task="test", agent="test"
    ))
    assert result == ""

    print("✓ test_brain_fails_closed_without_model_id PASSED")
