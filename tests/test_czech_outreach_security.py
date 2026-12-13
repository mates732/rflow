"""Security regressions: fictional records, scratch SQLite and mocked transports."""

import asyncio
import json
import multiprocessing
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from rflow import outreach
from rflow.agents.handler import Handler
from rflow.agents.sender import Sender
from rflow.integrations.mail_provider import InboundMessage, MailIdentity
from rflow.integrations.smtp_mail import SmtpImapProvider
from rflow.models.prospect import COMPANY_INBOX_SOURCE, Prospect
from rflow.state import MAYBE_SENT_PREFIX, MIGRATIONS, StateManager
from tests.test_czech_outreach import activate, config, env, seed, state  # noqa: F401


def imap_mock(monkeypatch, count):
    calls = []
    raw = b"From: unknown@clinic.test\r\nSubject: Refusal\r\nMessage-ID: <example@clinic.test>\r\n\r\nSTOP"
    class Connection:
        def __init__(self, *args, **kwargs): pass
        def login(self, *args): pass
        def select(self, *args, **kwargs): return "OK", [b"1"]
        def response(self, *args): return "UIDVALIDITY", [b"10"]
        def uid(self, method, *args):
            calls.append(method)
            if method == "search":
                return "OK", [b" ".join(str(i + 1).encode() for i in range(count))]
            if method == "fetch": return "OK", [(b"header", raw)]
            return "OK", [b""]
        def logout(self): pass
    monkeypatch.setattr("imaplib.IMAP4_SSL", Connection)
    return calls


@pytest.mark.asyncio
async def test_unread_imap_backlog_never_issues_receipt(state, config, env, monkeypatch):
    calls = imap_mock(monkeypatch, 51)
    env.smtp_password = "fictional"
    class Brain:
        def load_skills_for_agent(self, *args): return ""
    handler = Handler(Brain(), state, config, env)
    assert handler.is_native and handler.provider.is_configured()
    assert not await handler.run()
    assert "search" in calls
    assert await state.get_setting("outreach_mailbox_read") == ""
    assert "backlog" in handler.last_read_problem
    assert await state.is_suppressed("unknown@clinic.test")
    imap_mock(monkeypatch, 0)
    assert await handler.run()
    assert await state.get_setting("outreach_mailbox_read")


@pytest.mark.asyncio
async def test_unknown_unsubscribe_persists_before_prospect_exists(state, config, env):
    handler = Handler(None, state, config, env)
    await handler._process_reply("unknown@clinic.test", "Odhlaste mě, neposílejte další zprávy.", "")
    assert await state.is_suppressed("unknown@clinic.test")
    _, prospect, _ = await seed(state, config, "unknown@clinic.test")
    assert any("suppressed" in r for r in await outreach.eligibility_problems(state, config, prospect))


@pytest.mark.asyncio
async def test_unknown_suppression_failure_blocks_ack_and_retries(state, config, env, monkeypatch):
    handler = Handler(None, state, config, env)
    acks = []
    class Provider:
        name = "fake"
        async def get_replies(self):
            return [InboundMessage(provider_id="optout", from_email="unknown@clinic.test", body="Odhlaste me.")]
        async def acknowledge_reply(self, uid): acks.append(uid)
    async def failure(*args): raise sqlite3.OperationalError("fictional write failure")
    monkeypatch.setattr(state, "add_suppression", failure)
    assert not await handler._read_inbox(Provider(), None)
    assert not await state.is_reply_processed("optout") and not acks
    assert await state.get_setting("sending_paused")


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error", [
    ("sent", ""), ("failed", MAYBE_SENT_PREFIX + "uncertain"),
    ("cancelled", "sent_by_hand"),
])
async def test_historical_sends_block_different_prospect_same_company(state, config, status, error):
    cid, prospect, _ = await seed(state, config)
    old = await state.add_prospect(Prospect(
        company_id=cid, company="Example Clinic", email="old@clinic.test",
        title="Public inbox", source=COMPANY_INBOX_SOURCE))
    item = await state.add_outbox_item(
        prospect_id=old, to_email="old@clinic.test", subject="Example", body="Example",
        status="approved", campaign_id="old", step=1, send_at="2000-01-01")
    await state.update_outbox_item(item, status=status, error=error)
    assert await state.outreach_history_exists(cid)
    assert await outreach.eligibility_problems(state, config, prospect)
    assert not await state.reserve_outreach_send({"id": "new"}, cid, "2026-01-01", 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["profile_attempts", "observations"])
async def test_stale_publication_blocks_even_fresh_verified_email(state, config, target):
    cid, prospect, _ = await seed(state, config)
    async with state._connect() as db:
        column = "ended_at" if target == "profile_attempts" else "observed_at"
        await db.execute(f"UPDATE {target} SET {column}='2000-01-01'")
        await db.commit()
    assert await outreach.public_evidence(state, config, cid, prospect.email) == ""
    status = await outreach.email_check_status(state, config, cid, prospect.email)
    assert status["email_unverified"] and not status["public_email_found"]
    assert await outreach.eligibility_problems(state, config, prospect)


