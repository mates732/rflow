import asyncio
import hashlib
import json
import sqlite3
import sys
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest
import psycopg

from rflow.config import EnvConfig, load_config
from rflow.email_test_mode import (
    EmailTestError,
    _build_message,
    _provider,
    _production_pause_active,
    _session,
    approval_confirmation,
    ai_send_confirm,
    ai_synthesize_confirm,
    ai_synthesize_reply,
    approve,
    prepare,
    prepare_workflow,
    prepare_workflow_draft,
    receive_reply,
    send,
    send_response,
    send_confirmation,
    status,
)
from rflow.integrations.mail_provider import InboundMessage
from rflow.integrations.smtp_mail import (
    SmtpImapProvider,
)
from rflow.integrations.smtp_mail import (
    TestEmailPermit as EmailTestPermit,
)
from rflow.state import StateManager


@pytest.fixture
def config():
    value = load_config()
    value.channels.email.provider = "smtp"
    value.channels.email.enabled = False
    value.channels.email.require_approval = True
    value.channels.email.signature.logo = ""
    value.daily_workflow.enabled = False
    value.persona.name = "Example"
    value.persona.email = "sender@sender.example"
    value.icp.country_code = "CZ"
    value.icp.language_code = "cs"
    return value


@pytest.fixture
def env():
    return EnvConfig(
        smtp_host="smtppro.zoho.eu",
        smtp_port=465,
        smtp_username="sender@sender.example",
        smtp_password="fictional",
        imap_host="imappro.zoho.eu",
        imap_port=993,
        imap_username="sender@sender.example",
        imap_password="fictional",
    )


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    temp_root = tmp_path / "system-temp"
    temp_root.mkdir()
    prod_root = tmp_path / "workspace"
    prod_root.mkdir()
    prod_db = prod_root / "production.sqlite"
    with sqlite3.connect(prod_db) as db:
        db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        db.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            (("sending_paused", ""), ("operator_center.pause_all", "")),
        )
    monkeypatch.setattr("rflow.email_test_mode.tempfile.gettempdir", lambda: str(temp_root))
    monkeypatch.setattr(
        "rflow.email_test_mode.current_home",
        lambda: SimpleNamespace(root=prod_root, db_path=prod_db),
    )
    return prod_db


