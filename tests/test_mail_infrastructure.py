"""Phase 8.8 mail infrastructure regression tests.

Tests cover isolated mail configuration, read-only connectivity, and safety
status. These tests must never use the workspace database or contact a mail
server.
"""

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import rflow.dashboard as dash
from rflow.config import load_config, load_env
from rflow.integrations.smtp_mail import SmtpImapProvider, SmtpSettings
from rflow.state import StateManager


# ── Helpers ─────────────────────────────────────────────────────────────────


def _make_env(tmp_path, monkeypatch, smtp_host="smtppro.zoho.eu",
            smtp_port=465, smtp_user="test-mailbox-1@example.com",
            smtp_pass="secret", imap_host="imappro.zoho.eu",
            imap_port=993, imap_user="test-mailbox-1@example.com",
            imap_pass="secret"):
    """Create a temp config + .env-like environment and return a TestClient."""
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "rflow.db"
    config_path = tmp_path / "rflow.local.yaml"
    config_path.write_text(
        "persona:\n  name: Test Operator\n  company: Example Company\n"
        "  role: Owner\n  email: test-mailbox-1@example.com\n"
        "  linkedin: ''\n  tone: Professional\n"
        "product:\n  name: Example product\n  description: Example service\n"
        "  pricing: Example pricing\n  key_benefits: [Example benefit]\n"
        "  objection_responses: {example: Example response}\n"
        "icp:\n  industries: [example services]\n  company_size: any\n"
        "  geography: [Example City]\n  titles: [Owner]\n"
        "channels:\n  email:\n    enabled: true\n    provider: smtp\n"
        "    require_approval: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RFLOW_ENV", "test")
    monkeypatch.setenv("RFLOW_TEST_ROOT", str(tmp_path.resolve()))
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    monkeypatch.setattr(dash, "DB_PATH", db_path)
    monkeypatch.setattr(dash, "_resolve_config_file", lambda: config_path)
    monkeypatch.setattr(dash, "_acquisition_task", None)
    monkeypatch.setattr(dash, "_acquisition_report", None)
    dash.token_store.configure(data / "dashboard-token")
    asyncio.run(StateManager(db_path=str(db_path)).init_db())

    # Set env vars for mail config
    monkeypatch.setenv("SMTP_HOST", smtp_host)
    monkeypatch.setenv("SMTP_PORT", str(smtp_port))
    monkeypatch.setenv("SMTP_USERNAME", smtp_user)
    monkeypatch.setenv("SMTP_PASSWORD", smtp_pass)
    monkeypatch.setenv("IMAP_HOST", imap_host)
    monkeypatch.setenv("IMAP_PORT", str(imap_port))
    monkeypatch.setenv("IMAP_USERNAME", imap_user)
    monkeypatch.setenv("IMAP_PASSWORD", imap_pass)

    # Set safety settings in test database
    async def _set_safety():
        state = StateManager(db_path=str(db_path))
        await state.init_db()
        await state.set_setting("sending_paused", "true")
        await state.set_setting("operator_center.pause_all", "1")
        await state.set_setting("operator_center.safety_lock", "1")
        await state.set_setting("operator_center.operating_mode", "shadow")
        await state.set_setting("operating_mode", "shadow")
        await state.set_setting("channels.email.require_approval", "true")
        await state.set_setting("auto_reply_enabled", "false")
        await state.set_setting("initial_cold_outreach", "false")
        await state.set_setting("operator_center.reply_mode", "manual_review")

    asyncio.run(_set_safety())

    token = dash.token_store.get()
    client = TestClient(
        dash.app,
        base_url="http://127.0.0.1:5555",
        headers={"Authorization": f"Bearer {token}"},
    )
    return client, token, str(db_path)


def _provider():
    config = load_config(str(dash._resolve_config_file()))
    return SmtpImapProvider(config, load_env())


def _mail_checks():
    from rflow.pilot import Preflight

    preflight = Preflight()
    preflight._check_email(load_env(), load_config(str(dash._resolve_config_file())))
    return preflight.checks


def _mock_mail_connections(monkeypatch, *, smtp_error=None, imap_error=None):
    class FakeSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        async def connect(self):
            if smtp_error == "connect":
                raise OSError("fixture connection failure")

        async def login(self, *_args):
            if smtp_error == "login":
                raise OSError("fixture authentication failure")

        async def quit(self):
            return None

    class FakeIMAP:
        def __init__(self, *_args, **_kwargs):
            if imap_error == "connect":
                raise OSError("fixture connection failure")

        def login(self, *_args):
            if imap_error == "login":
                raise OSError("fixture authentication failure")

        def logout(self):
            return "OK", []

    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.aiosmtplib.SMTP", FakeSMTP
    )
    monkeypatch.setattr(
        "rflow.integrations.smtp_mail.imaplib.IMAP4_SSL", FakeIMAP
    )


# ── SMTP configuration tests ──────────────────────────────────────────────


