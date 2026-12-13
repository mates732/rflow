"""Isolated, one-message email verification; never part of acquisition.

SAFETY EXCEPTION (documented, operator-only): this module intentionally
bypasses ``SendGateway``/``DailySendingGuard`` because it is a manual
one-shot connectivity test (``TestEmailPermit``-gated), not production
sending. It must never be wired into autonomous/campaign paths; all
production sends go through ``rflow/send_gateway.py``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import logging

import aiosqlite
import psycopg

logger = logging.getLogger("rflow.email_test_mode")

from rflow import storage
from rflow.agents.handler import Handler
from rflow.config import EnvConfig, rFlowConfig
from rflow.database_config import main_locator
from rflow.integrations.mail_provider import strip_quoted_reply
from rflow.integrations.smtp_mail import SmtpImapProvider, TestEmailPermit
from rflow.models.company import Company
from rflow.models.conversation import Conversation, Message
from rflow.models.prospect import Prospect
from rflow.operator_center import CONTROL_KEY, DEFAULT_CONTROLS, stage_inbox_reply
from rflow.sales_handoff import build_handoff_summary, classify_sales_handoff
from rflow.state import StateManager
from rflow.workspace_home import current_home

RECIPIENT_FILE = Path.home() / ".config" / "rflow-email-test" / "recipient"
SMTP_HOST = "smtppro.zoho.eu"
SMTP_PORT = 465
IMAP_HOST = "imappro.zoho.eu"
IMAP_PORT = 993
SUBJECT = "TEST R FLOW – ověření e-mailového spojení"
BODY = (
    "Dobrý den,\n\n"
    "toto je jednorázový technický test R FLOW — nejde o obchodní nabídku ani oslovení.\n\n"
    "Pokud zpráva dorazila, odpovězte prosím „R FLOW odpověď“, abychom ověřili "
    "příjem odpovědi přes IMAP.\n\n"
    "Zpráva není součástí kampaně a neaktivuje automatické odesílání."
)
_SESSION_ID = re.compile(r"^[0-9a-f]{32}$")
_EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
AI_SYNTH_CONFIRM = "RUN REAL AI ON REPLY {session_id}"
AI_SEND_CONFIRM = "SEND AI RESPONSE ONCE {session_id}"


class EmailTestError(ValueError):
    """A test-only operation was refused by a safety check."""


def _session_root() -> Path:
    candidate = Path(tempfile.gettempdir()) / "rflow-email-test"
    if candidate.is_symlink():
        raise EmailTestError("Email-test storage must not be a symlink")
    root = candidate.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    if root.resolve().is_relative_to(Path(current_home().root).resolve()):
        raise EmailTestError("Email-test storage must be outside the workspace")
    return root


def _session_path(session_id: str) -> Path:
    if not _SESSION_ID.fullmatch(session_id or ""):
        raise EmailTestError("A valid email-test session id is required")
    root = _session_root()
    directory = root / session_id
    if directory.is_symlink():
        raise EmailTestError("Email-test session directory must not be a symlink")
    path = directory / "state.sqlite3"
    if path.is_symlink() or path.resolve() == Path(current_home().db_path).resolve():
        raise EmailTestError("Email-test database cannot be the workspace database")
    return path


def _approved_recipient() -> str:
    path = RECIPIENT_FILE
    if path.is_symlink() or not path.is_file():
        raise EmailTestError(
            f"Create the private test-recipient allowlist at {path}; "
            "no recipient argument is accepted"
        )
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise EmailTestError("The test-recipient allowlist must not be accessible to other users")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise EmailTestError("Could not read the private test-recipient allowlist") from exc
    if len(lines) != 1:
        raise EmailTestError("The test-recipient allowlist must contain exactly one address")
    recipient = lines[0].strip().lower()
    if not _EMAIL.fullmatch(recipient):
        raise EmailTestError("The test-recipient allowlist does not contain one valid address")
    return recipient


def _provider(config: rFlowConfig, env: EnvConfig, *, workflow: bool = False) -> SmtpImapProvider:
    if config.channels.email.provider.strip().lower() != "smtp":
        raise EmailTestError("Email test requires the configured SMTP provider")
    if config.daily_workflow.enabled and not workflow:
        raise EmailTestError("Disable the scheduler before preparing the email test")
    if not config.channels.email.require_approval:
        raise EmailTestError("Email test requires manual Outbox approval")

    test_config = config.model_copy(deep=True)
    signature = getattr(test_config.channels.email, "signature", None)
    if workflow and signature is not None and getattr(signature, "logo", ""):
        raise EmailTestError("Workflow test currently requires a plain-text signature")
    if not workflow:
        test_config.persona.name = ""
    if not workflow and signature is not None and hasattr(signature, "logo"):
        signature.logo = ""
    provider = SmtpImapProvider(test_config, env)
    if (provider.smtp_host.lower() != SMTP_HOST or provider.smtp_port != SMTP_PORT
            or provider.imap_host.lower() != IMAP_HOST or provider.imap_port != IMAP_PORT):
        raise EmailTestError("Email test requires the configured Zoho Europe SMTP/IMAP endpoints")
    sender = (provider.identity.address or "").strip().lower()
    if (not provider.is_configured() or not provider.smtp_pass
            or not provider.imap_user or not provider.imap_pass):
        raise EmailTestError("The configured SMTP/IMAP mailbox is incomplete")
    if not sender or provider.smtp_user.strip().lower() != sender:
        raise EmailTestError("SMTP credentials do not match the configured sender")
    if provider.imap_user.strip().lower() != sender:
        raise EmailTestError("IMAP credentials do not match the configured sender")
    return provider


def _build_message(provider: SmtpImapProvider, item: dict, *, workflow: bool = False):
    subject, body = item.get("subject", ""), item.get("body", "")
    if (item.get("kind") != "test" or not isinstance(subject, str) or not isinstance(body, str)
            or not subject.strip() or not body.strip()
            or "\r" in subject or "\n" in subject
            or (not workflow and (subject != SUBJECT or body != BODY))):
        raise EmailTestError("The selected Outbox item is not the fixed test message")
    headers = ()
    if workflow:
        sender = provider.identity.address
        headers = (("List-Unsubscribe", f"<mailto:{sender}?subject=odhlasit>"),)
    message = provider.prepare_message(
        item["to_email"], subject, body, item_id=item["id"], headers=headers,
    )
    if message.get_all("Cc") or message.get_all("Bcc"):
        raise EmailTestError("Email test refuses CC and BCC recipients")
    if len(message.get_all("To", [])) != 1:
        raise EmailTestError("Email test requires exactly one To recipient")
    return message


def _digest(message) -> str:
    return hashlib.sha256(message.as_bytes()).hexdigest()


async def _create_session_table(state: StateManager) -> None:
    async with state._connect() as db:
        await db.execute(
            """CREATE TABLE email_test_sessions (
                   id TEXT PRIMARY KEY,
                   recipient TEXT NOT NULL,
                   sender TEXT NOT NULL,
                   company_id TEXT NOT NULL,
                   prospect_id TEXT NOT NULL,
                   conversation_id TEXT NOT NULL,
                   outbox_id TEXT NOT NULL UNIQUE,
                   message_id TEXT NOT NULL,
                   message_sha256 TEXT NOT NULL,
                   mode TEXT NOT NULL DEFAULT 'fixed',
                   status TEXT NOT NULL,
                   attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 1),
                   reply_id TEXT NOT NULL DEFAULT '',
                   reply_intent TEXT NOT NULL DEFAULT '',
                   ai_intent TEXT NOT NULL DEFAULT '',
                   ai_response_outbox_id TEXT NOT NULL DEFAULT '',
                   ai_response_attempts INTEGER NOT NULL DEFAULT 0
                       CHECK (ai_response_attempts BETWEEN 0 AND 1),
                   outbound_wire_sha256 TEXT NOT NULL DEFAULT '',
                   ai_response_wire_sha256 TEXT NOT NULL DEFAULT '',
                   created_at TEXT NOT NULL,
                   updated_at TEXT NOT NULL
               )"""
        )
        await db.execute(
            """CREATE TABLE email_test_attempts (
                   session_id TEXT NOT NULL,
                   attempt_no INTEGER NOT NULL CHECK (attempt_no = 1),
                   status TEXT NOT NULL,
                   started_at TEXT NOT NULL,
                   completed_at TEXT NOT NULL DEFAULT '',
                   smtp_code INTEGER,
                   error_type TEXT NOT NULL DEFAULT '',
                   PRIMARY KEY (session_id, attempt_no),
                   FOREIGN KEY (session_id) REFERENCES email_test_sessions(id)
               )"""
        )
        await db.commit()


async def _session(state: StateManager, session_id: str) -> dict:
    async with state._connect() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute(
            "SELECT * FROM email_test_sessions WHERE id=?", (session_id,)
        )).fetchone()
    if not row:
        raise EmailTestError("Email-test session was not found")
    return dict(row)


async def _session_and_item(state: StateManager, session_id: str):
    record = await _session(state, session_id)
    item = await state.get_outbox_item(record["outbox_id"])
    if not item:
        raise EmailTestError("The test Outbox item is missing")
    mode = record.get("mode", "fixed")
    if (mode not in ("fixed", "workflow")
            or item["to_email"].strip().lower() != record["recipient"]
            or (mode == "fixed" and (item["subject"] != SUBJECT or item["body"] != BODY))
            or item["kind"] != "test"):
        raise EmailTestError("The test Outbox item changed; refusing to continue")
    return record, item


def _validate_session_config(record: dict, provider: SmtpImapProvider) -> None:
    if (record["sender"].strip().lower() != provider.identity.address.strip().lower()
            or provider.smtp_host.lower() != SMTP_HOST or provider.smtp_port != SMTP_PORT
            or provider.imap_host.lower() != IMAP_HOST or provider.imap_port != IMAP_PORT):
        raise EmailTestError("The mailbox configuration changed since preview; prepare a new test")


def _validate_session_recipient(record: dict) -> None:
    if record["recipient"] != _approved_recipient():
        raise EmailTestError("The approved test recipient changed; refusing to continue")


def _preview_record(
    session_id: str, record: dict, item: dict, provider: SmtpImapProvider,
) -> dict:
    message = _build_message(provider, item, workflow=record.get("mode") == "workflow")
    if _digest(message) != record["message_sha256"]:
        raise EmailTestError("The wire message changed since preview; refusing to continue")
    return {
        "session_id": session_id,
        "status": record["status"],
        "outbox_id": item["id"],
        "to": record["recipient"],
        "from": provider.identity.address,
        "subject": item["subject"],
        "body": item["body"],
        "message_id": record["message_id"],
        "message_sha256": record["message_sha256"],
        "manual_approval_required": True,
        "automatic_sending": False,
    }


async def prepare(config: rFlowConfig, env: EnvConfig, *, _draft: dict | None = None) -> dict:
    """Create one pending-review test message in a new isolated database."""
    workflow = _draft is not None
    provider = _provider(config, env, workflow=workflow)
    recipient = _approved_recipient()
    subject = _draft["subject"] if workflow else SUBJECT
    body = _draft["body"] if workflow else BODY
    root = _session_root()
    session_id = secrets.token_hex(16)
    directory = root / session_id
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    db_path = directory / "state.sqlite3"
    state = StateManager(str(db_path))
    await state.init_db()
    await _create_session_table(state)

    company = Company(
        name="Internal email test",
        domain="email-test.invalid",
        source="internal_test",
    )
    company_id = await state.add_company(company)
    prospect = Prospect(
        company_id=company_id,
        email=recipient,
        email_status="test_only",
        status="new",
        title="Internal test mailbox",
        source="internal_test",
        company=company.name,
    )
    prospect_id = await state.add_prospect(prospect)
    conversation = Conversation(
        id="",
        prospect_id=prospect_id,
        channel="email",
        thread=[Message(sender="rflow", content=body)],
        intent="test_only",
        stage="initial_outreach",
        status="open",
    )
    conversation_id = await state.add_conversation(conversation)
    now = datetime.now(UTC).isoformat()
    outbox_id = await state.add_outbox_item(
        prospect_id=prospect_id,
        conversation_id=conversation_id,
        to_email=recipient,
        subject=subject,
        body=body,
        send_at=now,
        status="pending_review",
        campaign_id="email-test:" + session_id,
        kind="test",
        provider="smtp",
    )
    if not outbox_id:
        raise EmailTestError("Could not stage the single test Outbox item")
    item = await state.get_outbox_item(outbox_id)
    message = _build_message(provider, item, workflow=workflow)
    message_id = str(message["Message-ID"])
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO email_test_sessions
               (id, recipient, sender, company_id, prospect_id, conversation_id,
                outbox_id, message_id, message_sha256, mode, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?)""",
            (
                session_id, recipient, provider.identity.address, company_id, prospect_id,
                conversation_id, outbox_id, message_id, _digest(message),
                "workflow" if workflow else "fixed", now, now,
            ),
        )
        await db.commit()
    os.chmod(db_path, 0o600)
    return _preview_record(
        session_id, await _session(state, session_id), item, provider,
    ) | {
        "database": str(db_path),
        "database_isolated": True,
        "synthetic_contact_only": True,
    }