@pytest.fixture
def recipient(monkeypatch, tmp_path):
    path = tmp_path / "private" / "email-test-recipient"
    path.parent.mkdir(mode=0o700)
    path.write_text("operator@example.test\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setattr("rflow.email_test_mode.RECIPIENT_FILE", path)
    return path


@pytest.fixture(autouse=True)
def forbid_unmocked_smtp(monkeypatch):
    async def fail_if_live_smtp(*args, **kwargs):
        raise AssertionError("email-test tests must not use a live SMTP connection")

    def fail_if_live_imap(*args, **kwargs):
        raise AssertionError("email-test tests must not use a live IMAP connection")

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", fail_if_live_smtp)
    monkeypatch.setattr("rflow.integrations.smtp_mail.imaplib.IMAP4_SSL", fail_if_live_imap)


async def _prepare(config, env):
    return await prepare(config, env)


async def _approve(config, env, prepared):
    return await approve(
        config, env, prepared["session_id"],
        approval_confirmation(prepared["session_id"]),
    )


async def _send(config, env, prepared):
    return await send(
        config, env, prepared["session_id"],
        send_confirmation(prepared["session_id"]),
    )


def _stub_smtp_capture(monkeypatch):
    """Replace aiosmtplib.send with a recording stub.

    Returns the list the stub appends to so callers can assert zero DATA
    bytes after a refusal or one DATA element after a real send.
    """
    sent: list = []

    async def fake_smtp(message, **kwargs):
        sent.append(message)

    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    return sent


@pytest.mark.asyncio
async def test_workflow_draft_redirects_only_the_test_copy(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.models.company import Company
    from rflow.models.prospect import Prospect

    source = await prepare(config, env)
    state = StateManager(source["database"])
    company_id = await state.add_company(Company(name="Example clinic", domain="clinic.example"))
    prospect_id = await state.add_prospect(Prospect(
        company_id=company_id, company="Example clinic", email="info@clinic.example",
        email_status="verified", status="new",
    ))
    item_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email="info@clinic.example",
        subject="Example subject", body="Example generated draft",
        send_at="2026-01-01T10:00:00", status="pending_review",
        campaign_id="example", kind="sequence", step=1, provider="smtp",
    )
    config.daily_workflow.enabled = True
    prepared = await prepare_workflow_draft(config, env, source["session_id"], item_id)
    assert prepared["to"] == "operator@example.test"
    assert prepared["subject"] == "Example subject"
    assert prepared["body"].startswith("Example generated draft")

    await _approve(config, env, prepared)
    sent = _stub_smtp_capture(monkeypatch)
    assert (await _send(config, env, prepared))["status"] == "sent"
    assert len(sent) == 1
    assert sent[0]["To"] == "operator@example.test"
    assert sent[0]["Subject"] == "Example subject"
    assert str(sent[0]["List-Unsubscribe"]) == "<mailto:sender@sender.example?subject=odhlasit>"
    assert sent[0].get_all("Cc") is None
    assert sent[0].get_all("Bcc") is None
    original = await state.get_outbox_item(item_id)
    assert original["to_email"] == "info@clinic.example"
    assert original["status"] == "pending_review"
    with pytest.raises(EmailTestError, match="already been attempted"):
        await _send(config, env, prepared)


@pytest.mark.asyncio
async def test_workflow_draft_refuses_changed_test_recipient(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await prepare(config, env, _draft={"subject": "Subject", "body": "Body"})
    await _approve(config, env, prepared)
    recipient.write_text("changed@example.test\n", encoding="utf-8")
    sent = _stub_smtp_capture(monkeypatch)
    with pytest.raises(EmailTestError, match="recipient changed"):
        await _send(config, env, prepared)
    assert not sent


@pytest.mark.asyncio
async def test_workflow_draft_rejects_mismatched_original_recipient(
    config, env, isolated_home, recipient,
):
    source = await prepare(config, env)
    state = StateManager(source["database"])
    record = await _session(state, source["session_id"])
    item_id = await state.add_outbox_item(
        prospect_id=record["prospect_id"], to_email="other@example.test",
        subject="Subject", body="Body", send_at="2026-01-01T10:00:00",
        status="pending_review", campaign_id="example", kind="sequence",
        step=1, provider="smtp",
    )
    with pytest.raises(EmailTestError, match="match its prospect"):
        await prepare_workflow_draft(config, env, source["session_id"], item_id)


@pytest.mark.asyncio
async def test_workflow_draft_refuses_changed_body_after_approval(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await prepare(config, env, _draft={"subject": "Subject", "body": "Body"})
    await _approve(config, env, prepared)
    with sqlite3.connect(prepared["database"]) as db:
        db.execute("UPDATE outbox SET body='Changed' WHERE id=?", (prepared["outbox_id"],))
    sent = _stub_smtp_capture(monkeypatch)
    with pytest.raises(EmailTestError, match="wire message changed"):
        await _send(config, env, prepared)
    assert not sent


@pytest.mark.asyncio
async def test_workflow_draft_rejects_production_database_identifier(
    config, env, isolated_home, recipient,
):
    with pytest.raises(EmailTestError, match="valid email-test session id"):
        await prepare_workflow_draft(config, env, str(isolated_home), "item")


@pytest.mark.asyncio
async def test_isolated_workflow_prepares_and_sends_only_one_test_message(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.daily import DailyWorkflow
    from rflow.models.company import Company
    from rflow.models.prospect import Prospect

    before = hashlib.sha256(Path(isolated_home).read_bytes()).hexdigest()

    async def copy_context(state):
        pass

    async def run_due(self, *, manual=False):
        assert manual and self.discovery_limit == 1
        assert self.config.daily_workflow.profile_limit == 1
        company_id = await self.state.add_company(
            Company(name="Example clinic", domain="clinic.example"))
        prospect_id = await self.state.add_prospect(Prospect(
            company_id=company_id, company="Example clinic", email="info@clinic.example",
            email_status="verified", status="new",
        ))
        await self.state.add_outbox_item(
            prospect_id=prospect_id, to_email="info@clinic.example",
            subject="Generated", body="Generated by the workflow",
            send_at="2026-01-01T10:00:00", status="pending_review",
            campaign_id="example", kind="sequence", step=1, provider="smtp",
        )
        return {"status": "completed", "qualified_company_ids": [company_id],
                "counts": {"emails_generated": 1}}

    monkeypatch.setattr("rflow.email_test_mode._copy_workflow_context", copy_context)
    monkeypatch.setattr(DailyWorkflow, "run_due", run_due)
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "outreach"
    prepared = await prepare_workflow(config, env)
    assert prepared["workflow_counts"]["emails_generated"] == 1
    assert prepared["to"] == "operator@example.test"
    await _approve(config, env, prepared)
    sent = _stub_smtp_capture(monkeypatch)
    assert (await _send(config, env, prepared))["status"] == "sent"
    assert len(sent) == 1 and sent[0]["To"] == "operator@example.test"
    assert "Generated by the workflow" in sent[0].get_content()
    assert hashlib.sha256(Path(isolated_home).read_bytes()).hexdigest() == before


@pytest.mark.asyncio
async def test_real_daily_stages_create_one_redirected_test_draft(
    config, env, isolated_home, recipient, monkeypatch,
):
    from unittest.mock import AsyncMock
    from rflow.agents.writer import Writer
    from rflow.models.company import Company
    from rflow.signals import seed_signal_catalog

    calls = []
    found = {}

    async def context(state):
        await seed_signal_catalog(state)
        await state.set_signal_status("BUSINESS_CONTACT", "confirmed")

    async def discover(state, config, provider, queries, *, daily_key, max_spend, max_results):
        calls.append("discover")
        assert max_results == 1
        run = await state.start_run("discover", params={"daily_key": daily_key})
        company_id = await state.add_company(
            Company(name="Example clinic", domain="clinic.example", industry="dentist"))
        found["company_id"] = company_id
        await state.record_discovery_source(
            company_id, run, "dentist Example City", "https://clinic.example/",
            "fake", "Example clinic", "", "relevant", "Example City")
        await state.finish_run(run, status="completed", records=1)
        return SimpleNamespace(run_id=run, new_companies=1, found=1, queries_ran=1, errors=[])

    async def profile(state, *, discovery_run_id, **kwargs):
        calls.append("profile")
        company_id = found["company_id"]
        run = await state.start_run("profile", params={"discovery_run_id": discovery_run_id})
        attempt = await state.start_profile_attempt(company_id, run)
        source = "https://clinic.example/contact"
        await state.add_observation(
            company_id=company_id, signal_code="BUSINESS_CONTACT", collector="profile",
            run_id=run, value_text=json.dumps({"kind": "email", "value": "info@clinic.example",
                                               "evidence_url": source}),
            evidence_url=source,
        )
        await state.complete_profile_attempt(
            attempt, status="completed", observations=1, reachable=True,
            identity_status="validated", contact_count=1, source_url=source, error="",
        )
        await state.finish_run(run, status="completed", records=1)
        return 1, 1, run

    async def draft(self, prospect):
        calls.append("writer")
        return {"subject": "Generated", "body": "Example generated message"}

    async def humanize(brain, drafts, **kwargs):
        return drafts

    monkeypatch.setattr("rflow.email_test_mode._copy_workflow_context", context)
    monkeypatch.setattr("rflow.collectors.discover.run_discovery", discover)
    monkeypatch.setattr("rflow.pipeline.run_profile_stage", profile)
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", AsyncMock(return_value="mx.example"))
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon",
                        AsyncMock(return_value={"status": "safe"}))
    monkeypatch.setattr(Writer, "_write_personal_email", draft)
    monkeypatch.setattr(Writer, "_keep_to_rules", AsyncMock(side_effect=lambda draft, **kwargs: draft))
    monkeypatch.setattr("rflow.agents.writer.humanize", humanize)
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "outreach"
    config.icp.industries = ["dentist"]
    config.icp.geography = ["Example City"]
    config.compliance.postal_address = "123 Example Street, Example City"
    config.compliance.czech_outreach.verifier = "reoon"
    config.compliance.czech_outreach.require_processor_review = False
    env.reoon_api_key = "fictional"
    prepared = await prepare_workflow(config, env)
    assert calls == ["discover", "profile", "writer"]
    assert prepared["workflow_counts"]["contacts_created"] == 1
    assert prepared["workflow_counts"]["emails_generated"] == 1
    await _approve(config, env, prepared)
    sent = _stub_smtp_capture(monkeypatch)
    assert (await _send(config, env, prepared))["status"] == "sent"
    assert len(sent) == 1 and sent[0]["To"] == "operator@example.test"
    assert "Example generated message" in sent[0].get_content()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "none", "unqualified", "multiple"])
async def test_isolated_workflow_refuses_incomplete_or_ambiguous_results(
    config, env, isolated_home, recipient, monkeypatch, outcome,
):
    from rflow.daily import DailyWorkflow
    from rflow.models.company import Company
    from rflow.models.prospect import Prospect

    async def copy_context(state):
        pass

    async def run_due(self, *, manual=False):
        if outcome == "failed":
            return {"status": "failed"}
        company_id = await self.state.add_company(
            Company(name="Example clinic", domain="clinic.example"))
        prospect_id = await self.state.add_prospect(Prospect(
            company_id=company_id, company="Example clinic",
            email="info@clinic.example", email_status="verified", status="new",
        ))
        for index in range(2 if outcome == "multiple" else 0 if outcome == "none" else 1):
            await self.state.add_outbox_item(
                prospect_id=prospect_id, to_email="info@clinic.example",
                subject="Generated", body="Generated", send_at="2026-01-01T10:00:00",
                status="pending_review", campaign_id=f"example-{index}",
                kind="sequence", step=1, provider="smtp",
            )
        return {"status": "completed", "qualified_company_ids":
                [] if outcome == "unqualified" else [company_id]}

    monkeypatch.setattr("rflow.email_test_mode._copy_workflow_context", copy_context)
    monkeypatch.setattr(DailyWorkflow, "run_due", run_due)
    config.daily_workflow.enabled = True
    config.daily_workflow.mode = "outreach"
    with pytest.raises(EmailTestError, match="did not complete|did not create one qualified"):
        await prepare_workflow(config, env)


@pytest.mark.asyncio
async def test_workflow_context_copies_only_approved_knowledge_and_confirmed_signals(
    config, env, isolated_home, recipient, monkeypatch, tmp_path,
):
    from rflow.email_test_mode import _copy_workflow_context
    from rflow.signals import seed_signal_catalog

    root = tmp_path / "source-workspace"
    root.mkdir()
    source_db = root / "state.db"
    source = StateManager(str(source_db))
    await source.init_db()
    await seed_signal_catalog(source)
    await source.set_signal_status("BUSINESS_CONTACT", "confirmed")
    await source.set_setting("operator_center.automations", '{"lead_discovery": false}')
    async with source._connect() as db:
        await db.execute(
            "INSERT INTO knowledge_entries "
            "(id,title,category,content,approved,source_ref,review_status,verification_status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("approved", "Example", "product", "Approved fact", 1, "private://example",
             "approved", "operator_verified"),
        )
        await db.execute(
            "INSERT INTO knowledge_entries "
            "(id,title,category,content,approved,source_ref,review_status,verification_status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("pending", "Pending", "product", "Unapproved fact", 0, "private://pending",
             "pending", "unverified"),
        )
        await db.commit()
    monkeypatch.setattr("rflow.email_test_mode.current_home",
                        lambda: SimpleNamespace(root=root, db_path=source_db))
    prepared = await prepare(config, env)
    isolated = StateManager(prepared["database"])
    await _copy_workflow_context(isolated)
    assert "BUSINESS_CONTACT" in await isolated.confirmed_signal_codes()
    entries = await isolated.list_knowledge_entries()
    assert [entry["id"] for entry in entries] == ["approved"]
    assert await isolated.get_setting("operator_center.automations") == '{"lead_discovery": false}'


