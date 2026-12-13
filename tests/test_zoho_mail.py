from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from rflow.integrations.smtp_mail import SmtpImapProvider, reply_references


def _config():
    return SimpleNamespace(
        persona=SimpleNamespace(email="inbox@example.test", name="Example Team"),
        channels=SimpleNamespace(email=SimpleNamespace()),
    )


def _env(port):
    return SimpleNamespace(
        smtp_host="smtppro.zoho.eu",
        smtp_port=port,
        smtp_username="inbox@example.test",
        smtp_password="fictional-app-password",
        imap_host="imappro.zoho.eu",
        imap_port=993,
        imap_username="",
        imap_password="",
    )


@pytest.mark.parametrize(
    ("port", "start_tls", "use_tls"),
    [(465, False, True), (587, True, False), (25, True, False), (2525, True, False)],
)
@pytest.mark.asyncio
async def test_zoho_auth_check_uses_supported_tls_without_sending(
    monkeypatch, port, start_tls, use_tls,
):
    smtp_calls = []
    imap_calls = []

    class FakeSMTP:
        def __init__(self, **kwargs):
            smtp_calls.append(kwargs)

        async def connect(self):
            smtp_calls.append("connect")

        async def login(self, username, password):
            smtp_calls.append("login")

        async def quit(self):
            smtp_calls.append("quit")

    class FakeIMAP:
        def __init__(self, host, port, *, timeout):
            imap_calls.append((host, port, timeout))

        def login(self, username, password):
            imap_calls.append("login")

        def logout(self):
            imap_calls.append("logout")

    async def forbidden_send(*args, **kwargs):
        raise AssertionError("an authentication check must never send a message")

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.SMTP", FakeSMTP)
    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", forbidden_send)
    monkeypatch.setattr("rflow.integrations.smtp_mail.imaplib.IMAP4_SSL", FakeIMAP)

    provider = SmtpImapProvider(_config(), _env(port))
    ok, detail = await provider.test_connection()

    assert ok
    assert detail == "SMTP + IMAP authenticated; no message sent"
    assert smtp_calls[0]["hostname"] == "smtppro.zoho.eu"
    assert smtp_calls[0]["port"] == port
    assert smtp_calls[0]["start_tls"] is start_tls
    assert smtp_calls[0]["use_tls"] is use_tls
    assert imap_calls[0] == ("imappro.zoho.eu", 993, 15)
    assert "quit" in smtp_calls
    assert imap_calls[-1] == "logout"