@pytest.mark.asyncio
async def test_unreviewed_processor_keeps_contact_unverified_without_disclosure(
        state, config, env, monkeypatch):
    await seed(state, config)
    config.compliance.czech_outreach.processor_reviewed = False
    async def forbidden(*args): raise AssertionError("No external transmission")
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", forbidden)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", forbidden)
    assert await outreach.collect_public_contacts(state, config, env, verify=True) == 1
    prospect = (await state.get_prospects_by_status("new"))[0]
    assert prospect.email_status == "guess" and not prospect.email_verified


@pytest.mark.asyncio
async def test_explicit_processor_review_override_uses_only_configured_verifier(
        state, config, env, monkeypatch):
    await seed(state, config)
    config.compliance.czech_outreach.processor_reviewed = False
    config.compliance.czech_outreach.processor_evidence_ref = ""
    await activate(state, config)
    original_digest = outreach.config_digest(config)
    config.compliance.czech_outreach.require_processor_review = False
    assert outreach.config_digest(config) != original_digest
    assert await outreach.activation_problem(state, config) is not None
    calls = []

    async def mx(domain):
        return "mx.example"

    async def verify(email, key):
        calls.append(email)
        return {"status": "safe"}

    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", mx)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", verify)
    assert await outreach.collect_public_contacts(state, config, env, verify=True) == 1
    assert calls == ["info@clinic.test"]
    prospect = (await state.get_prospects_by_status("new"))[0]
    assert prospect.email_status == "verified" and prospect.email_verified


@pytest.mark.asyncio
async def test_only_explicit_processor_no_fallback_on_inconclusive_result(state, config, env, monkeypatch):
    await seed(state, config)
    env.zerobounce_api_key = "fictional"
    env.hunter_api_key = "fictional"
    seen = []
    async def mx(*args): return "mx.example"
    async def chosen(email, key): seen.append(email); 
    async def forbidden(*args): raise AssertionError("Unapproved processor")
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", mx)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", chosen)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_zerobounce", forbidden)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_hunter", forbidden)
    assert await outreach.collect_public_contacts(state, config, env, verify=True) == 1
    assert seen == ["info@clinic.test"]
    prospect = (await state.get_prospects_by_status("new"))[0]
    assert prospect.email_status == "guess" and not prospect.email_verified


@pytest.mark.asyncio
async def test_database_or_verifier_exception_cannot_elevate_email(state, config, env, monkeypatch):
    cid, prospect, _ = await seed(state, config)
    async def mx(*args): return "mx.example"
    async def failure(*args): raise RuntimeError("fictional verifier failure")
    monkeypatch.setattr("rflow.integrations.email_finder.get_mx_host", mx)
    monkeypatch.setattr("rflow.integrations.email_finder.verify_reoon", failure)
    with pytest.raises(RuntimeError):
        await outreach.collect_public_contacts(state, config, env, verify=True)
    assert not await state.get_contacts_for_company(cid)
    monkeypatch.setattr(state, "get_outreach_authorization", failure)
    with pytest.raises(RuntimeError):
        await outreach.eligibility_problems(state, config, prospect)


@pytest.mark.asyncio
async def test_alternate_sender_and_direct_smtp_block(state, config, env, monkeypatch):
    sent = []
    async def smtp(*args, **kwargs): sent.append(args)
    monkeypatch.setattr("aiosmtplib.send", smtp)
    provider = SmtpImapProvider(config, env, identity=MailIdentity("alternate@sender.example", "Example"))
    assert outreach.sender_problem(provider, config)
    result = await provider.send_email("info@clinic.test", outreach.SUBJECT, "Example")
    assert not result.ok and not sent
    same_address = SmtpImapProvider(config, env,
        identity=MailIdentity(config.persona.email, "Example"))
    assert outreach.sender_problem(same_address, config)