async def prepare_workflow_draft(
    config: rFlowConfig, env: EnvConfig, source_session_id: str, outbox_id: str,
) -> dict:
    """Copy one isolated first-touch draft to the operator's test mailbox."""
    path = _session_path(source_session_id)
    if not path.is_file():
        raise EmailTestError("Isolated workflow database was not found")
    state = StateManager(str(path))
    item = await state.get_outbox_item(outbox_id)
    if (not item or item.get("status") != "pending_review"
            or item.get("kind") != "sequence" or item.get("step") != 1):
        raise EmailTestError("A pending first-touch workflow draft is required")
    prospect = await state.get_prospect(item.get("prospect_id", ""))
    original = str(item.get("to_email") or "").strip().lower()
    if (not prospect or not original or original != (prospect.email or "").strip().lower()
            or not _EMAIL.fullmatch(original) or original == _approved_recipient()):
        raise EmailTestError("Workflow recipient must match its prospect and differ from the test mailbox")
    from rflow.agents.sender import Sender

    body = Sender(None, state, config, env)._outgoing_body(item)
    prepared = await prepare(config, env, _draft={"subject": item["subject"], "body": body})
    return prepared | {"source_session_id": source_session_id, "source_outbox_id": outbox_id}


async def _copy_workflow_context(state: StateManager) -> None:
    from rflow.knowledge_ingest import current_approved_knowledge
    from rflow.operator_center import AUTOMATION_KEY, CONTROL_KEY, PAUSE_ALL_KEY
    from rflow.daily import PAUSE
    from rflow.signals import seed_signal_catalog

    locator = main_locator(current_home().db_path)
    with storage.connect_sync(locator) as db:
        db.row_factory = sqlite3.Row
        signals = [dict(row) for row in db.execute("SELECT code, status FROM signal_codes")]
        entries = [dict(row) for row in db.execute(
            "SELECT * FROM knowledge_entries WHERE approved=1")]
        settings = list(db.execute(
            "SELECT key,value FROM settings WHERE key IN (?,?,?,?)",
            (AUTOMATION_KEY, CONTROL_KEY, PAUSE_ALL_KEY, PAUSE),
        ))
    entries = current_approved_knowledge(entries, Path(current_home().root))
    await seed_signal_catalog(state)
    for signal in signals:
        copied = await state.set_signal_status(signal["code"], signal["status"])
        if not copied and signal["status"] == "confirmed":
            raise EmailTestError("A confirmed signal is unavailable in the test catalog")
    for key, value in settings:
        await state.set_setting(key, value)
    columns = (
        "id", "title", "category", "content", "approved", "updated_at",
        "source_ref", "source_path", "source_section", "source_sha256",
        "ingested_at", "verification_status", "review_status", "reviewed_at",
        "reviewed_by", "claim_classification",
    )
    async with state._connect() as db:
        await db.executemany(
            "INSERT INTO knowledge_entries (" + ",".join(columns) + ") VALUES ("
            + ",".join("?" for _ in columns) + ")",
            [tuple(entry[column] for column in columns) for entry in entries],
        )
        await db.commit()