def test_smtp_missing_credentials(tmp_path, monkeypatch):
    """Missing SMTP credentials are reported as blocked without connecting."""
    _make_env(
        tmp_path, monkeypatch,
        smtp_host="", smtp_user="", smtp_pass="",
    )
    checks = _mail_checks()
    provider_check = next(c for c in checks if c.name == "provider configuration")
    assert provider_check.status == "BLOCKED"
    assert "credentials" in provider_check.detail


def test_smtp_connection_failure(tmp_path, monkeypatch):
    """SMTP transport errors are classified without attempting network access."""
    _make_env(tmp_path, monkeypatch)
    _mock_mail_connections(monkeypatch, smtp_error="connect")
    ok, detail = asyncio.run(_provider().test_connection())
    assert not ok
    assert detail == "SMTP login failed (OSError)"


def test_smtp_authentication_failure(tmp_path, monkeypatch):
    """SMTP auth errors do not expose credentials or server response text."""
    _make_env(tmp_path, monkeypatch)
    _mock_mail_connections(monkeypatch, smtp_error="login")
    ok, detail = asyncio.run(_provider().test_connection())
    assert not ok
    assert detail == "SMTP login failed (OSError)"
    assert "secret" not in detail


# ── IMAP configuration tests ──────────────────────────────────────────────


def test_imap_missing_credentials(tmp_path, monkeypatch):
    """SMTP credentials provide the documented same-mailbox IMAP fallback."""
    _make_env(
        tmp_path, monkeypatch,
        imap_host="", imap_user="", imap_pass="",
    )
    checks = _mail_checks()
    provider_check = next(c for c in checks if c.name == "provider configuration")
    assert provider_check.status == "PASS"


def test_imap_connection_failure(tmp_path, monkeypatch):
    """IMAP transport errors are classified without attempting network access."""
    _make_env(tmp_path, monkeypatch)
    _mock_mail_connections(monkeypatch, imap_error="connect")
    ok, detail = asyncio.run(_provider().test_connection())
    assert not ok
    assert detail == "SMTP OK but IMAP login failed (OSError)"


def test_imap_authentication_failure(tmp_path, monkeypatch):
    """IMAP auth errors are classified without exposing remote error details."""
    _make_env(tmp_path, monkeypatch)
    _mock_mail_connections(monkeypatch, imap_error="login")
    ok, detail = asyncio.run(_provider().test_connection())
    assert not ok
    assert detail == "SMTP OK but IMAP login failed (OSError)"


# ── Successful connectivity (mocked) ──────────────────────────────────────


def test_smtp_imap_successful_connectivity_mocked(tmp_path, monkeypatch):
    """Configured SMTP and IMAP authenticate in the mock, with no email sent."""
    _make_env(tmp_path, monkeypatch)
    _mock_mail_connections(monkeypatch)
    ok, detail = asyncio.run(_provider().test_connection())
    assert ok
    assert detail == "SMTP + IMAP authenticated; no message sent"


# ── Secret redaction ──────────────────────────────────────────────────────


def test_no_secrets_in_readiness_response(tmp_path, monkeypatch):
    """Mail preflight output must not expose SMTP or IMAP passwords."""
    _make_env(tmp_path, monkeypatch, smtp_pass="fixture-secret", imap_pass="fixture-secret")
    body = "\n".join(check.line() for check in _mail_checks())
    assert "SMTP_PASSWORD" not in body
    assert "IMAP_PASSWORD" not in body
    assert "fixture-secret" not in body


# ── Database consistency ─────────────────────────────────────────────────


def test_database_consistency(tmp_path, monkeypatch):
    """Dashboard database selection stays inside the isolated test root."""
    _client, _, db_path = _make_env(tmp_path, monkeypatch)
    from rflow.storage import database_locator
    locator = database_locator(Path(db_path))
    assert locator == db_path
    assert dash.DB_PATH == Path(db_path)
    assert Path(locator).is_relative_to(tmp_path.resolve())
    assert not locator.startswith("pg:")