@pytest.mark.asyncio
@pytest.mark.parametrize("omit_postal_address", [False, True])
async def test_smtp_permit_cannot_be_reused(state, config, env, monkeypatch, omit_postal_address):
    from rflow.config import compliance_footer_lines
    if omit_postal_address:
        config.compliance.postal_address = ""
        config.compliance.czech_outreach.allow_missing_postal_address = True
    cid, prospect, _ = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    item_id = await state.add_outbox_item(
        prospect_id=prospect.id, to_email=prospect.email, subject=outreach.SUBJECT,
        body=outreach.draft(config, prospect), status="approved", campaign_id="test", step=1,
        send_at="2000-01-01")
    assert await state.claim_outbox_item(item_id)
    from zoneinfo import ZoneInfo

    from rflow.config import operator_timezone
    day = datetime.now(ZoneInfo(operator_timezone(config))).date().isoformat()
    assert await state.reserve_outreach_send({"id": item_id}, cid, day, 5)
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat()}))
    sent = []
    async def smtp(*args, **kwargs): sent.append(args)
    monkeypatch.setattr("aiosmtplib.send", smtp)
    provider = SmtpImapProvider(config, env)
    body = outreach.draft(config, prospect) + "\n\n" + "\n".join(compliance_footer_lines(config))
    assert config.compliance.opt_out_line in body
    permit = outreach.SendPermit(state, item_id, prospect.id)
    first = await provider.send_email(prospect.email, outreach.SUBJECT, body, outreach_permit=permit)
    second = await provider.send_email(prospect.email, outreach.SUBJECT, body, outreach_permit=permit)
    assert first.ok and not second.ok and len(sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", [
    "suppressed", "revoked", "missing_source", "unverified", "stale_mailbox",
    "postal", "paused", "global_pause", "pause_control_failure",
    "pause_during_retry", "disabled", "database", "limit", "altered", "reply", "alternate",
    "wrong_unsubscribe", "extra_header", "duplicate_unsubscribe",
])
async def test_transport_rechecks_all_gates_after_sender_reservation(state, config, env, monkeypatch, condition):
    from zoneinfo import ZoneInfo

    from rflow.config import compliance_footer_lines, operator_timezone
    cid, prospect, grant = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    item_id = await state.add_outbox_item(
        prospect_id=prospect.id, to_email=prospect.email, subject=outreach.SUBJECT,
        body=outreach.draft(config, prospect), status="approved", campaign_id="test", step=1,
        send_at="2000-01-01")
    assert await state.claim_outbox_item(item_id)
    day = datetime.now(ZoneInfo(operator_timezone(config))).date().isoformat()
    assert await state.reserve_outreach_send({"id": item_id}, cid, day, 5)
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat()}))
    body = outreach.draft(config, prospect) + "\n\n" + "\n".join(compliance_footer_lines(config))
    provider = SmtpImapProvider(config, env)
    headers = ()
    if condition == "suppressed":
        await state.add_suppression("address", prospect.email, "opted_out", "test")
    elif condition == "revoked":
        grant.revoked = True
        await state.store_outreach_authorization(grant)
    elif condition == "missing_source":
        async with state._connect() as db:
            await db.execute("DELETE FROM observations")
            await db.commit()
    elif condition == "unverified":
        await state.store_outreach_email_check(cid, prospect.email, prospect.source_url, True, True, "guess")
    elif condition == "stale_mailbox":
        await state.set_setting("outreach_mailbox_read", "")
    elif condition == "postal": config.compliance.postal_address = ""
    elif condition == "paused": await state.set_setting("sending_paused", "test")
    elif condition == "global_pause":
        from rflow.operator_center import set_global_pause
        await set_global_pause(state, True)
    elif condition == "pause_control_failure":
        async def fail_control(*args, **kwargs):
            raise sqlite3.OperationalError("fictional operator control read failure")
        monkeypatch.setattr("rflow.operator_center.automation_status", fail_control)
    elif condition == "disabled": config.channels.email.enabled = False
    elif condition == "database":
        async def fail(*args): raise sqlite3.OperationalError("fictional read failure")
        monkeypatch.setattr(state, "get_outreach_authorization", fail)
    elif condition == "limit": config.channels.email.max_daily_sends = 0
    elif condition == "altered": body += " Invented assertion."
    elif condition == "reply":
        async with state._connect() as db:
            await db.execute("UPDATE outbox SET kind='reply' WHERE id=?", (item_id,))
            await db.commit()
    elif condition == "alternate":
        provider = SmtpImapProvider(config, env, identity=MailIdentity("other@sender.example", "Example"))
    elif condition == "wrong_unsubscribe":
        headers = [("List-Unsubscribe", "<mailto:other@example.test?subject=odhlasit>")]
    elif condition == "extra_header":
        headers = [("X-Example", "value")]
    elif condition == "duplicate_unsubscribe":
        header = ("List-Unsubscribe", "<mailto:sender@sender.example?subject=odhlasit>")
        headers = [header, header]
    sent = []
    calls = 0
    async def smtp(*args, **kwargs):
        nonlocal calls
        calls += 1
        if condition == "pause_during_retry" and calls == 1:
            from rflow.operator_center import set_global_pause
            await set_global_pause(state, True)
            import aiosmtplib
            raise aiosmtplib.SMTPConnectError("fictional temporary failure")
        sent.append(args)
    monkeypatch.setattr("aiosmtplib.send", smtp)
    if condition == "pause_during_retry":
        async def no_wait(_):
            return None
        monkeypatch.setattr("rflow.integrations.smtp_mail.asyncio.sleep", no_wait)
    permit = outreach.SendPermit(state, item_id, prospect.id)
    if condition in ("database", "pause_control_failure"):
        with pytest.raises(sqlite3.OperationalError):
            await provider.send_email(prospect.email, outreach.SUBJECT, body, outreach_permit=permit)
    else:
        assert not (await provider.send_email(
            prospect.email, outreach.SUBJECT, body, headers=headers, outreach_permit=permit
        )).ok
    assert not sent
    if condition == "pause_during_retry":
        assert calls == 1