@pytest.mark.parametrize(
    ("port", "start_tls", "use_tls"),
    [(465, False, True), (587, True, False), (25, True, False), (2525, True, False)],
)
@pytest.mark.asyncio
async def test_smtp_send_never_downgrades_to_plaintext(
    monkeypatch, port, start_tls, use_tls,
):
    calls = []

    async def record_send(message, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.send", record_send)
    provider = SmtpImapProvider(_config(), _env(port))
    await provider._send_smtp_once(EmailMessage())

    assert len(calls) == 1
    assert calls[0]["start_tls"] is start_tls
    assert calls[0]["use_tls"] is use_tls
    assert calls[0]["timeout"] == 30


@pytest.mark.asyncio
async def test_auth_failure_does_not_return_server_text_or_secret(monkeypatch):
    class FakeSMTP:
        def __init__(self, **kwargs):
            pass

        async def connect(self):
            pass

        async def login(self, username, password):
            raise RuntimeError("fictional-app-password echoed by server")

    monkeypatch.setattr("rflow.integrations.smtp_mail.aiosmtplib.SMTP", FakeSMTP)
    provider = SmtpImapProvider(_config(), _env(465))

    ok, detail = await provider.test_connection()

    assert not ok
    assert detail == "SMTP login failed (RuntimeError)"
    assert "fictional-app-password" not in detail


def test_smtp_parser_keeps_plain_text_and_flags_ignored_attachment():
    message = EmailMessage()
    message["From"] = "Example Sender <sender@example.test>"
    message["To"] = "Support <team@example.test>, owner@example.test"
    message["Subject"] = "Question"
    message["Message-ID"] = "<inbound-1@example.test>"
    message.set_content("Plain-text question")
    message.add_alternative("<p>HTML fallback</p>", subtype="html")
    message.add_attachment(b"do not read", maintype="application", subtype="octet-stream",
                           filename="attachment.bin")

    parsed = SmtpImapProvider._parse_rfc822(message.as_bytes(), strict=True)

    assert parsed is not None
    assert parsed.from_email == "sender@example.test"
    assert parsed.to_email == "team@example.test, owner@example.test"
    assert parsed.body == "Plain-text question\n"
    assert parsed.provider_id
    assert parsed.has_attachments


def test_smtp_parser_converts_html_without_script_or_style_content():
    message = EmailMessage()
    message["From"] = "sender@example.test"
    message["To"] = "team@example.test"
    message["Subject"] = "HTML only"
    message.set_content(
        "<html><style>hidden style</style><body><p>Hello &amp; welcome</p>"
        "<script>hidden script</script></body></html>",
        subtype="html",
    )

    parsed = SmtpImapProvider._parse_rfc822(message.as_bytes(), strict=True)

    assert parsed is not None
    assert parsed.to_email == "team@example.test"
    assert "Hello & welcome" in parsed.body
    assert "hidden style" not in parsed.body
    assert "hidden script" not in parsed.body


def test_smtp_parser_preserves_references_for_thread_matching():
    message = EmailMessage()
    message["From"] = "sender@example.test"
    message["To"] = "team@example.test"
    message["Subject"] = "Re: question"
    message["Message-ID"] = "<inbound@example.test>"
    message["In-Reply-To"] = "<sent@example.test>"
    message["References"] = "<older@example.test> <sent@example.test>"
    message.set_content("A reply.")

    parsed = SmtpImapProvider._parse_rfc822(message.as_bytes(), strict=True)

    assert parsed is not None
    assert parsed.headers["references"] == "<older@example.test> <sent@example.test>"
    assert parsed.in_reply_to == "<sent@example.test>"


def test_smtp_reply_references_preserve_valid_chain_without_header_injection():
    assert reply_references({
        "headers": {
            "references": "<older@example.test> <sent@example.test>\r\nBcc: victim@example.test",
        },
        "message_id": "<latest@example.test>",
    }) == "<older@example.test> <sent@example.test> <latest@example.test>"


def test_smtp_prepares_threaded_reply_headers():
    provider = SmtpImapProvider(_config(), _env(587))
    message = provider.prepare_message(
        "prospect@example.test", "Re: Question", "Thank you.",
        item_id="outbox-test-id",
        in_reply_to="<latest@example.test>",
        references="<older@example.test> <latest@example.test>",
    )

    assert message["Message-ID"].startswith("<rflow.")
    assert message["In-Reply-To"] == "<latest@example.test>"
    assert message["References"] == "<older@example.test> <latest@example.test>"


def test_smtp_provider_id_is_stable_without_message_id():
    raw = (
        b"From: sender@example.test\r\nTo: team@example.test\r\n"
        b"Subject: Same subject\r\n\r\nA message without a Message-ID."
    )

    first = SmtpImapProvider._parse_rfc822(raw, strict=True)
    second = SmtpImapProvider._parse_rfc822(raw, strict=True)

    assert first is not None and second is not None
    assert first.message_id == ""
    assert first.provider_id == second.provider_id
    assert first.provider_id != "sender@example.test:Same subject"


@pytest.mark.asyncio
async def test_imap_failure_is_not_reported_as_an_empty_mailbox(monkeypatch):
    provider = SmtpImapProvider(_config(), _env(465))
    calls = []

    def fail(_limit):
        calls.append(1)
        raise RuntimeError("fictional transport failure")

    monkeypatch.setattr(provider, "_fetch_unseen", fail)

    with pytest.raises(RuntimeError, match="transport failure"):
        await provider.get_replies()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_strict_imap_retries_read_only_fetch_with_bounded_backoff(monkeypatch):
    provider = SmtpImapProvider(_config(), _env(465))
    calls = []
    delays = []

    def fetch(_limit):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("temporary IMAP failure")
        return []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("rflow.outreach.enabled", lambda _config: True)
    monkeypatch.setattr(provider, "_fetch_unseen", fetch)
    monkeypatch.setattr("rflow.integrations.smtp_mail.asyncio.sleep", sleep)

    assert await provider.get_replies() == []
    assert len(calls) == 3
    assert delays == [1.0, 2.0]
