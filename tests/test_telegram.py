import asyncio

import httpx
import pytest

from rflow.integrations.telegram import (
    TelegramConfigurationError,
    TelegramDeliveryError,
    _parse_allowlist,
    notify_operator,
    require_telegram_config,
)

BOT_TOKEN = "123456:abcdefghijklmnopqrst"
CHAT_ID = "-100123456"


def _set_creds_and_allowlist(monkeypatch, chat_id=CHAT_ID):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", chat_id)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", chat_id)


def test_telegram_config_is_optional_outside_production(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert asyncio.run(notify_operator("outbox_pending", "item_123")) is False
    with pytest.raises(TelegramConfigurationError):
        require_telegram_config()


def test_telegram_config_requires_both_credentials(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    with pytest.raises(TelegramConfigurationError):
        require_telegram_config()


def test_notification_sends_only_review_event_and_reference(monkeypatch):
    _set_creds_and_allowlist(monkeypatch)
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True}, request=request)

    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await notify_operator("outbox_pending", "item_123", client=client)

    assert asyncio.run(send()) is True
    assert len(requests) == 1
    assert requests[0].url.path == f"/bot{BOT_TOKEN}/sendMessage"
    assert requests[0].read() == (
        b'{"chat_id":"-100123456","text":"R FLOW: An email draft is waiting for '
        b'manual review.\\nReference: item_123","disable_web_page_preview":true}'
    )
    assert b"@" not in requests[0].content


def test_failed_telegram_request_does_not_expose_bot_token(monkeypatch):
    _set_creds_and_allowlist(monkeypatch)

    def handle(request):
        return httpx.Response(401, text=BOT_TOKEN, request=request)

    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await notify_operator("needs_human", "conversation_123", client=client)

    with pytest.raises(TelegramDeliveryError) as error:
        asyncio.run(send())
    assert BOT_TOKEN not in str(error.value)


def test_notification_rejects_untrusted_event_and_reference(monkeypatch):
    _set_creds_and_allowlist(monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(notify_operator("send_email", "item_123"))
    with pytest.raises(ValueError):
        asyncio.run(notify_operator("outbox_pending", "person@example.test"))


def test_new_review_item_triggers_content_free_operator_alert(tmp_path, monkeypatch):
    import rflow.state as state_module

    notifications = []

    async def record(event, reference, **kwargs):
        notifications.append((event, reference))

    monkeypatch.setattr(state_module, "_notify_operator", record)
    state = state_module.StateManager(tmp_path / "rflow.db")

    async def stage():
        await state.init_db()
        return await state.add_outbox_item(
            prospect_id="synthetic-prospect",
            to_email="contact@example.test",
            subject="Synthetic subject",
            body="Synthetic body",
            send_at="2026-01-01T00:00:00",
            status="pending_review",
        )

    item_id = asyncio.run(stage())
    assert item_id
    assert notifications == [("outbox_pending", item_id)]


@pytest.mark.asyncio
async def test_inbound_message_content_is_not_included_in_operator_alert(
    tmp_path, monkeypatch,
):
    from rflow.integrations import telegram
    from rflow.models.prospect import Prospect
    from rflow.state import StateManager

    calls = []

    async def record(event, reference, **kwargs):
        calls.append((event, reference))

    monkeypatch.setattr(telegram, "notify_operator", record)
    state = StateManager(str(tmp_path / "rflow.db"))
    await state.init_db()
    prospect_id = await state.add_prospect(Prospect(
        first_name="Casey", last_name="Example", company="Example",
        title="Operations Lead", email="casey@example.test",
    ))

    conversation_id = await state.record_inbound_conversation(
        prospect_id, "Confidential synthetic inquiry", needs_human=True,
    )

    assert calls == [("needs_human", conversation_id)]


# ── Allowlist security tests ──────────────────────────────────────

def test_authorized_operator_can_receive_notification(monkeypatch):
    _set_creds_and_allowlist(monkeypatch)
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True}, request=request)

    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await notify_operator("needs_human", "conv_1", client=client)

    assert asyncio.run(send()) is True
    assert len(requests) == 1


def test_unauthorized_chat_is_rejected(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100999999")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "-100123456")

    assert asyncio.run(notify_operator("needs_human", "conv_1")) is False


def test_missing_allowlist_fails_closed(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)

    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True}, request=request)

    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await notify_operator("needs_human", "conv_1", client=client)

    assert asyncio.run(send()) is False
    assert requests == []


def test_malformed_allowlist_raises(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "not-a-chat-id")
    with pytest.raises(TelegramConfigurationError):
        _parse_allowlist()


def test_multiple_authorized_ids(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "-100123456,-100789012")
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True}, request=request)

    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await notify_operator("needs_human", "conv_1", client=client)

    assert asyncio.run(send()) is True
    assert len(requests) == 1


def test_empty_allowlist_blocks_all(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "")

    assert asyncio.run(notify_operator("needs_human", "conv_1")) is False


def test_require_telegram_config_rejects_missing_allowlist(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    with pytest.raises(TelegramConfigurationError):
        require_telegram_config()


def test_require_telegram_config_accepts_valid_allowlist(monkeypatch):
    _set_creds_and_allowlist(monkeypatch)
    require_telegram_config()  # should not raise


def test_allowlist_parsing_returns_empty_set_when_not_configured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    assert _parse_allowlist() == set()