@pytest.mark.asyncio
async def test_mismatched_authorization_email_blocks(state, config):
    _, prospect, grant = await seed(state, config)
    grant.email = "other@clinic.test"
    async with state._connect() as db:
        await db.execute("UPDATE outreach_authorizations SET evidence_json=?", (grant.model_dump_json(),))
        await db.commit()
    assert await outreach.authorization_problem(state, config, prospect.company_id, prospect.email)


@pytest.mark.asyncio
async def test_authorization_override_keeps_revocation_suppression_and_address_match(state, config):
    cid, prospect, grant = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    async with state._connect() as db:
        await db.execute("DELETE FROM outreach_authorizations")
        await db.commit()
    old_digest = outreach.config_digest(config)
    config.compliance.czech_outreach.require_recipient_authorization = False
    assert outreach.config_digest(config) != old_digest
    assert await outreach.activation_problem(state, config)
    await activate(state, config)
    item = {
        "prospect_id": prospect.id, "to_email": prospect.email,
        "kind": "sequence", "step": 1, "status": "pending_review",
    }
    assert await outreach.authorization_problem(state, config, cid, prospect.email) is None
    assert (await outreach.authorization_review(state, config, cid, prospect.email))["status"] == "not_required"
    assert await outreach.outbox_approval_problem(state, config, item) is None
    assert not await outreach.eligibility_problems(state, config, prospect, item=item)
    mismatched = dict(item, to_email="other@clinic.test")
    assert await outreach.outbox_approval_problem(state, config, mismatched)
    await state.add_suppression("address", prospect.email, "opted_out", "test")
    assert await outreach.outbox_approval_problem(state, config, item)
    assert any("suppressed" in p for p in await outreach.eligibility_problems(state, config, prospect, item=item))
    grant.revoked = True
    await state.store_outreach_authorization(grant)
    assert "revoked" in await outreach.authorization_problem(state, config, cid, prospect.email)


@pytest.mark.asyncio
async def test_authorization_requires_contact_source_reason_reviewer_and_timezone(state, config):
    _, _, grant = await seed(state, config)
    original = grant.model_dump()
    for field in ("contact_source", "basis_reason", "verified_at", "reviewed_by"):
        evidence = dict(original)
        evidence.pop(field)
        with pytest.raises(ValueError):
            outreach.Authorization.model_validate(evidence)
    evidence = dict(original)
    evidence["verified_at"] = datetime.now()
    with pytest.raises(ValueError, match="timezone"):
        outreach.Authorization.model_validate(evidence)


@pytest.mark.asyncio
async def test_legacy_authorization_without_required_evidence_fails_closed(state, config):
    cid, prospect, grant = await seed(state, config)
    evidence = grant.model_dump()
    evidence.pop("contact_source")
    async with state._connect() as db:
        await db.execute(
            "UPDATE outreach_authorizations SET evidence_json=?",
            (json.dumps(evidence, default=str),),
        )
        await db.commit()
    assert await outreach.authorization_problem(
        state, config, cid, prospect.email) == "Authorization record is invalid"


@pytest.mark.asyncio
async def test_authorization_review_shows_evidence_and_recipient_objection(state, config):
    cid, prospect, grant = await seed(state, config)
    review = await outreach.authorization_review(
        state, config, cid, prospect.email, "https://clinic.test/contact")
    assert review["status"] == "verified"
    assert review["contact_source"] == prospect.source_url
    assert review["contact_type"] == "business"
    assert review["basis_reason"] == "Fictional test evidence"
    assert review["reviewed_by"] == "fictional reviewer"
    assert review["verified_at"] == grant.verified_at.isoformat()

    await state.add_suppression("address", prospect.email, "opted_out", "test")
    blocked = await outreach.authorization_review(
        state, config, cid, prospect.email, "https://clinic.test/contact")
    assert blocked["status"] == "blocked"
    assert blocked["objection"] == "opted_out"
    assert blocked["problems"]


@pytest.mark.asyncio
async def test_dashboard_outbox_context_exposes_permission_status(state, config):
    from rflow import dashboard

    cid, prospect, _ = await seed(state, config)
    items = [{
        "to_email": prospect.email,
        "context": {
            "company_id": cid,
            "contact_source_url": prospect.source_url,
        },
    }]
    result = await dashboard._with_authorization(items, state, config)
    assert result[0]["context"]["authorization"]["status"] == "verified"

    await state.add_suppression("address", prospect.email, "opted_out", "test")
    result = await dashboard._with_authorization(items, state, config)
    assert result[0]["context"]["authorization"]["status"] == "blocked"