def test_test_message_visible(tmp_path, monkeypatch):
    """A synthetic inbox message is visible in the isolated test database."""
    _client, _, db_path = _make_env(tmp_path, monkeypatch)
    state = StateManager(db_path)
    asyncio.run(state.init_db())
    async def _insert_message():
        async with state._connect() as db:
            await db.execute(
                """INSERT INTO inbox_messages
                   (id, mailbox_id, provider_id, from_email, to_email, subject, body, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                ("fixture-message", "fixture-mailbox", "fixture-provider",
                 "sender@example.com", "recipient@example.com",
                 "Synthetic question", "Synthetic message body", state.environment),
            )
            await db.commit()

    asyncio.run(_insert_message())
    msg = asyncio.run(state.get_inbox_message("fixture-message"))
    assert msg is not None
    assert msg["from_email"] == "sender@example.com"
    assert msg["to_email"] == "recipient@example.com"
    assert msg["subject"] == "Synthetic question"


# ── Worker safety ─────────────────────────────────────────────────────────


def test_worker_safety_settings(tmp_path, monkeypatch):
    """Current runtime safety endpoint reports Pause All and the safety lock."""
    client, _, _ = _make_env(tmp_path, monkeypatch)
    resp = client.get("/api/runtime/safety")
    assert resp.status_code == 200
    data = resp.json()
    assert data["pause_all"] is True
    assert data["safety_lock"] is True
    assert data["operating_mode"] == "shadow"


# ── Readiness API accuracy ──────────────────────────────────────────────


def test_readiness_all_checks_pass_when_configured(tmp_path, monkeypatch):
    """Mail preflight accepts complete configuration and keeps approval on."""
    _make_env(tmp_path, monkeypatch)
    checks = _mail_checks()
    provider_check = next(c for c in checks if c.name == "provider configuration")
    assert provider_check.status == "PASS"


def test_safety_lock_blocks_even_when_pause_all_is_off(tmp_path, monkeypatch):
    """The global safety lock still blocks sending when Pause All is off."""
    client, _, db_path = _make_env(tmp_path, monkeypatch)

    async def _set_lock_without_pause_all():
        state = StateManager(db_path=db_path)
        await state.init_db()
        await state.set_setting("sending_paused", "")
        await state.set_setting("operator_center.pause_all", "0")
        await state.set_setting("operator_center.safety_lock", "1")
        await state.set_setting("operating_mode", "live")

    asyncio.run(_set_lock_without_pause_all())

    resp = client.get("/api/safety-status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["sending_paused"] == ""
    assert data["safety_lock"] == "1"
    assert data["sending_blocked"] is True


def test_shadow_mode_blocks_sending(tmp_path, monkeypatch):
    """Shadow mode remains a sending block independently of Pause All."""
    client, _, db_path = _make_env(tmp_path, monkeypatch)

    async def _set_shadow_mode():
        state = StateManager(db_path=db_path)
        await state.init_db()
        await state.set_setting("sending_paused", "")
        await state.set_setting("operator_center.safety_lock", "")
        await state.set_setting("operating_mode", "shadow")

    asyncio.run(_set_shadow_mode())

    resp = client.get("/api/safety-status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["operating_mode"] == "shadow"
    assert data["sending_blocked"] is True


# ── Direct provider tests ────────────────────────────────────────────────


def test_provider_is_configured(tmp_path, monkeypatch):
    """SmtpImapProvider.is_configured() returns True when creds are set."""
    _make_env(tmp_path, monkeypatch)
    provider = _provider()
    assert provider.is_configured() is True
    assert provider.smtp_host == "smtppro.zoho.eu"
    assert provider.smtp_port == 465
    assert provider.imap_host == "imappro.zoho.eu"
    assert provider.imap_port == 993


def test_provider_not_configured_when_missing_creds(tmp_path, monkeypatch):
    """SmtpImapProvider.is_configured() returns False when creds missing."""
    _make_env(
        tmp_path, monkeypatch,
        smtp_host="", smtp_user="", smtp_pass="",
    )
    provider = _provider()
    assert provider.is_configured() is False


def test_no_password_exposure_in_provider_public(tmp_path, monkeypatch):
    """SmtpSettings.public() must not expose the password."""
    client, _, _ = _make_env(tmp_path, monkeypatch)
    settings = SmtpSettings(
        host="smtp.example.com", username="user@example.com",
        password="super_secret", port=587,
    )
    public = settings.public()
    assert "password" not in public
    assert "super_secret" not in str(public)


# ── Production database selection ──────────────────────────────────────


def test_production_database_locator_requires_dsn(monkeypatch):
    """Production refuses a silent SQLite fallback without contacting a server."""
    from rflow.storage import database_locator

    monkeypatch.setenv("RFLOW_ENV", "production")
    monkeypatch.delenv("RFLOW_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="required in production"):
        database_locator(Path("data/rflow.db"))


# ── Worker preflight (read-only) ─────────────────────────────────────────


def test_runtime_safety_status_is_read_only(tmp_path, monkeypatch):
    """Reading runtime safety does not create or alter outbox items."""
    client, _, db_path = _make_env(tmp_path, monkeypatch)

    async def _outbox_count():
        state = StateManager(db_path=db_path)
        await state.init_db()
        async with state._connect() as db:
            async with db.execute("SELECT COUNT(*) FROM outbox") as cursor:
                return (await cursor.fetchone())[0]

    count_before = asyncio.run(_outbox_count())
    resp = client.get("/api/runtime/safety")
    assert resp.status_code == 200
    data = resp.json()
    assert data["pause_all"] is True
    assert data["safety_lock"] is True
    assert asyncio.run(_outbox_count()) == count_before


# ── Read-only connectivity (mocked; never contacts a mail server) ───────


def test_provider_connectivity_check_does_not_send(tmp_path, monkeypatch):
    """A successful SMTP/IMAP auth check cannot send an email."""
    _make_env(tmp_path, monkeypatch)
    _mock_mail_connections(monkeypatch)

    def forbidden_send(*_args, **_kwargs):
        raise AssertionError("connectivity checks must not send")

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", forbidden_send)
    ok, detail = asyncio.run(_provider().test_connection())
    assert ok
    assert detail == "SMTP + IMAP authenticated; no message sent"