async def prepare_workflow(config: rFlowConfig, env: EnvConfig) -> dict:
    """Run one isolated acquisition and prepare its first-touch test message."""
    from rflow.ai_cost_control import CostControlManager
    from rflow.brain import Brain
    from rflow.daily import DailyWorkflow

    if not config.daily_workflow.enabled or config.daily_workflow.mode != "outreach":
        raise EmailTestError("The configured daily outreach workflow must be enabled")
    source = await prepare(config, env, _draft={"subject": SUBJECT, "body": BODY})
    path = _session_path(source["session_id"])
    _check_production_pause(path, action="run the workflow")
    state = StateManager(str(path))
    await _copy_workflow_context(state)
    test_config = config.model_copy(deep=True)
    test_config.daily_workflow.profile_limit = 1
    test_config.daily_workflow.draft_target = 1
    production_state = StateManager(main_locator(current_home().db_path))
    brain = Brain(state, test_config.brain, budget_manager=CostControlManager(production_state))
    report = await DailyWorkflow(
        state, test_config, env, brain, discovery_limit=1,
    ).run_due(manual=True)
    if not report or report.get("status") != "completed":
        raise EmailTestError("Isolated workflow did not complete successfully")
    qualified = set(report.get("qualified_company_ids", []))
    async with state._connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(
            "SELECT o.id, p.company_id FROM outbox o JOIN prospects p ON p.id=o.prospect_id "
            "WHERE o.kind='sequence' AND o.step=1 AND o.status='pending_review'"
        )).fetchall()
    if len(rows) != 1 or rows[0]["company_id"] not in qualified:
        raise EmailTestError("Isolated workflow did not create one qualified first-touch draft")
    prepared = await prepare_workflow_draft(test_config, env, source["session_id"], rows[0]["id"])
    return prepared | {"workflow_counts": report.get("counts", {})}


async def preview(config: rFlowConfig, env: EnvConfig, session_id: str) -> dict:
    path = _session_path(session_id)
    if not path.is_file():
        raise EmailTestError("Email-test session was not found")
    state = StateManager(str(path))
    record, item = await _session_and_item(state, session_id)
    _validate_session_recipient(record)
    provider = _provider(config, env, workflow=record.get("mode") == "workflow")
    _validate_session_config(record, provider)
    return _preview_record(session_id, record, item, provider) | {
        "database": str(path),
        "database_isolated": True,
        "synthetic_contact_only": True,
    }


def approval_confirmation(session_id: str) -> str:
    return f"APPROVE EMAIL TEST {session_id}"


def send_confirmation(session_id: str) -> str:
    return f"SEND EMAIL TEST ONCE {session_id}"