@pytest.mark.parametrize("value", ["", None, "2999-01-01", "2000-01-01"])
def test_missing_or_future_or_expired_timestamp_is_not_fresh(value):
    assert not outreach.fresh_timestamp(value)


def legacy_v17(path):
    with sqlite3.connect(path) as db:
        for script in MIGRATIONS[:17]:
            db.executescript(script)
        db.execute("INSERT INTO companies(id,name,domain) VALUES('old','Example','old.test')")
        db.execute("INSERT INTO runs(id,stage,status) VALUES('history','profile','running')")
        db.execute("PRAGMA user_version=17")


@pytest.mark.asyncio
async def test_migration_failure_rolls_back_schema_and_version_then_retries(tmp_path, monkeypatch):
    import rflow.state as module
    path = tmp_path / "v17.db"
    legacy_v17(path)
    scripts = list(MIGRATIONS)
    scripts[-1] += "\nCREATE TABLE broken (invalid syntax!);"
    monkeypatch.setattr(module, "MIGRATIONS", scripts)
    with pytest.raises(sqlite3.OperationalError):
        await StateManager(str(path)).init_db()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 17
        assert db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'outreach_%'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 1
        assert db.execute("SELECT status FROM runs WHERE id='history'").fetchone()[0] == "running"
    monkeypatch.setattr(module, "MIGRATIONS", MIGRATIONS)
    state = StateManager(str(path))
    await state.init_db()
    await state.init_db()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


@pytest.mark.asyncio
async def test_concurrent_initialization_serializes_v18(tmp_path):
    path = tmp_path / "concurrent.db"
    legacy_v17(path)
    await asyncio.gather(*(StateManager(str(path)).init_db() for _ in range(3)))
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 1


@pytest.mark.parametrize("country,language,geography", [
    ("CZ", "", ["Elsewhere"]), ("", "cs", ["Elsewhere"]),
    ("", "", ["Praha"]), ("", "", ["Prague"]),
    ("", "", ["Czech Republic"]), ("", "", ["Česká republika"]),
])
def test_czech_targeting_cannot_disable_legal_policy(config, country, language, geography):
    config.compliance.czech_outreach.enabled = False
    config.icp.country_code, config.icp.language_code, config.icp.geography = country, language, geography
    assert outreach.enabled(config)
    assert any("mandatory" in p for p in outreach.configuration_problems(config))


@pytest.mark.asyncio
async def test_latch_survives_reloaded_non_czech_config_and_cannot_be_downgraded(state, config):
    await state.bind_outreach_policy(config)
    config.compliance.czech_outreach.enabled = False
    config.icp.country_code, config.icp.language_code = "US", "en"
    config.icp.geography = ["United States"]
    config._czech_policy_required = False
    await StateManager(str(state.db_path)).bind_outreach_policy(config)
    assert outreach.enabled(config)
    for sql in ["UPDATE outreach_policy SET czech_required=0", "DELETE FROM outreach_policy"]:
        async with state._connect() as db:
            with pytest.raises(sqlite3.IntegrityError):
                await db.execute(sql)


@pytest.mark.asyncio
async def test_direct_transport_reads_durable_latch_without_initialization(state, config, env, monkeypatch):
    import rflow.state as module
    await state.bind_outreach_policy(config)
    config.compliance.czech_outreach.enabled = False
    config.icp.country_code, config.icp.language_code = "US", "en"
    config.icp.geography = ["United States"]
    config._czech_policy_required = False
    from pathlib import Path
    monkeypatch.setattr(module, "DB_PATH", Path(state.db_path))
    async def forbidden(*args, **kwargs): raise AssertionError("No SMTP network call")
    monkeypatch.setattr("aiosmtplib.send", forbidden)
    result = await SmtpImapProvider(config, env).send_email("info@clinic.test", "Example", "Example")
    assert not result.ok and outreach.enabled(config)


@pytest.mark.asyncio
async def test_non_czech_legacy_installation_is_not_latched(state, config):
    config.compliance.czech_outreach.enabled = False
    config.icp.country_code, config.icp.language_code = "US", "en"
    config.icp.geography = ["United States"]
    assert not await state.bind_outreach_policy(config)
    assert not outreach.enabled(config)