@pytest.mark.asyncio
async def test_workflow_cli_sends_once_only_when_requested(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow import email_test_cli

    prepared = await prepare(config, env, _draft={"subject": "Subject", "body": "Body"})
    prepared["workflow_counts"] = {"emails_generated": 1}

    async def workflow(*args):
        return prepared

    monkeypatch.setattr(email_test_cli, "load_config", lambda: config)
    monkeypatch.setattr(email_test_cli, "load_env", lambda: env)
    monkeypatch.setattr(email_test_cli, "prepare_workflow", workflow)
    sent = _stub_smtp_capture(monkeypatch)
    assert await email_test_cli._run_workflow(SimpleNamespace(send_once=False)) == 0
    assert not sent
    assert await email_test_cli._run_workflow(SimpleNamespace(send_once=True)) == 0
    assert len(sent) == 1
    assert sent[0]["To"] == "operator@example.test"


@pytest.mark.asyncio
async def test_prepare_is_private_isolated_and_does_not_change_config(
    config, env, isolated_home, recipient,
):
    original_config = config.model_dump_json()
    before = hashlib.sha256(Path(isolated_home).read_bytes()).hexdigest()

    prepared = await _prepare(config, env)

    path = Path(prepared["database"])
    assert prepared["database_isolated"] is True
    assert prepared["synthetic_contact_only"] is True
    assert path.parent.parent.name == "rflow-email-test"
    assert not path.is_relative_to(Path(isolated_home).parent)
    assert path.resolve() != Path(isolated_home).resolve()
    assert prepared["to"] == "operator@example.test"
    assert prepared["from"] == "sender@sender.example"
    assert prepared["status"] == "pending_review"
    assert prepared["manual_approval_required"] is True
    assert prepared["automatic_sending"] is False
    assert config.model_dump_json() == original_config
    assert hashlib.sha256(Path(isolated_home).read_bytes()).hexdigest() == before

    state = StateManager(str(path))
    assert (await state.get_outbox_item(prepared["outbox_id"]))["status"] == "pending_review"
    assert await state.get_prospect_by_email("operator@example.test")


@pytest.mark.asyncio
async def test_recipient_is_bound_to_session_and_other_recipient_is_refused(
    config, env, isolated_home, recipient,
):
    prepared = await _prepare(config, env)
    with sqlite3.connect(prepared["database"]) as db:
        db.execute(
            "UPDATE outbox SET to_email=? WHERE id=?",
            ("other@example.test", prepared["outbox_id"]),
        )
    with pytest.raises(EmailTestError, match="Outbox item changed"):
        await _approve(config, env, prepared)

    with pytest.raises(EmailTestError, match="exactly one address"):
        recipient.write_text(
            "one@example.test\ntwo@example.test\n", encoding="utf-8",
        )
        from rflow.email_test_mode import _approved_recipient

        _approved_recipient()


@pytest.mark.asyncio
async def test_allowlist_change_refuses_existing_session(
    config, env, isolated_home, recipient,
):
    prepared = await _prepare(config, env)
    recipient.write_text("changed@example.test\n", encoding="utf-8")

    from rflow.email_test_mode import preview

    with pytest.raises(EmailTestError, match="approved test recipient changed"):
        await preview(config, env, prepared["session_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["Cc", "Bcc"])
async def test_test_transport_rejects_cc_and_bcc(
    config, env, isolated_home, recipient, header,
):
    prepared = await _prepare(config, env)
    state = StateManager(prepared["database"])
    item = await state.get_outbox_item(prepared["outbox_id"])
    provider = _provider(config, env)
    message = _build_message(provider, item)
    message[header] = "extra@example.test"
    permit = EmailTestPermit(
        recipient=prepared["to"],
        sender=prepared["from"],
        subject=prepared["subject"],
        body=prepared["body"],
        message_id=prepared["message_id"],
        message_sha256=prepared["message_sha256"],
    )

    with pytest.raises(ValueError, match="CC/BCC"):
        provider.validate_test_message(message, permit)


def test_test_reply_search_uses_bounded_sender_subject_then_checks_thread(
    config, env, monkeypatch,
):
    provider = _provider(config, env)
    message_id = "<original@example.test>"
    reply = EmailMessage()
    reply["From"] = "Test Operator <operator@example.test>"
    reply["To"] = provider.identity.address
    reply["Subject"] = "Re: " + "TEST R FLOW – ověření e-mailového spojení"
    reply["Message-ID"] = "<reply@example.test>"
    reply["In-Reply-To"] = message_id
    reply["References"] = message_id
    reply.set_content("R FLOW odpověď")
    raw = reply.as_bytes()
    raw_headers = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"

    class FakeImap:
        def login(self, username, password):
            assert username == "sender@sender.example"
            assert password == "fictional"
            return "OK", [b"authenticated"]

        def select(self, mailbox, readonly=False):
            assert mailbox == "INBOX" and readonly is True
            return "OK", [b"1"]

        def uid(self, command, *args):
            if command == "search":
                assert args[-2:] == ("SUBJECT", '"TEST R FLOW"')
                return "OK", [b"7"]
            if command == "fetch" and "HEADER.FIELDS" in args[1]:
                return "OK", [(b"7", raw_headers)]
            if command == "fetch" and args[1] == "(BODY.PEEK[])":
                return "OK", [(b"7", raw)]
            raise AssertionError(f"unexpected IMAP command: {command}")

        def logout(self):
            return "BYE", [b"logged out"]

    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.imaplib.IMAP4_SSL",
        lambda *args, **kwargs: FakeImap(),
    )

    parsed = provider._fetch_test_reply(
        message_id, "operator@example.test",
        "TEST R FLOW – ověření e-mailového spojení",
    )

    assert parsed is not None
    assert parsed.message_id == "<reply@example.test>"
    assert parsed.in_reply_to == message_id
    assert parsed.body.strip() == "R FLOW odpověď"


@pytest.mark.asyncio
async def test_manual_approval_single_send_and_duplicate_refusal(
    config, env, isolated_home, recipient, monkeypatch,
):
    sent = []

    async def fake_smtp(message, **kwargs):
        sent.append(message.as_bytes())

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    prepared = await _prepare(config, env)
    with pytest.raises(EmailTestError, match="approve"):
        await _send(config, env, prepared)
    with pytest.raises(EmailTestError, match="Explicit confirmation"):
        await approve(config, env, prepared["session_id"], "wrong")
    await _approve(config, env, prepared)
    result = await _send(config, env, prepared)

    assert result["status"] == "sent"
    assert result["smtp_code"] == 250
    assert result["smtp_attempts"] == 1
    assert result["retry_allowed"] is False
    assert len(sent) == 1
    with pytest.raises(EmailTestError, match="already been attempted"):
        await _send(config, env, prepared)
    assert len(sent) == 1
    assert (await status(prepared["session_id"]))["attempts"] == 1


@pytest.mark.asyncio
async def test_concurrent_send_claims_only_one_attempt(
    config, env, isolated_home, recipient, monkeypatch,
):
    sent = []

    async def fake_smtp(message, **kwargs):
        await asyncio.sleep(0.02)
        sent.append(message.as_bytes())

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    results = await asyncio.gather(
        _send(config, env, prepared), _send(config, env, prepared),
        return_exceptions=True,
    )

    assert sum(isinstance(result, dict) and result["status"] == "sent"
               for result in results) == 1
    assert len(sent) == 1
    assert (await status(prepared["session_id"]))["attempts"] == 1


@pytest.mark.asyncio
async def test_smtp_failure_is_logged_once_and_never_retried(
    config, env, isolated_home, recipient, monkeypatch,
):
    calls = 0

    async def failing_smtp(message, **kwargs):
        nonlocal calls
        calls += 1
        raise TimeoutError("ambiguous mock failure")

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", failing_smtp)
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    result = await _send(config, env, prepared)

    assert result["status"] == "uncertain"
    assert result["smtp_attempts"] == 1
    assert result["retry_allowed"] is False
    assert calls == 1
    with pytest.raises(EmailTestError, match="already been attempted"):
        await _send(config, env, prepared)
    assert calls == 1


@pytest.mark.asyncio
async def test_pause_all_blocks_before_any_smtp_attempt(
    config, env, isolated_home, recipient, monkeypatch,
):
    calls = []

    async def fake_smtp(message, **kwargs):
        calls.append(message)

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    with sqlite3.connect(isolated_home) as db:
        db.execute(
            "UPDATE settings SET value='1' WHERE key='operator_center.pause_all'"
        )

    with pytest.raises(EmailTestError, match="Pause All"):
        await _send(config, env, prepared)
    assert calls == []
    assert (await status(prepared["session_id"]))["attempts"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["send", "synthesize", "reply"])
@pytest.mark.parametrize("failure", ["paused", "unavailable", "invalid"])
async def test_postgres_pause_gate_blocks_all_email_test_side_effects(
    config, env, isolated_home, recipient, monkeypatch, operation, failure,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    dsn = "postgresql://test@localhost/test"
    monkeypatch.setenv("RFLOW_DATABASE_URL", dsn)
    observed = []

    @contextmanager
    def fake_connection(locator):
        observed.append(locator)
        if failure == "unavailable":
            raise psycopg.OperationalError("synthetic connection failure")

        class FakeConnection:
            def execute(self, sql, params):
                assert sql.startswith("SELECT key, value FROM settings")
                assert params == ("sending_paused", "operator_center.pause_all")
                return self

            def fetchall(self):
                return [("operator_center.pause_all", "1" if failure == "paused" else "invalid")]

        yield FakeConnection()

    monkeypatch.setattr("rflow.email_test_mode.storage.connect_sync", fake_connection)
    session_id = prepared["session_id"]
    with pytest.raises(EmailTestError, match="Pause All"):
        if operation == "send":
            await _send(config, env, prepared)
        elif operation == "synthesize":
            await ai_synthesize_reply(
                config, env, session_id, brain=object(),
                confirmation=ai_synthesize_confirm(session_id),
            )
        else:
            await send_response(
                config, env, session_id, confirmation=ai_send_confirm(session_id),
            )
    assert observed == ["pg:" + dsn]
    assert (await status(session_id))["attempts"] == 0


@pytest.mark.asyncio
async def test_email_test_checks_configured_sqlite_not_default(
    config, env, isolated_home, recipient, monkeypatch, tmp_path,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    configured = tmp_path / "configured.sqlite"
    with sqlite3.connect(configured) as db:
        db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO settings VALUES ('operator_center.pause_all', '1')")
    monkeypatch.setenv("RFLOW_DB_PATH", str(configured))
    with pytest.raises(EmailTestError, match="Pause All"):
        await _send(config, env, prepared)
    assert (await status(prepared["session_id"]))["attempts"] == 0


@pytest.mark.asyncio
async def test_email_test_refuses_configured_session_database(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    monkeypatch.setenv("RFLOW_DB_PATH", prepared["database"])
    with pytest.raises(EmailTestError, match="workspace database"):
        await _send(config, env, prepared)
    assert (await status(prepared["session_id"]))["attempts"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["", "not-a-postgres-url"])
async def test_email_test_refuses_invalid_production_database_configuration(
    config, env, isolated_home, recipient, monkeypatch, url,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.setenv("RFLOW_DATABASE_URL", url)
    with pytest.raises(EmailTestError, match="Cannot verify production Pause All"):
        await _send(config, env, prepared)
    with sqlite3.connect(prepared["database"]) as db:
        assert db.execute(
            "SELECT attempts FROM email_test_sessions WHERE id=?",
            (prepared["session_id"],),
        ).fetchone()[0] == 0


def test_missing_pause_settings_fail_closed(tmp_path):
    db_path = tmp_path / "no-settings.sqlite"
    sqlite3.connect(db_path).close()
    with pytest.raises(EmailTestError, match="Cannot verify production Pause All"):
        _production_pause_active(str(db_path))


@pytest.mark.asyncio
async def test_exact_imap_reply_stops_followups_and_persists_handoff(
    config, env, isolated_home, recipient, monkeypatch,
):
    sent = []

    async def fake_smtp(message, **kwargs):
        sent.append(message.as_bytes())

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    await _send(config, env, prepared)
    state = StateManager(prepared["database"])
    record = await _session(state, prepared["session_id"])
    followup_id = await state.add_outbox_item(
        prospect_id=record["prospect_id"],
        to_email=record["recipient"],
        subject="Internal follow-up test",
        body="Never sent",
        send_at="2999-01-01T00:00:00",
        status="pending_review",
        campaign_id="email-test-follow-up:" + prepared["session_id"],
        step=2,
        kind="sequence",
    )

    async def fake_reply(self, message_id, expected_from, expected_subject):
        assert expected_subject == prepared["subject"]
        return InboundMessage(
            provider_id="fake-imap-reply-1",
            from_email=expected_from,
            to_email=record["sender"],
            subject="Re: " + prepared["subject"],
            body=(
                "R FLOW odpověď\n\n"
                "> toto je jednorázový test — nejde o obchodní nabídku ani oslovení."
            ),
            message_id="<reply@example.test>",
            in_reply_to=message_id,
            thread_ref=message_id,
        )

    monkeypatch.setattr(SmtpImapProvider, "get_test_reply", fake_reply)
    result = await receive_reply(config, env, prepared["session_id"])

    assert result["status"] == "reply_processed"
    assert result["intent"] == "unknown"
    assert result["followups_stopped"] is True
    assert result["handoff_persisted"] is True
    assert result["ai_used"] is False
    assert (await state.get_prospect(record["prospect_id"])).status == "replied"
    assert (await state.get_outbox_item(followup_id))["status"] == "cancelled"

    reopened = StateManager(prepared["database"])
    handoff = await reopened.get_sales_handoff(record["conversation_id"])
    assert handoff and handoff["summary"]["reason_code"] == "test_reply_requires_review"
    assert (await receive_reply(config, env, prepared["session_id"]))["duplicate"] is True


def test_cli_does_not_accept_a_recipient_override(monkeypatch, capsys):
    from rflow.cli import main

    monkeypatch.setattr(
        sys, "argv",
        ["rflow", "email-test", "prepare", "--to", "other@example.test"],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


# ── AI-extension tests ─────────────────────────────────────────────────
# All of these run with a stub brain; no real Claude/Codex call ever fires.
# The brain stub returns deterministic Czech intents via the standard brain
# interface so we drive the production code path end-to-end.

# The autouse `forbid_unmocked_smtp` fixture refuses any smtp.send() call,
# so we craft a synthesized state without ever touching the real provider.

async def _force_session_to_reply_processed(prepared):
    """Drive the test session to reply_processed without invoking smtp/IMAP."""
    state = StateManager(prepared["database"])
    inbox_id, _ = await state.store_inbox_message({
        "provider_id": "aid-test-inbox-1",
        "from_email": prepared["to"],
        "to_email": prepared["from"],
        "subject": "Re: " + prepared["subject"],
        "body": ("Dobrý den, děkuji. Ráda bych věděla víc."),
        "message_id": "<reply-aid-a@example.test>",
        "in_reply_to": prepared["message_id"],
        "thread_ref": prepared["message_id"],
        "date": "2026-11-19T12:00:00",
    })
    await state.mark_reply_processed(inbox_id)
    async with state._connect() as db:
        await db.execute(
            "UPDATE email_test_sessions SET status='reply_processed', "
            "reply_id=?, reply_intent='unknown' WHERE id=?",
            (inbox_id, prepared["session_id"]),
        )
        await db.commit()
    return state, inbox_id


async def _force_session_to_sent(prepared):
    """Drive a session straight to status=sent without invoking SMTP."""
    state = StateManager(prepared["database"])
    async with state._connect() as db:
        await db.execute(
            "UPDATE email_test_sessions SET status='sent' WHERE id=?",
            (prepared["session_id"],),
        )
        await db.execute(
            "UPDATE outbox SET status='sent', sent_at=? WHERE id=?",
            ("2026-11-19T12:00:00Z", prepared["outbox_id"]),
        )
        await db.commit()
    return state


class _StubBrainResult:
    def __init__(self, text):
        self.text = text


class _StubBrain:
    """Stub brain for ai-respond tests; mirrors the brain.Brain surface used by Handler."""

    def __init__(self, intent="interested",
                 body="Dobrý den, děkujeme za zájem o spolupráci.",
                 classification_text=None):
        self.provider = "claude"
        self.model = "sonnet"
        self.model_id = "claude-sonnet-test"
        self.model_label = "Stub Claude"
        self.brain_status = "ok"
        self.budget_manager = None
        self.paused_reason = ""
        self.intent = intent
        self.body = body
        self.classification_text = classification_text or intent
        self.calls = []
        self.model_calls = []

    @property
    def paid_model_id(self):
        return self.model_id

    async def classify_reply(self, text, prospect, conversation):
        self.calls.append(("classify_reply", text))
        return self.intent

    async def rephrase(self, text, *, agent="", task=""):
        self.calls.append(("rephrase", text))
        return text

    async def think_json(self, prompt, *, agent="", task="", **kwargs):
        self.calls.append(("think_json", (agent, task)))
        self.model_calls.append(("think_json", prompt))
        return {"subject": "Re: TEST", "body": self.body}

    async def ask(self, prompt, **kwargs):
        self.calls.append(("ask", prompt))
        return _StubBrainResult(self.body)

    async def think(self, prompt, *, session_id=None, expect_json=False,
                timeout=300, max_retries=2, agent="", task="", **kwargs):
        self.calls.append(("think", (agent, task)))
        self.model_calls.append(("think", prompt))
        if agent == "handler" and task == "classify_intent":
            return self.classification_text
        return self.body

    def load_skills_for_agent(self, agent):
        return {}

    def load_prompt(self, agent, **kwargs):
        return ""

    async def preflight(self):
        return ""

    async def is_within_budget(self, *a, **k):
        return True


@pytest.mark.asyncio
async def test_ai_synthesize_requires_explicit_confirmation(
    config, env, isolated_home, recipient,
):
    from rflow.email_test_mode import ai_synthesize_reply, ai_synthesize_confirm
    prepared = await _prepare(config, env)
    await _force_session_to_sent(prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    # no monkey-patching needed — receive_reply never fires here
    with pytest.raises(EmailTestError, match="Explicit confirmation"):
        await ai_synthesize_reply(
            config, env, prepared["session_id"], brain=_StubBrain(),
            confirmation="not the real thing")
    with pytest.raises(EmailTestError, match="Explicit confirmation"):
        await ai_synthesize_reply(
            config, env, prepared["session_id"], brain=_StubBrain(),
            confirmation="")
    with pytest.raises(EmailTestError, match="Empty brain"):
        await ai_synthesize_reply(
            config, env, prepared["session_id"], brain=None,
            confirmation=ai_synthesize_confirm(prepared["session_id"]))


@pytest.mark.asyncio
async def test_ai_synthesize_blocks_when_paused(
    config, env, isolated_home, recipient,
):
    from rflow.email_test_mode import ai_synthesize_reply, ai_synthesize_confirm
    prepared = await _prepare(config, env)
    await _force_session_to_sent(prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    with sqlite3.connect(isolated_home) as db:
        db.execute("UPDATE settings SET value='1' WHERE key='sending_paused'")
    with pytest.raises(EmailTestError, match="Pause All"):
        await ai_synthesize_reply(
            config, env, prepared["session_id"], brain=_StubBrain(),
            confirmation=ai_synthesize_confirm(prepared["session_id"]))


@pytest.mark.asyncio
async def test_ai_synthesize_refuses_before_real_reply(
    config, env, isolated_home, recipient,
):
    from rflow.email_test_mode import ai_synthesize_reply, ai_synthesize_confirm
    prepared = await _prepare(config, env)
    # do NOT advance the state to sent/reply_processed
    with pytest.raises(EmailTestError, match="check-reply"):
        await ai_synthesize_reply(
            config, env, prepared["session_id"], brain=_StubBrain(),
            confirmation=ai_synthesize_confirm(prepared["session_id"]))


@pytest.mark.asyncio
async def test_ai_synthesize_uses_real_brain_and_stages_response(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import ai_synthesize_reply, ai_synthesize_confirm
    prepared = await _prepare(config, env)
    await _force_session_to_sent(prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    real_stage = []
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        real_stage.append(body)
        item_id = await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-aid-stage:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
        return item_id
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "Cooperation", "category": "service",
                 "content": "We build virtual receptionists.",
                 "source_ref": "https://internal/knowledge/k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    def fake_relevant(text, entries):
        return list(entries)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        fake_relevant)
    brain = _StubBrain(intent="interested",
                       body="Dobrý den, děkujeme za Váš zájem o spolupráci.")
    result = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=brain,
        confirmation=ai_synthesize_confirm(prepared["session_id"]),
        estimated_cost_usd=0.05)
    assert result["ai_used"] is True
    assert result["intent"] == "interested"
    assert result["response_staged"] is True
    assert result["response_outbox_id"]
    assert len(real_stage) == 1
    assert "děkujeme za Váš zájem" in real_stage[0]
    assert len(brain.calls) >= 1
    record = await _session(state, prepared["session_id"])
    assert record["ai_intent"] == "interested"
    assert record["ai_response_outbox_id"] == result["response_outbox_id"]
    assert record["ai_response_attempts"] == 0
    response_item = await state.get_outbox_item(result["response_outbox_id"])
    assert response_item["status"] == "pending_review"
    assert response_item["kind"] == "reply"


@pytest.mark.asyncio
async def test_ai_synthesize_refuses_a_second_invocation(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import ai_synthesize_reply, ai_synthesize_confirm
    prepared = await _prepare(config, env)
    await _force_session_to_sent(prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-aid-second:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "Cooperation", "category": "service",
                 "content": "Service info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    first = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    assert first["response_staged"] is True
    with pytest.raises(EmailTestError, match="already been run"):
        await ai_synthesize_reply(
            config, env, prepared["session_id"], brain=_StubBrain(),
            confirmation=ai_synthesize_confirm(prepared["session_id"]))


@pytest.mark.asyncio
async def test_send_response_requires_real_ai_session(
    config, env, isolated_home, recipient,
):
    from rflow.email_test_mode import send_response, ai_send_confirm
    prepared = await _prepare(config, env)
    await _force_session_to_sent(prepared)
    with pytest.raises(EmailTestError, match="No AI response"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    with pytest.raises(EmailTestError, match="Explicit confirmation"):
        await send_response(
            config, env, prepared["session_id"], confirmation="")


@pytest.mark.asyncio
async def test_send_response_refuses_when_paused(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _force_session_to_sent(prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-send-pause:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    with sqlite3.connect(isolated_home) as db:
        db.execute("UPDATE settings SET value='1' WHERE key='sending_paused'")
    with pytest.raises(EmailTestError, match="Pause All"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))


@pytest.mark.asyncio
async def test_send_response_sends_once_and_blocks_repeat(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _force_session_to_sent(prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-send-ok:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    assert len(sent) == 0   # no real send during synthesize
    result = await send_response(
        config, env, prepared["session_id"],
        confirmation=ai_send_confirm(prepared["session_id"]))
    assert result["status"] == "sent"
    assert result["smtp_code"] == 250
    assert result["smtp_attempts"] == 1
    assert len(sent) == 1
    with pytest.raises(EmailTestError, match="already been attempted"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    assert len(sent) == 1
    record = await _session(state, prepared["session_id"])
    assert record["ai_response_attempts"] == 1


# -- Known limits for the email-test extension --
#
# The reply-staging flow is single-shot and idempotent (an inbox_id and the
# Sender's session rowguard prevent a re-stage). Editing the staged Outbox
# row's body between stage-time and send-time is NOT yet caught by a SHA-256
# comparison — `send_response` re-derives both the wire message and the
# permit from the current Outbox row, so an intentional edit passes today.
# This is documented as a residual risk and would be closed by capturing the
# staged wire SHA-256 in email_test_sessions.ai_response_wire_sha256 and
# comparing it at send-time. The Czech outreach pipeline in tests/test_pilot.py
# covers that case for the regular (non-test) sender.


def test_ai_synthesize_confirm_hashes_session_id():
    from rflow.email_test_mode import (
        ai_synthesize_confirm, ai_send_confirm,
    )
    assert ai_synthesize_confirm("deadbeef" * 4) == (
        "RUN REAL AI ON REPLY deadbeefdeadbeefdeadbeefdeadbeef")
    assert ai_send_confirm("cafebabe" * 4) == (
        "SEND AI RESPONSE ONCE cafebabecafebabecafebabecafebabe")


# ─────────────────────────────────────────────────────────────────────────
# Approval integrity (fingerprint) regression — Phase F adversarial set
# ─────────────────────────────────────────────────────────────────────────
# These tests MUST run with the autouse `forbid_unmocked_smtp` /
# `forbid_unmocked_imap` fixture, and additionally override
# `_send_smtp_once` is irrelevant: the email-test mode uses `send_test_message`
# which calls aiosmtplib.send. We patch that out at the
# `rflow.integrations.smtp_mail.aiosmtplib.send` path, identical to the
# earlier sends-ok tests above.


@pytest.mark.asyncio
async def test_outbound_approve_locks_fingerprint_then_send_validates(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await _prepare(config, env)
    approved = await _approve(config, env, prepared)
    state = StateManager(prepared["database"])
    record = await _session(state, prepared["session_id"])
    fingerprint = record["outbound_wire_sha256"]
    assert len(fingerprint) == 64
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message.as_bytes())
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    result = await send(
        config, env, prepared["session_id"],
        send_confirmation(prepared["session_id"]))
    assert result["status"] == "sent"
    assert len(sent) == 1
    # The fingerprint is now stamped-once and unchanged.
    record2 = await _session(state, prepared["session_id"])
    assert record2["outbound_wire_sha256"] == fingerprint


@pytest.mark.asyncio
async def test_outbound_send_refuses_when_body_edited_after_approval(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    state = StateManager(prepared["database"])
    # Tamper with the body after approval but before send.
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET body='HIJACKED BODY' WHERE id=?",
            (prepared["outbox_id"],))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    # Either the fingerprint check or _build_message's canonical-body
    # check is a correct, safe refusal. We accept either.
    with pytest.raises(EmailTestError,
                       match="Approved fingerprint|fixed test message|refusing"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_outbound_send_refuses_when_subject_edited_after_approval(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    state = StateManager(prepared["database"])
    # Outbox subject is the constant SUBJECT; an external edit to it
    # is caught by the fingerprint check (and originally by the
    # _build_message constant check). Either rejection is correct.
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET subject='HIJACKED SUBJECT' WHERE id=?",
            (prepared["outbox_id"],))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError,
                       match="Approved fingerprint|fixed test message|refusing"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_outbound_send_refuses_when_recipient_edited_after_approval(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    state = StateManager(prepared["database"])
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET to_email='intruder@example.test' WHERE id=?",
            (prepared["outbox_id"],))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    # Recipient edit: build_message passes (uses item values), but
    # validate_test_message or our fingerprint check should refuse.
    with pytest.raises(EmailTestError,
                       match="Approved fingerprint|recipient does not match|fixed test|refusing"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_outbound_send_refuses_when_outbox_message_id_tampered(
    config, env, isolated_home, recipient, monkeypatch,
):
    """An Outbox-row message_id that differs from the approved fingerprint
    is detected. (The Outbox.message_id is normally computed from item_id
    at prepare_message time and is stable across edits — but a manual
    DB edit must be caught so the operator can't impersonate a thread.)"""
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    state = StateManager(prepared["database"])
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET message_id='<inject@example.test>' WHERE id=?",
            (prepared["outbox_id"],))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError, match="Approved fingerprint|test message"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_outbound_send_refuses_when_outbox_row_replaced(
    config, env, isolated_home, recipient, monkeypatch,
):
    """Replace the Outbox row's content entirely after approval."""
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    state = StateManager(prepared["database"])
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET body='HIJACKED BODY', subject='HIJACKED SUBJECT', "
            "to_email='intruder@example.test' "
            "WHERE id=?",
            (prepared["outbox_id"],))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError,
                       match="Approved fingerprint|fixed test message|refusing"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_outbound_send_refuses_when_outbox_row_deleted(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    state = StateManager(prepared["database"])
    async with state._connect() as db:
        await db.execute(
            "DELETE FROM outbox WHERE id=?", (prepared["outbox_id"],))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError,
                       match="disappeared|changed; refusing|missing|refusing"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_outbound_send_refuses_repeated_send_attempt(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message.as_bytes())
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    result = await send(
        config, env, prepared["session_id"],
        send_confirmation(prepared["session_id"]))
    assert result["status"] == "sent"
    assert len(sent) == 1
    with pytest.raises(EmailTestError, match="already been attempted"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_outbound_send_refuses_when_paused_after_approval(
    config, env, isolated_home, recipient, monkeypatch,
):
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with sqlite3.connect(isolated_home) as db:
        db.execute(
            "UPDATE settings SET value='1' WHERE key='operator_center.pause_all'")
    with pytest.raises(EmailTestError, match="Pause All"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 0
    # Permit value is preserved (no edit took effect).
    state = StateManager(prepared["database"])
    record = await _session(state, prepared["session_id"])
    assert record["status"] == "approved"


# -- AI response fingerprint adversarial set ------------------------


@pytest.mark.asyncio
async def test_ai_response_lock_fingerprint_then_send_validates(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    _stub_smtp_capture(monkeypatch)
    await _send(config, env, prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-fp-stage:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    synth = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(
            intent="interested",
            body="Originální odpověď."),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    assert synth["response_staged"] is True
    record = await _session(state, prepared["session_id"])
    fingerprint = record["ai_response_wire_sha256"]
    assert len(fingerprint) == 64
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    result = await send_response(
        config, env, prepared["session_id"],
        confirmation=ai_send_confirm(prepared["session_id"]))
    assert result["status"] == "sent"
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_ai_response_send_refuses_when_body_edited(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    _stub_smtp_capture(monkeypatch)
    await _send(config, env, prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-fp-body:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    synth = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    response_id = synth["response_outbox_id"]
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET body='HIJACKED REPLY BODY' WHERE id=?",
            (response_id,))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError, match="Approved fingerprint"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_ai_response_send_refuses_when_subject_edited(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    _stub_smtp_capture(monkeypatch)
    await _send(config, env, prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-fp-sub:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    synth = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    response_id = synth["response_outbox_id"]
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET subject='HIJACKED REPLY SUBJECT' WHERE id=?",
            (response_id,))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError, match="Approved fingerprint"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_ai_response_send_refuses_when_recipient_edited(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    _stub_smtp_capture(monkeypatch)
    await _send(config, env, prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-fp-rcpt:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    synth = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    response_id = synth["response_outbox_id"]
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET to_email='intruder@example.test' WHERE id=?",
            (response_id,))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError, match="Approved fingerprint"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_ai_response_send_refuses_when_thread_headers_edited(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    _stub_smtp_capture(monkeypatch)
    await _send(config, env, prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-fp-thread:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    synth = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    response_id = synth["response_outbox_id"]
    # Edit the In-Reply-To / References chain (the thread headers).
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET in_reply_to='<inject@example.test>', "
            "references_header='<inject@example.test>', "
            "thread_ref='<inject@example.test>' WHERE id=?",
            (response_id,))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError, match="Approved fingerprint"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_ai_response_send_refuses_when_outbox_id_replaced(
    config, env, isolated_home, recipient, monkeypatch,
):
    """Replace the entire AI-response Outbox row's content after ai-respond."""
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    _stub_smtp_capture(monkeypatch)
    await _send(config, env, prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-fp-replace:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    synth = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    response_id = synth["response_outbox_id"]
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET body='COMPLETELY REPLACED REPLY', "
            "subject='COMPLETELY REPLACED REPLY', "
            "to_email='intruder@example.test', "
            "in_reply_to='<inject@example.test>', "
            "references_header='<inject@example.test>' WHERE id=?",
            (response_id,))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError, match="Approved fingerprint"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_ai_response_send_refuses_duplicate_send(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    _stub_smtp_capture(monkeypatch)
    await _send(config, env, prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-dup:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    synth = await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    result1 = await send_response(
        config, env, prepared["session_id"],
        confirmation=ai_send_confirm(prepared["session_id"]))
    assert result1["status"] == "sent"
    assert len(sent) == 1
    with pytest.raises(EmailTestError, match="already been attempted"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_ai_response_send_refuses_when_paused_after_approval(
    config, env, isolated_home, recipient, monkeypatch,
):
    from rflow.email_test_mode import (
        ai_synthesize_reply, ai_synthesize_confirm, ai_send_confirm,
        send_response,
    )
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    _stub_smtp_capture(monkeypatch)
    await _send(config, env, prepared)
    state, _ = await _force_session_to_reply_processed(prepared)
    async def fake_stage(self_state, mid, body, *, approved_by=""):
        return await state.add_outbox_item(
            prospect_id=(await _session(state, prepared["session_id"]))["prospect_id"],
            to_email=prepared["to"],
            subject="Re: " + prepared["subject"],
            body=body,
            send_at="2026-11-19T13:00:00",
            status="pending_review",
            campaign_id="inbox-pause:" + prepared["session_id"],
            kind="reply",
            in_reply_to=prepared["message_id"],
            thread_ref=prepared["message_id"],
        )
    monkeypatch.setattr(
        "rflow.email_test_mode.stage_inbox_reply", fake_stage)
    monkeypatch.setattr(
        "rflow.operator_center.stage_inbox_reply", fake_stage)
    async def fake_approved(state):
        return [{"id": "k1", "title": "X", "category": "service",
                 "content": "Info.", "source_ref": "in://k1",
                 "source_path": "skills/communication_knowledge.local.md"}]
    monkeypatch.setattr(
        "rflow.knowledge_ingest.load_current_approved_knowledge",
        fake_approved)
    monkeypatch.setattr(
        "rflow.knowledge_ingest.relevant_approved_knowledge",
        lambda _t, entries: list(entries))
    await ai_synthesize_reply(
        config, env, prepared["session_id"], brain=_StubBrain(),
        confirmation=ai_synthesize_confirm(prepared["session_id"]))
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with sqlite3.connect(isolated_home) as db:
        db.execute(
            "UPDATE settings SET value='1' WHERE key='operator_center.pause_all'")
    with pytest.raises(EmailTestError, match="Pause All"):
        await send_response(
            config, env, prepared["session_id"],
            confirmation=ai_send_confirm(prepared["session_id"]))
    assert len(sent) == 0


@pytest.mark.asyncio
async def test_outbound_approve_then_edit_revert_then_send_fails_then_works(
    config, env, isolated_home, recipient, monkeypatch,
):
    """Edit → send fails → revert the edit → send now works."""
    audit_events = []
    original_log_action = StateManager.log_action

    async def track_audit_event(self, action_type, agent, details=None):
        if action_type.startswith("outbox_fingerprint_"):
            audit_events.append(action_type)
        await original_log_action(self, action_type, agent, details)

    monkeypatch.setattr(StateManager, "log_action", track_audit_event)
    prepared = await _prepare(config, env)
    await _approve(config, env, prepared)
    assert "outbox_fingerprint_approved" in audit_events
    state = StateManager(prepared["database"])
    # Capture the original Message-ID so we can restore it later. We edit
    # only ``message_id`` because that column is not canonical-checked by
    # _session_and_item nor by _build_message, so it is a fingerprint-only
    # hook — perfect for exercising the fingerprint rollback path.
    async with state._connect() as db:
        row = await (await db.execute(
            "SELECT message_id FROM outbox WHERE id=?",
            (prepared["outbox_id"],))).fetchone()
        original_mid = row[0]
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET message_id='<inject@example.test>' WHERE id=?",
            (prepared["outbox_id"],))
        await db.commit()
    sent = []
    async def fake_smtp(message, **kwargs):
        sent.append(message)
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.send", fake_smtp)
    with pytest.raises(EmailTestError, match="Approved fingerprint"):
        await send(
            config, env, prepared["session_id"],
            send_confirmation(prepared["session_id"]))
    assert len(sent) == 0
    assert "outbox_fingerprint_mismatch_presend" in audit_events
    # Rollback must have reset status to 'pending_review'; restore the
    # Message-ID to the original so the next approval + send is clean.
    async with state._connect() as db:
        await db.execute(
            "UPDATE outbox SET message_id=? WHERE id=?",
            (original_mid, prepared["outbox_id"]))
        await db.commit()
    await _approve(config, env, prepared)
    sent.clear()
    result = await send(
        config, env, prepared["session_id"],
        send_confirmation(prepared["session_id"]))
    assert result["status"] == "sent"
    assert len(sent) == 1
    assert "outbox_fingerprint_verified" in audit_events