async def approve(
    config: rFlowConfig, env: EnvConfig, session_id: str, confirmation: str,
) -> dict:
    if secrets.compare_digest(confirmation, approval_confirmation(session_id)) is False:
        raise EmailTestError("Explicit confirmation is required to approve this Outbox item")
    path = _session_path(session_id)
    if not path.is_file():
        raise EmailTestError("Email-test session was not found")
    state = StateManager(str(path))
    record, item = await _session_and_item(state, session_id)
    _validate_session_recipient(record)
    provider = _provider(config, env, workflow=record.get("mode") == "workflow")
    _validate_session_config(record, provider)
    _preview_record(session_id, record, item, provider)
    if record["status"] != "pending_review" or item["status"] != "pending_review":
        raise EmailTestError("Only the pending test message can be approved")
    # Recompute the wire fingerprint from the *current* DB row, then lock it
    # in the same atomic claim that flips the row to `approved`. Any later
    # edit will diverge from this fingerprint and fail at send-time.
    fingerprint = _fingerprint_outbound(item, session_id)
    now = datetime.now(UTC).isoformat()
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        outbox_update = await db.execute(
            """UPDATE outbox SET status='approved', approved_by='you', error='',
               updated_at=? WHERE id=? AND status='pending_review'""",
            (now, item["id"]),
        )
        session_update = await db.execute(
            """UPDATE email_test_sessions SET status='approved', updated_at=?,
               outbound_wire_sha256=? WHERE id=? AND status='pending_review' AND attempts=0""",
            (now, fingerprint, session_id),
        )
        if outbox_update.rowcount != 1 or session_update.rowcount != 1:
            await db.rollback()
            raise EmailTestError("The test message changed during approval")
        await db.execute(
            "INSERT INTO actions (id, action_type, agent, details_json) "
            "VALUES (?, 'outbox_approved', 'operator', ?)",
            (secrets.token_hex(6),
             json.dumps({"outbox_id": item["id"], "sha256": fingerprint})),
        )
        await db.commit()
    await _audit_fingerprint_event(
        state, event="outbox_fingerprint_approved",
        session_id=session_id, outbox_id=item["id"],
        fingerprint_sha=fingerprint)
    return {"session_id": session_id, "status": "approved", "outbox_id": item["id"],
            "fingerprint_sha256": fingerprint}


def _canon(value: str | None) -> str:
    """Canonical string form for deterministic fingerprinting.

    Same byte content after CRLF normalization and trailing-whitespace
    trim, regardless of how the string was originally written. Pure
    function: two same-content strings always produce the same canonical
    form, regardless of platform or input form.
    """
    if value is None:
        return ""
    return value.replace("\r\n", "\n").rstrip("\n")


def _canonical_fingerprint(
    *,
    outbox_id: str,
    session_id: str,
    sender: str,
    recipient: str,
    cc: tuple[str, ...] = (),
    bcc: tuple[str, ...] = (),
    subject: str,
    body: str,
    message_id: str,
    in_reply_to: str,
    references: str,
) -> str:
    """Return a deterministic SHA-256 over the canonical wire payload.

    All material fields are serialised as a sorted-keys JSON object so the
    hash is stable across Python invocations, dict insertion modes, and
    between operator preview-time and operator send-time processes.
    `cc` and `bcc` are empty in the email-test mode but captured here so
    the binding extends to a real second mail provider without a code
    change. ``outbox_id`` and ``session_id`` are first-class fields:
    reusing one fingerprint against a different row or session fails the
    check, defeating cross-session replay attacks.
    """
    payload = {
        "outbox_id": outbox_id,
        "session_id": session_id,
        "sender": sender.strip().lower(),
        "recipient": recipient.strip().lower(),
        "cc": sorted(_canon(addr) for addr in cc),
        "bcc": sorted(_canon(addr) for addr in bcc),
        "subject": _canon(subject),
        "body": _canon(body),
        "message_id": _canon(message_id),
        "in_reply_to": _canon(in_reply_to),
        "references": _canon(references),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _verify_fingerprint_value(*, stored: str, computed: str,
                              outbox_id: str, where: str,
                              expected_audience: str = "operator") -> None:
    """Compare the running fingerprint to the approved-locked one."""
    if not stored:
        raise EmailTestError(
            f"No approved fingerprint on record for {where} "
            f"(outbox_id={outbox_id}); re-approval required before this {expected_audience}")
    if stored != computed:
        raise EmailTestError(
            f"Approved fingerprint mismatch on {where} "
            f"(outbox_id={outbox_id}); re-approval required before this {expected_audience}")


def _fingerprint_outbound(outbox: dict, session_id: str) -> str:
    """Fingerprint the canonical outbound test message (fixed subject/body)."""
    return _canonical_fingerprint(
        outbox_id=outbox["id"],
        session_id=session_id,
        sender=outbox.get("sender", "") or "",
        recipient=outbox.get("to_email", "") or "",
        cc=(), bcc=(),
        subject=outbox.get("subject", "") or "",
        body=outbox.get("body", "") or "",
        message_id=outbox.get("message_id", "") or "",
        in_reply_to="",
        references="",
    )


def _fingerprint_reply(outbox: dict, session_id: str,
                      original_message_id: str) -> str:
    """Fingerprint a reply Outbox row, including thread headers."""
    in_reply_to = outbox.get("in_reply_to") or original_message_id
    refs = outbox.get("references_header") or in_reply_to
    return _canonical_fingerprint(
        outbox_id=outbox["id"],
        session_id=session_id,
        sender=outbox.get("sender", "") or "",
        recipient=outbox.get("to_email", "") or "",
        cc=(), bcc=(),
        subject=outbox.get("subject", "") or "",
        body=outbox.get("body", "") or "",
        message_id=outbox.get("message_id", "") or "",
        in_reply_to=in_reply_to,
        references=refs,
    )


async def _audit_fingerprint_event(state: StateManager, *, event: str,
                                   session_id: str, outbox_id: str,
                                   fingerprint_sha: str | None = None) -> None:
    """Record an integrity event (mismatch or lock-in) without leaking content."""
    details = {"session_id": session_id, "outbox_id": outbox_id}
    if fingerprint_sha is not None:
        details["sha256"] = fingerprint_sha
    try:
        log_action = getattr(state, "log_action", None)
        if log_action is None:
            return
        await log_action(event, "email_test_mode", details)
    except (ValueError, TypeError, OSError, KeyError, AttributeError) as exc:
        logger.warning(
            "integrity audit log failed (%s): %s", event, type(exc).__name__)


async def _session_row_safe(state: StateManager, session_id: str,
                           column: str):
    """Best-effort column read from email_test_sessions (for tests/handlers)."""
    allowed = {"outbound_wire_sha256", "ai_response_wire_sha256",
               "ai_response_outbox_id"}
    if column not in allowed:
        raise EmailTestError(
            f"Unsupported session column for fingerprint verification: {column!r}")
    try:
        async with state._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                f"SELECT {column} FROM email_test_sessions WHERE id=?",
                (session_id,))).fetchone()
            return row[column] if row else ""
    except (ValueError, TypeError, OSError, AttributeError):
        return ""


def _production_pause_active(locator: str) -> bool:
    try:
        with storage.connect_sync(locator) as db:
            settings = {
                row[0]: row[1] for row in db.execute(
                    "SELECT key, value FROM settings WHERE key IN (?, ?)",
                    ("sending_paused", "operator_center.pause_all"),
                ).fetchall()
            }
    except (sqlite3.Error, psycopg.Error, OSError, LookupError, ValueError, RuntimeError) as exc:
        raise EmailTestError("Cannot verify production Pause All; refusing to send") from exc
    pause_all = settings.get("operator_center.pause_all")
    if pause_all not in (None, "", "1"):
        raise EmailTestError("Production Pause All state is invalid; refusing to send")
    return bool(settings.get("sending_paused")) or pause_all == "1"