@pytest.mark.asyncio
async def test_migration_has_no_activation_and_preserves_original_rows(tmp_path, config):
    path = tmp_path / "migration.db"
    legacy_v17(path)
    with sqlite3.connect(path) as db:
        tables = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        before = {}
        for table in tables:
            columns = [
                row[1] for row in db.execute(f'PRAGMA table_info("{table}")')
            ]
            values = db.execute(
                f'SELECT * FROM "{table}" ORDER BY rowid'
            ).fetchall()
            before[table] = (columns, values)
    state = StateManager(str(path))
    await state.init_db()
    await state.init_db()
    assert await state.get_outreach_activation() == ""
    assert await outreach.activation_problem(state, config)
    with sqlite3.connect(path) as db:
        for table, (old_columns, old_rows) in before.items():
            new_columns = [
                row[1] for row in db.execute(f'PRAGMA table_info("{table}")')
            ]
            assert set(old_columns).issubset(new_columns)
            selected_columns = ", ".join(f'"{column}"' for column in old_columns)
            new_rows = db.execute(
                f'SELECT {selected_columns} FROM "{table}" ORDER BY rowid'
            ).fetchall()
            assert old_rows == new_rows
        assert db.execute("SELECT czech_required,activation_json FROM outreach_policy").fetchone() == (1, "")
        for table in ["outreach_authorizations", "outreach_email_checks", "outreach_send_attempts"]:
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


@pytest.mark.asyncio
async def test_dashboard_approval_is_not_authorization_or_activation(state, config, env, monkeypatch):
    from rflow import dashboard
    _, prospect, grant = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    item = await state.add_outbox_item(
        prospect_id=prospect.id, to_email=prospect.email, subject=outreach.SUBJECT,
        body=outreach.draft(config, prospect), status="pending_review", campaign_id="test", step=1,
        send_at="2000-01-01")
    async with state._connect() as db:
        await db.execute("DELETE FROM outreach_authorizations")
        await db.execute("UPDATE outreach_policy SET activation_json=''")
        await db.commit()
    monkeypatch.setattr(dashboard, "_state", lambda: state)
    monkeypatch.setattr("rflow.config.load_config", lambda *args, **kwargs: config)
    async def empty_body():
        return {}
    request = SimpleNamespace(state=SimpleNamespace(principal="user"), json=empty_body)
    blocked = await dashboard.outbox_approve(
        item, request)
    assert blocked.status_code == 409
    assert (await state.get_outbox_item(item))["status"] == "pending_review"
    await state.store_outreach_authorization(grant)
    assert (await dashboard.outbox_approve(
        item, request))["success"]
    assert (await state.get_outbox_item(item))["status"] == "approved"
    sender = Sender(None, state, config, env)
    async def forbidden(*args, **kwargs): raise AssertionError("Approval cannot authorize mail")
    monkeypatch.setattr(sender.provider, "send_email", forbidden)
    await sender.run()
    assert await state.get_outreach_authorization(prospect.email)
    assert not await state.get_outbox(status="sent")


@pytest.mark.asyncio
async def test_dashboard_authorization_form_records_evidence_and_gates_approval(
        state, config, tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from pathlib import Path

    from fastapi.testclient import TestClient

    from rflow import dashboard

    _, prospect, _ = await seed(state, config)
    prospect.id = await state.add_prospect(prospect)
    item = await state.add_outbox_item(
        prospect_id=prospect.id, to_email=prospect.email, subject=outreach.SUBJECT,
        body=outreach.draft(config, prospect), status="pending_review",
        campaign_id="test", step=1, send_at="2000-01-01")
    async with state._connect() as db:
        await db.execute("DELETE FROM outreach_authorizations")
        await db.commit()
    monkeypatch.setattr(dashboard, "_state", lambda: state)
    monkeypatch.setattr(dashboard, "DB_PATH", Path(state.db_path))
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: Path("rflow.yaml"))
    monkeypatch.setattr("rflow.config.load_config", lambda *args, **kwargs: config)
    original_token_path = dashboard.token_store.path
    original_token = dashboard.token_store.peek()
    dashboard.token_store.configure(tmp_path / "dashboard-token")
    try:
        with TestClient(
            dashboard.app,
            base_url="http://127.0.0.1:5555",
            headers={"Authorization": f"Bearer {dashboard.token_store.get()}"},
        ) as client:
            assert client.post(f"/api/outbox/{item}/approve").status_code == 409
            bulk = client.post("/api/outbox/approve-all")
            assert bulk.status_code == 200
            assert bulk.json()["approved"] == 0
            assert bulk.json()["blocked_authorization"] == 1
            assert (client.get("/api/outbox").json()["pending"][0]["context"]
                    ["authorization"]["approval_problem"])

            now = datetime.now(UTC)
            evidence = {
                "contact_source": prospect.source_url,
                "sender_legal_name": config.compliance.czech_outreach.legal_name,
                "purpose": config.compliance.czech_outreach.value_proposition,
                "basis": "prior_consent",
                "basis_reason": "Fictional test evidence",
                "contact_type": "business",
                "evidence_ref": "private://fictional-consent",
                "reviewed_by": "fictional reviewer",
                "granted_at": (now - timedelta(days=1)).isoformat(),
                "expires_at": (now + timedelta(days=30)).isoformat(),
                "prior_informed_consent": True,
                "gdpr_basis_documented": True,
                "transparency_documented": True,
            }
            recorded = client.post(f"/api/outbox/{item}/authorization", json=evidence)
            assert recorded.status_code == 200 and recorded.json()["success"]
            assert recorded.json()["approval_problem"] is None
            assert (await state.get_outbox_item(item))["status"] == "pending_review"
            assert client.post(f"/api/outbox/{item}/approve").json()["success"]
            assert (await state.get_outbox_item(item))["status"] == "approved"
            assert not await state.get_setting("sending_paused")
            assert (await state.get_outreach_authorization(prospect.email))
    finally:
        dashboard.token_store.configure(original_token_path)
        dashboard.token_store._token = original_token


@pytest.mark.asyncio
async def test_legacy_czech_sender_blocks_without_strict_mode(state, config, env, monkeypatch):
    config.compliance.czech_outreach.enabled = False
    config.channels.email.provider = "instantly"
    sender = Sender(None, state, config, env)
    async def forbidden(*args): raise AssertionError("No legacy sending")
    monkeypatch.setattr(sender.instantly, "activate_campaign", forbidden)
    await sender.run()
    from rflow.models.campaign import Campaign
    await sender._deploy_campaign(Campaign(id="example", name="Example"))
    assert await outreach.activation_problem(state, config)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["gmail", "microsoft", "instantly", "smtp"])
async def test_every_direct_transport_blocks_czech_legacy_mode(state, config, env, monkeypatch, provider):
    from rflow.integrations.gmail import GmailProvider
    from rflow.integrations.instantly import InstantlyClient
    from rflow.integrations.microsoft import MicrosoftProvider
    config.compliance.czech_outreach.enabled = False
    async def forbidden(*args, **kwargs): raise AssertionError("No provider network I/O")
    if provider == "instantly":
        client = InstantlyClient("fictional", config=config, state=state)
        monkeypatch.setattr(client, "_request", forbidden)
        with pytest.raises(RuntimeError, match="Czech"):
            await client.activate_campaign("example")
        with pytest.raises(RuntimeError, match="Czech"):
            await client.send_reply("example", "Example")
    else:
        client = {"gmail": GmailProvider, "microsoft": MicrosoftProvider, "smtp": SmtpImapProvider}[provider](config, env)
        client.outreach_state = state
        monkeypatch.setattr("aiosmtplib.send", forbidden)
        assert not (await client.send_email("info@clinic.test", "Example", "Example")).ok


@pytest.mark.asyncio
async def test_activation_cannot_bypass_kill_switch_or_create_consent(state, config):
    await state.set_setting("sending_paused", "operator stop")
    await activate(state, config)
    assert await state.get_setting("sending_paused") == "operator stop"
    assert await state.get_outreach_authorization("info@clinic.test") is None
    assert not await state.reserve_outreach_send({"id": "item"}, "company", "2026-01-01", 5)
    await state.set_setting("sending_paused", "")
    assert await state.get_outreach_authorization("info@clinic.test") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["active", "draft", "failed", "unknown"])
async def test_remote_campaign_blocks_activation_without_network(state, config, status):
    from rflow.models.campaign import Campaign
    await state.add_campaign(Campaign(id="example", name="Example", instantly_campaign_id="external", status=status))
    with pytest.raises(ValueError, match="remote"):
        await activate(state, config)
    assert await state.get_outreach_activation() == ""


@pytest.mark.asyncio
async def test_activation_requires_review_and_is_invalidated_by_config_change(state, config):
    now = datetime.now(UTC)
    with pytest.raises(ValueError):
        await state.activate_czech_outreach(config, {
            "config_digest": outreach.config_digest(config), "evidence_ref": "", "reviewed_by": "",
            "remote_campaigns_stopped": False,
            "granted_at": now, "expires_at": now+timedelta(days=1)})
    await activate(state, config)
    assert not await outreach.activation_problem(state, config)
    config.channels.email.require_approval = True
    assert await outreach.activation_problem(state, config)