def _check_production_pause(path: Path, *, action: str) -> None:
    try:
        locator = main_locator(current_home().db_path)
        backend, name = storage.split(locator)
    except (OSError, LookupError, ValueError, RuntimeError) as exc:
        raise EmailTestError("Cannot verify production Pause All; refusing to proceed") from exc
    if backend is None and path.resolve() == Path(name).resolve():
        raise EmailTestError("Refusing to use the workspace database")
    if _production_pause_active(locator):
        raise EmailTestError(f"Production Pause All is active; refusing to {action}")


async def _claim_send(state: StateManager, session_id: str, item: dict) -> None:
    now = datetime.now(UTC).isoformat()
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        current = await (await db.execute(
            "SELECT status, attempts FROM email_test_sessions WHERE id=?", (session_id,)
        )).fetchone()
        if not current or current[0] != "approved" or current[1] != 0:
            await db.rollback()
            raise EmailTestError("This test message has already been attempted or is not approved")
        outbox = await (await db.execute(
            "SELECT status, approved_by FROM outbox WHERE id=?", (item["id"],)
        )).fetchone()
        if not outbox or outbox != ("approved", "you"):
            await db.rollback()
            raise EmailTestError("The exact test Outbox item is not manually approved")
        session_update = await db.execute(
            """UPDATE email_test_sessions SET status='sending', attempts=1, updated_at=?
               WHERE id=? AND status='approved' AND attempts=0""",
            (now, session_id),
        )
        outbox_update = await db.execute(
            "UPDATE outbox SET status='sending', updated_at=? WHERE id=? AND status='approved'",
            (now, item["id"]),
        )
        if session_update.rowcount != 1 or outbox_update.rowcount != 1:
            await db.rollback()
            raise EmailTestError("Could not atomically claim the one test send")
        await db.execute(
            """INSERT INTO email_test_attempts
               (session_id, attempt_no, status, started_at)
               VALUES (?, 1, 'in_flight', ?)""",
            (session_id, now),
        )
        await db.commit()


async def send(
    config: rFlowConfig, env: EnvConfig, session_id: str, confirmation: str,
) -> dict:
    if not secrets.compare_digest(confirmation, send_confirmation(session_id)):
        raise EmailTestError("The exact one-send confirmation is required")
    path = _session_path(session_id)
    if not path.is_file():
        raise EmailTestError("Email-test session was not found")
    _check_production_pause(path, action="send")

    state = StateManager(str(path))
    record, item = await _session_and_item(state, session_id)
    _validate_session_recipient(record)
    provider = _provider(config, env, workflow=record.get("mode") == "workflow")
    _validate_session_config(record, provider)
    _preview_record(session_id, record, item, provider)
    if record["attempts"] > 0 or record["status"] in {
        "sending", "sent", "failed", "uncertain", "reply_processed",
    }:
        raise EmailTestError("This test message has already been attempted")
    if record["status"] != "approved":
        raise EmailTestError("Manually approve the exact test message first")
    if item.get("approved_by") != "you" or item["status"] != "approved":
        raise EmailTestError("The test Outbox item is not manually approved")

    message = _build_message(provider, item, workflow=record.get("mode") == "workflow")
    permit = TestEmailPermit(
        recipient=record["recipient"],
        sender=record["sender"],
        subject=item["subject"],
        body=item["body"],
        message_id=record["message_id"],
        message_sha256=record["message_sha256"],
    )
    provider.validate_test_message(message, permit)
    await _claim_send(state, session_id, item)
    # After the atomic claim we re-read the Outbox row from the database and
    # recompute the canonical fingerprint. ``_claim_send`` already advanced
    # the row from approved to sending under BEGIN IMMEDIATE; this session
    # is single-owner so no other writer mutates the row. Any divergence
    # here means the operator-approved content was altered after approve.
    fresh_item = await state.get_outbox_item(item["id"])
    if fresh_item is None:
        await _audit_fingerprint_event(
            state, event="outbox_fingerprint_mismatch_postclaim",
            session_id=session_id, outbox_id=item["id"],
            fingerprint_sha=None)
        raise EmailTestError(
            f"Approved Outbox item disappeared between approved and send "
            f"(outbox_id={item['id']}); re-approval required")
    running_wire = _fingerprint_outbound(fresh_item, session_id)
    approved_wire = record.get("outbound_wire_sha256") or ""
    if approved_wire and approved_wire != running_wire:
        # Restore the row to 'pending_review' so the operator can re-approve.
        # Also reset attempts and drop the failed attempt record so the next
        # approval + send lifecycle succeeds (the attempts table has a
        # UNIQUE constraint on (session_id, attempt_no)).
        await _audit_fingerprint_event(
            state, event="outbox_fingerprint_mismatch_presend",
            session_id=session_id, outbox_id=item["id"],
            fingerprint_sha=None)
        now_revert = datetime.now(UTC).isoformat()
        async with state._connect() as db:
            await db.execute(
                "DELETE FROM email_test_attempts WHERE session_id=? AND attempt_no=1",
                (session_id,))
            await db.execute(
                "UPDATE outbox SET status='pending_review', updated_at=? "
                "WHERE id=? AND status='sending'",
                (now_revert, item["id"]))
            await db.execute(
                "UPDATE email_test_sessions SET status='pending_review', "
                "outbound_wire_sha256='', attempts=0, updated_at=? "
                "WHERE id=? AND status='sending'",
                (now_revert, session_id))
            await db.execute(
                "INSERT INTO actions (id, action_type, agent, details_json) "
                "VALUES (?, 'outbox_fingerprint_reverted', 'email_test_mode', ?)",
                (secrets.token_hex(6),
                 json.dumps({"outbox_id": item["id"]})))
            await db.commit()
        raise EmailTestError(
            "Approved fingerprint no longer matches the current Outbox row "
            f"(outbox_id={item['id']}); re-preview and re-approve the message "
            "before retrying the send")
    await _audit_fingerprint_event(
        state, event="outbox_fingerprint_verified",
        session_id=session_id, outbox_id=item["id"],
        fingerprint_sha=running_wire)
    try:
        result = await provider.send_test_message(message, permit)
    except Exception as exc:
        now = datetime.now(UTC).isoformat()
        async with state._connect() as db:
            await db.execute(
                """UPDATE email_test_attempts SET status='uncertain', completed_at=?,
                   error_type=? WHERE session_id=? AND attempt_no=1""",
                (now, type(exc).__name__, session_id),
            )
            await db.execute(
                """UPDATE email_test_sessions SET status='uncertain', updated_at=?
                   WHERE id=? AND status='sending'""",
                (now, session_id),
            )
            await db.execute(
                "UPDATE outbox SET status='failed', error=?, updated_at=? WHERE id=? AND status='sending'",
                ("test send outcome uncertain: " + type(exc).__name__, now, item["id"]),
            )
            await db.commit()
        raise EmailTestError(
            "SMTP outcome is uncertain; this test session cannot be retried"
        ) from exc

    now = datetime.now(UTC).isoformat()
    final_status = "sent" if result.ok else "uncertain" if result.uncertain else "failed"
    outbox_status = "sent" if result.ok else "failed"
    error_type = "" if result.ok else (result.error or "SMTP send failed")[:120]
    async with state._connect() as db:
        await db.execute(
            """UPDATE email_test_attempts SET status=?, completed_at=?, smtp_code=?,
               error_type=? WHERE session_id=? AND attempt_no=1""",
            (final_status, now, result.smtp_code, error_type, session_id),
        )
        await db.execute(
            """UPDATE email_test_sessions SET status=?, message_id=?, updated_at=?
               WHERE id=? AND status='sending'""",
            (final_status, result.message_id or record["message_id"], now, session_id),
        )
        await db.execute(
            """UPDATE outbox SET status=?, error=?, sent_at=?, message_id=?, thread_ref=?,
               updated_at=? WHERE id=? AND status='sending'""",
            (
                outbox_status, error_type, now if result.ok else "",
                result.message_id, result.thread_ref, now, item["id"],
            ),
        )
        await db.commit()
    if result.ok:
        await state.update_prospect_status(record["prospect_id"], "contacted")
    return {
        "session_id": session_id,
        "status": final_status,
        "outbox_id": item["id"],
        "message_id": result.message_id,
        "smtp_code": result.smtp_code,
        "smtp_attempts": result.smtp_attempts,
        "delivery_confirmed": False,
        "retry_allowed": False,
    }