@pytest.mark.asyncio
async def test_concurrent_senders_share_single_five_attempt_limit(state, config, env, monkeypatch):
    from zoneinfo import ZoneInfo

    from rflow.config import operator_timezone
    from rflow.operator_center import set_automation

    await set_automation(state, "initial_cold_outreach", True)
    config.channels.email.min_send_interval_minutes = 0
    for i in range(8):
        _, prospect, _ = await seed(state, config, f"info@clinic{i}.test", f"https://clinic{i}.test/kontakt")
        pid = await state.add_prospect(prospect)
        now_iso = datetime.now(UTC).isoformat()
        await state.save_company_verification_history(
            id=f"cv-{pid[:8]}", company_id=getattr(prospect, "company_id", "") or "",
            prospect_id=pid, identity_status="verified", activity_status="active",
            relevance_status="relevant", checked_at=now_iso,
            expires_at="2027-01-01T00:00:00+00:00")
        await state.save_company_quality_gate_history(
            id=f"g-{pid[:8]}", company_id=getattr(prospect, "company_id", "") or "",
            prospect_id=pid, decision="APPROVED", checked_at=now_iso)
    await outreach.write_campaigns(state, config)
    await state.set_setting("outreach_mailbox_read", json.dumps({
        "sender": config.persona.email, "at": datetime.now(UTC).isoformat()}))
    sent = []
    async def smtp(message, **kwargs): sent.append(message)
    async def sync(*args): pass
    monkeypatch.setattr("aiosmtplib.send", smtp)
    monkeypatch.setattr("rflow.agents.sender.sync_sending_mode", sync)
    senders = [Sender(None, StateManager(str(state.db_path)), config.model_copy(deep=True), env) for _ in range(3)]
    for sender in senders: sender.send_pacing = False
    await asyncio.gather(*(sender.run() for sender in senders))
    assert len(sent) == 5
    assert len(await state.get_outbox(status="sent")) == 5
    day = datetime.now(ZoneInfo(operator_timezone(config))).date().isoformat()
    assert not await state.reserve_outreach_send({"id": "extra"}, "extra", day, 5)


@pytest.mark.asyncio
async def test_heartbeat_uses_real_sender_and_blocks_missing_authorization(state, config, env, monkeypatch):
    import rflow.agents.sender as sender_module
    from tests.test_send_window import _patch_heartbeat
    _, prospect, _ = await seed(state, config)
    await state.add_prospect(prospect)
    await outreach.write_campaigns(state, config)
    async with state._connect() as db:
        await db.execute("DELETE FROM outreach_authorizations")
        await db.commit()
    stop = asyncio.Event()
    calls = []
    main = _patch_heartbeat(monkeypatch, config, state, calls, stop)
    monkeypatch.setattr(main, "load_env", lambda: env)
    monkeypatch.setattr(main, "in_quiet_hours", lambda c: False)
    async def action(*args, **kwargs): return "send_campaign"
    monkeypatch.setattr(main, "decide_next_action", action)
    class RealSender(Sender):
        async def run(self):
            try:
                calls.append("real_sender")
                await super().run()
            finally:
                stop.set()
    monkeypatch.setattr(sender_module, "Sender", RealSender)
    async def forbidden(*args, **kwargs): raise AssertionError("Heartbeat cannot supply consent")
    monkeypatch.setattr("aiosmtplib.send", forbidden)
    await asyncio.wait_for(main.heartbeat(stop), timeout=30)
    assert "real_sender" in calls
    assert not await state.get_outbox(status="sent")


def _reserve_in_process(path, number, results):
    accepted = asyncio.run(StateManager(path).reserve_outreach_send(
        {"id": f"process-{number}"}, f"company-{number}", "2026-01-01", 5))
    results.put(accepted)


@pytest.mark.asyncio
async def test_five_attempt_cap_is_shared_by_independent_processes(state):
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    processes = [context.Process(target=_reserve_in_process, args=(str(state.db_path), i, results))
                 for i in range(8)]
    try:
        for process in processes: process.start()
        for process in processes:
            await asyncio.to_thread(process.join, 30)
            assert process.exitcode == 0
        assert sum(results.get(timeout=5) for _ in processes) == 5
    finally:
        for process in processes:
            if process.pid is not None and process.is_alive():
                process.terminate()
                process.join()
        results.close()
        results.join_thread()


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [2, 5])
async def test_wal_busy_retry_is_bounded_and_other_errors_propagate(failures, monkeypatch):
    from rflow.state import _enable_wal
    calls = []
    class Cursor:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def fetchone(self): return ("wal",)
    class Database:
        def execute(self, sql):
            calls.append(sql)
            if len(calls) <= failures:
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            return Cursor()
    async def sleep(*args): pass
    monkeypatch.setattr("rflow.state.asyncio.sleep", sleep)
    if failures == 5:
        with pytest.raises(sqlite3.OperationalError):
            await _enable_wal(Database())
    else:
        await _enable_wal(Database())
    assert len(calls) == min(failures+1, 5)


@pytest.mark.asyncio
async def test_wal_non_lock_errors_are_not_retried():
    from rflow.state import _enable_wal
    calls = []
    class Database:
        def execute(self, sql):
            calls.append(sql)
            error = sqlite3.OperationalError("fictional schema error")
            error.sqlite_errorcode = sqlite3.SQLITE_ERROR
            raise error
    with pytest.raises(sqlite3.OperationalError, match="schema"):
        await _enable_wal(Database())
    assert len(calls) == 1