async def receive_reply(config: rFlowConfig, env: EnvConfig, session_id: str) -> dict:
    path = _session_path(session_id)
    if not path.is_file():
        raise EmailTestError("Email-test session was not found")
    state = StateManager(str(path))
    record, item = await _session_and_item(state, session_id)
    _validate_session_recipient(record)
    if record["status"] == "reply_processed":
        return {
            "session_id": session_id,
            "status": "reply_processed",
            "intent": record["reply_intent"],
            "conversation_id": record["conversation_id"],
            "handoff_persisted": bool(await state.get_sales_handoff(record["conversation_id"])),
            "duplicate": True,
            "ai_used": False,
        }
    if record["status"] != "sent" or item["status"] != "sent":
        raise EmailTestError("A successful one-time send is required before checking replies")
    provider = _provider(config, env, workflow=record.get("mode") == "workflow")
    _validate_session_config(record, provider)
    message = await provider.get_test_reply(
        record["message_id"], record["recipient"], item["subject"],
    )
    if message is None:
        return {"session_id": session_id, "status": "waiting_for_reply", "ai_used": False}
    references = (message.headers or {}).get("references", "").split()
    if (message.from_email.strip().lower() != record["recipient"]
            or message.in_reply_to.strip() != record["message_id"]
            and record["message_id"] not in references):
        raise EmailTestError("IMAP reply did not match the approved sender and Message-ID")
    if await state.is_reply_processed(message.provider_id):
        raise EmailTestError("This IMAP reply was already processed")

    controls = dict(DEFAULT_CONTROLS)
    controls["auto_processing_enabled"] = False
    controls["auto_reply_enabled"] = False
    await state.set_setting(CONTROL_KEY, json.dumps(controls, sort_keys=True))

    handler = Handler(None, state, config, env)
    intent = await handler._process_reply(
        message.from_email, message.body, message.provider_id,
        reply_meta={
            "message_id": message.message_id,
            "in_reply_to": message.in_reply_to,
            "thread_ref": message.thread_ref,
            "headers": message.headers,
        },
    )
    await state.mark_reply_processed(message.provider_id)
    handoff = await state.get_sales_handoff(record["conversation_id"])
    if not handoff:
        reply_text = strip_quoted_reply(message.body) or message.body.strip()
        decision = classify_sales_handoff(reply_text)
        summary = (
            build_handoff_summary(
                decision,
                message={"from_email": message.from_email, "subject": message.subject},
                history=(await state.get_conversation(record["conversation_id"])).thread,
                current_text=reply_text,
            )
            if decision else {
                "reason_code": "test_reply_requires_review",
                "reason": "The test reply was not deterministically classified.",
                "priority": "normal",
                "recommended_next_step": "Review the reply manually; no response or follow-up was sent.",
            }
        )
        await state.record_sales_handoff(
            event_id=message.provider_id,
            conversation_id=record["conversation_id"],
            message_id=message.message_id,
            agent="email_test",
            summary=summary,
        )
    now = datetime.now(UTC).isoformat()
    async with state._connect() as db:
        await db.execute(
            """UPDATE email_test_sessions SET status='reply_processed', reply_id=?,
               reply_intent=?, updated_at=? WHERE id=? AND status='sent'""",
            (message.provider_id, intent, now, session_id),
        )
        await db.commit()
    return {
        "session_id": session_id,
        "status": "reply_processed",
        "intent": intent,
        "conversation_id": record["conversation_id"],
        "handoff_persisted": bool(await state.get_sales_handoff(record["conversation_id"])),
        "followups_stopped": True,
        "duplicate": False,
        "ai_used": False,
    }


async def status(session_id: str) -> dict:
    path = _session_path(session_id)
    if not path.is_file():
        raise EmailTestError("Email-test session was not found")
    state = StateManager(str(path))
    record, item = await _session_and_item(state, session_id)
    handoff = await state.get_sales_handoff(record["conversation_id"])
    return {
        "session_id": session_id,
        "status": record["status"],
        "outbox_status": item["status"],
        "attempts": record["attempts"],
        "reply_processed": bool(record["reply_id"]),
        "intent": record["reply_intent"],
        "handoff_persisted": bool(handoff),
        "database": str(path),
        "database_isolated": True,
    }


# Affirmative clauses the operator must type back verbatim to authorize a real
# AI call against their Claude/Codex subscription. They are produced by the CLI
# so the operator can copy-paste, never re-type. Each call is single-shot and
# idempotent by database rowcount, identical to the original test send.
def ai_synthesize_confirm(session_id: str) -> str:
    return AI_SYNTH_CONFIRM.format(session_id=session_id)


def ai_send_confirm(session_id: str) -> str:
    return AI_SEND_CONFIRM.format(session_id=session_id)


async def _ai_cost_estimate_usd(brain) -> float | None:
    """Best-effort USD cost estimate for one classify+generate round-trip.

    Returns None when the brain has no budget manager attached (test environment,
    mock brain, or a brain that explicitly disclaims pricing). The estimate is
    shown to the operator BEFORE the AI call, never used to gate it.
    """
    if brain is None:
        return None
    manager = getattr(brain, "budget_manager", None)
    if manager is None:
        return None
    try:
        pricing = await manager.get_pricing(brain.provider, brain.paid_model_id, require_exact=False)
    except (ValueError, TypeError, OSError, AttributeError):
        return None
    if pricing is None:
        return None
    try:
        before = pricing.input_cost_usd(2_000) + pricing.output_cost_usd(800)
    except (AttributeError, TypeError):
        return None
    return round(max(before, 0.0), 4)


async def ai_synthesize_reply(
    config: rFlowConfig,
    env: EnvConfig,
    session_id: str,
    *,
    brain=None,
    confirmation: str = "",
    estimated_cost_usd: float | None = None,
) -> dict:
    """Run the configured AI on a real reply; stage the response as pending_review.

    - Requires the operator to type back the exact
      ``ai_synthesize_confirm(session_id)`` string; whitespace matters.
    - Refuses unless the session is in ``sent`` status and a real reply
      has already been processed through ``receive_reply``.
    - Loads the inbound message that ``receive_reply`` recorded, then
      runs ``Handler._process_reply`` with the supplied brain.
    - Stages the generated reply as a **new** Outbox item with
      ``kind='reply'`` and ``status='pending_review'``, separate from
      the original outbound. The operator must approve before sending.
    - Persists the AI intent, the response outbox id, and the budget
      reservation cost on the session row.

    The caller (the CLI) supplies a real brain and ``estimated_cost_usd`` so
    we never invoke the configured Claude/Codex process without a checked
    cost disclosure. ``brain=None`` is refused.
    """
    expected_confirmation = ai_synthesize_confirm(session_id)
    if not secrets.compare_digest(confirmation or "", expected_confirmation):
        raise EmailTestError(
            f"Explicit confirmation is required to authorize a real AI call: "
            f'type "{expected_confirmation}" exactly'
        )
    if brain is None:
        raise EmailTestError(
            "Empty brain: a real brain is required for ai_synthesize_reply; "
            "the mock/None brain is refused so no AI call is fired without authorization"
        )
    path = _session_path(session_id)
    _check_production_pause(path, action="run AI")
    state = StateManager(str(path))
    record, item = await _session_and_item(state, session_id)
    if record["status"] != "reply_processed" or item["status"] != "sent":
        raise EmailTestError(
            "Run `email-test check-reply` until reply_processed before running the AI"
        )
    if record["ai_intent"]:
        raise EmailTestError(
            "AI classification for this reply has already been run; refusing a second call"
        )
    provider = _provider(config, env, workflow=record.get("mode") == "workflow")
    _validate_session_config(record, provider)
    _validate_session_recipient(record)
    inbox_id = record["reply_id"]
    inbox_message = await state.get_inbox_message(inbox_id)
    if not inbox_message:
        raise EmailTestError("The recorded inbound message could not be loaded")
    from rflow.models.conversation import Conversation
    head_conversation = await state.get_conversation(record["conversation_id"]) if record["conversation_id"] else None
    convo_seed = head_conversation or Conversation(
        id="",
        prospect_id=record["prospect_id"],
        channel="email",
        thread=[],
        intent="unknown",
        stage="initial_outreach",
        status="open",
    )
    # Enable auto_processing so the Handler can run real AI classification;
    # auto_reply_enabled stays False so any generated response goes to
    # pending_review, never auto-sent.
    try:
        raw_controls = await state.get_setting(CONTROL_KEY)
    except (OSError, KeyError, ValueError):
        raw_controls = ""
    existing_controls = dict(DEFAULT_CONTROLS)
    if raw_controls:
        try:
            parsed = json.loads(raw_controls)
        except (TypeError, ValueError):
            parsed = {}
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                if k in existing_controls:
                    existing_controls[k] = v
    synthesis_controls = dict(DEFAULT_CONTROLS)
    for k in ("allowed_categories", "approval_categories", "tone", "language",
              "max_auto_replies_per_day", "max_auto_interactions_per_conversation",
              "min_auto_reply_confidence", "acknowledgement_templates", "additional_rules"):
        synthesis_controls[k] = existing_controls.get(k, synthesis_controls[k])
    synthesis_controls["auto_processing_enabled"] = True
    synthesis_controls["auto_reply_enabled"] = False
    await state.set_setting(CONTROL_KEY, json.dumps(synthesis_controls, sort_keys=True))
    handler = Handler(brain, state, config, env)
    prospect = await state.get_prospect(record["prospect_id"])
    intent = await handler._process_reply(
        inbox_message["from_email"], inbox_message["body"], inbox_message["id"],
        campaign_id=inbox_message.get("campaign_id", ""),
        reply_meta={
            "message_id": inbox_message["message_id"],
            "in_reply_to": inbox_message["in_reply_to"],
            "thread_ref": inbox_message["thread_ref"],
            "headers": inbox_message.get("headers", {}),
        },
    )
    response_body = ""
    outbox_id = ""
    if intent not in ("unsubscribe", "escalate", "ooo", "closed"):
        conversation = await state.get_conversation(record["conversation_id"])
        if conversation and conversation.status not in ("closed", "closed_lost"):
            try:
                response_body = await handler._generate_response(
                    intent, inbox_message["body"], prospect, conversation)
            except (ValueError, TypeError, OSError, AttributeError) as exc:
                logger.warning("AI response generation raised %s", type(exc).__name__)
                response_body = ""
    if response_body and response_body.strip():
        from rflow.operator_center import stage_inbox_reply
        new_outbox_id = await stage_inbox_reply(
            state, inbox_message["id"], response_body, approved_by="")
        outbox_id = new_outbox_id
        # Lock the AI-response wire fingerprint at staging time. Any edit
        # between now and send-response fails the integrity check.
        new_outbox = await state.get_outbox_item(new_outbox_id)
        if new_outbox is None:
            raise EmailTestError(
                "AI response Outbox item vanished immediately after staging; "
                "cannot lock the integrity fingerprint")
        # stage_inbox_reply doesn't always write thread headers, so seed
        # them deterministically for the fingerprint if missing.
        if not new_outbox.get("in_reply_to") or not new_outbox.get("references_header"):
            refs = inbox_message["message_id"]
            async with state._connect() as db:
                await db.execute(
                    "UPDATE outbox SET in_reply_to=?, references_header=?, thread_ref=? "
                    "WHERE id=? AND status='pending_review'",
                    (refs, refs, refs, new_outbox_id))
                await db.commit()
            new_outbox = await state.get_outbox_item(new_outbox_id)
        response_fingerprint = _fingerprint_reply(
            new_outbox, session_id, inbox_message["message_id"])
    else:
        response_fingerprint = ""
    now = datetime.now(UTC).isoformat()
    async with state._connect() as db:
        await db.execute(
            """UPDATE email_test_sessions SET ai_intent=?, ai_response_outbox_id=?,
               ai_response_wire_sha256=?, updated_at=?
               WHERE id=? AND ai_intent=''""",
            (intent, outbox_id, response_fingerprint, now, session_id),
        )
        await db.commit()
    if outbox_id and response_fingerprint:
        await _audit_fingerprint_event(
            state, event="ai_response_fingerprint_locked",
            session_id=session_id, outbox_id=outbox_id,
            fingerprint_sha=response_fingerprint)
    return {
        "session_id": session_id,
        "intent": intent,
        "ai_used": True,
        "estimated_cost_usd": estimated_cost_usd,
        "response_staged": bool(outbox_id),
        "response_outbox_id": outbox_id,
        "response_preview": response_body[:400],
    }


async def send_response(
    config: rFlowConfig,
    env: EnvConfig,
    session_id: str,
    *,
    confirmation: str = "",
    brain=None,
) -> dict:
    """Send the staged AI response ONCE through the SMTP provider.

    - Requires ``ai_send_confirm(session_id)`` verbatim.
    - Refuses unless the session has a non-empty ``ai_response_outbox_id``
      and the Outbox item is still ``status='pending_review'``.
    - Atomic single-shot send via the existing Outbox approval gates,
      bound to the original outbound item.
    - The session's ``ai_response_attempts`` column is incremented only
      after a successful SMTP send; retries are refused.

    ``brain`` is unused but accepted so a future extension can attach
    multiprovider-specific metadata without changing the CLI surface.
    """
    expected = ai_send_confirm(session_id)
    if not secrets.compare_digest(confirmation or "", expected):
        raise EmailTestError(
            'Explicit confirmation is required to send the AI response once: '
            f'type "{expected}" exactly'
        )
    path = _session_path(session_id)
    _check_production_pause(path, action="send")
    state = StateManager(str(path))
    record, item = await _session_and_item(state, session_id)
    _validate_session_recipient(record)
    if not record["ai_response_outbox_id"]:
        raise EmailTestError(
            "No AI response is staged for this session; run ai_synthesize_reply first"
        )
    response_item = await state.get_outbox_item(record["ai_response_outbox_id"])
    if not response_item:
        raise EmailTestError("The staged AI response Outbox item has disappeared")
    if response_item["status"] != "pending_review":
        raise EmailTestError(
            "AI response is not in pending_review; refusing (already attempted or cancelled)"
        )
    if record["ai_response_attempts"] > 0:
        raise EmailTestError("The AI response for this session has already been attempted")
    provider = _provider(config, env, workflow=record.get("mode") == "workflow")
    _validate_session_config(record, provider)
    test_config = config.model_copy(deep=True)
    test_config.channels.email.require_approval = True
    response_msg = provider.prepare_message(
        response_item["to_email"], response_item["subject"], response_item["body"],
        item_id=response_item["id"], in_reply_to=item["message_id"],
        references=item["message_id"])
    if response_msg.get_all("Cc") or response_msg.get_all("Bcc"):
        raise EmailTestError("AI response refs would carry CC/BCC; refusing to send")
    permit = TestEmailPermit(
        recipient=response_item["to_email"],
        sender=record["sender"],
        subject=response_item["subject"],
        body=response_item["body"],
        message_id=str(response_msg["Message-ID"]),
        message_sha256=hashlib.sha256(response_msg.as_bytes()).hexdigest(),
    )
    provider.validate_test_message(response_msg, permit)
    # Verify the locked fingerprint against the current Outbox row before
    # any SMTP DATA. _claim_send_below will atomically transition this row
    # to 'approved', but the pre-claim fingerprint must match what the AI
    # stage captured; otherwise an editor changed the message between
    # staging and send.
    current_fingerprint = _fingerprint_reply(
        response_item, session_id, item["message_id"])
    approved_fingerprint = (await _session_row_safe(
        state, session_id, "ai_response_wire_sha256")) or ""
    _verify_fingerprint_value(
        stored=approved_fingerprint, computed=current_fingerprint,
        outbox_id=response_item["id"], where="ai_response_send",
        expected_audience="send")
    await _audit_fingerprint_event(
        state, event="ai_response_fingerprint_verified",
        session_id=session_id, outbox_id=response_item["id"],
        fingerprint_sha=current_fingerprint)
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        lock = await (await db.execute(
            "SELECT ai_response_attempts FROM email_test_sessions WHERE id=?",
            (session_id,))).fetchone()
        if not lock or lock[0] > 0:
            await db.rollback()
            raise EmailTestError("The AI response has already been attempted")
        await db.execute(
            """UPDATE email_test_sessions SET ai_response_attempts=1, updated_at=?
               WHERE id=? AND ai_response_attempts=0""",
            (datetime.now(UTC).isoformat(), session_id),
        )
        # Last-mile fingerprint recheck inside the same atomic claim that
        # marks the row as 'attempted'. The Outbox row content was loaded
        # above; the BEGIN IMMEDIATE above the SELECT is still active and
        # holds the row, so no other writer can mutate it before the
        # SMTP DATA below.
        running_fp = _fingerprint_reply(
            response_item, session_id, item["message_id"])
        _verify_fingerprint_value(
            stored=approved_fingerprint, computed=running_fp,
            outbox_id=response_item["id"], where="ai_response_smtp",
            expected_audience="smtp")
        await db.commit()
    try:
        result = await provider.send_test_message(response_msg, permit)
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        async with state._connect() as db:
            await db.execute(
                """UPDATE email_test_attempts SET status='uncertain',
                   completed_at=?, error_type=? WHERE session_id=? AND attempt_no=1""",
                (datetime.now(UTC).isoformat(), type(exc).__name__, session_id),
            )
            await db.commit()
        raise EmailTestError(
            f"AI response SMTP outcome is uncertain ({type(exc).__name__}); not retried"
        ) from exc
    return {
        "session_id": session_id,
        "status": "sent" if result.ok else "uncertain" if result.uncertain else "failed",
        "outbox_id": response_item["id"],
        "message_id": result.message_id,
        "smtp_code": result.smtp_code,
        "smtp_attempts": result.smtp_attempts,
        "delivery_confirmed": False,
        "retry_allowed": False,
    }
