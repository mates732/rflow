"""Comprehensive tests for the Telegram notification service.

Covers: notification formatting, event-to-category mapping, dedup,
cooldowns, missing Telegram config, API failures/timeouts, unauthorized
users (allowlist), and no credential/PII leakage.

Telegram API is mocked -- no real messages are sent.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from sellbird.integrations.telegram import (
    TelegramConfigurationError,
    TelegramDeliveryError,
    notify_operator,
    require_telegram_config,
)
from sellbird.notifications import (
    COOLDOWN_SECONDS,
    CATEGORY_BY_EVENT,
    NotificationService,
)
from sellbird.state import StateManager

BOT_TOKEN = "123456:abcdefghijklmnopqrst"
CHAT_ID = "-100123456"


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def _set_creds(monkeypatch, token=BOT_TOKEN, chat_id=CHAT_ID):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", chat_id)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)


def _mock_client(responses=None, failures=None):
    """Return (client, requests) with a MockTransport handler."""
    requests = []
    responses = list(responses or [])
    failures = set(failures or [])

    def handle(request):
        requests.append(request)
        idx = len(requests) - 1
        if idx in failures:
            return httpx.Response(500, text="internal error", request=request)
        if responses:
            body, status = responses.pop(0)
            return httpx.Response(status, json=body, request=request)
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 1}}, request=request
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handle)), requests


# ── NotificationService: formatting ──────────────────────────────

def test_format_message_includes_category_and_fields():
    text = NotificationService.format_message(
        "incoming_email",
        company="Acme s.r.o.",
        contact="Jana Novakova",
        subject="Nabidka spoluprace",
        summary="Potencialni zakaznik zada o nabidku.",
        reason="Vyjadril genuinni zajem o spolupraci.",
        next_action="Zkontrolovat a odpovedet do 24 hodin.",
        reference="conv-123",
    )
    assert "Kategorie: D\u016fle\u017eit\u00fd p\u0159\u00edchoz\u00ed e-mail" in text
    assert "Společnost: Acme s.r.o." in text
    assert "Kontakt: Jana Novakova" in text
    assert "P\u0159edm\u011bt: Nabidka spoluprace" in text
    assert "Shrnut\u00ed: Potencialni zakaznik zada o nabidku." in text
    assert "Pro\u010d je nutn\u00e1 pozornost: Vyjadril genuinni zajem o spolupraci." in text
    assert "Doporu\u010den\u00fd dal\u0161\u00ed krok: Zkontrolovat a odpovedet do 24 hodin." in text
    assert "Odkaz: conv-123" in text


def test_format_message_human_intervention_category():
    text = NotificationService.format_message(
        "human_intervention",
        subject="Legal question",
        summary="Dotaz na GDPR a podminky smlouvy.",
        reason="Pravni otazka vyzaduje lidsky posudek.",
        next_action="Prenest lidskemu operatorovi.",
        reference="conv-456",
    )
    assert "Kategorie: Vyžaduje lidský zásah" in text


def test_format_message_no_pii_or_credentials():
    text = NotificationService.format_message(
        "operational_failure",
        subject="IMAP sync failed",
        summary="Synchronizace selhala.",
        reason="Konfigurace je neplatna.",
        next_action="Zkontrolovat nastaveni.",
        reference="imap-fail-1",
    )
    lowered = text.lower()
    for banned in ("smtp", "password", "token", "api key", "secret", "credential"):
        assert banned not in lowered


def test_format_message_truncates_long_content():
    text = NotificationService.format_message(
        "incoming_email", summary="x" * 4000,
    )
    assert len(text) <= 3520
    assert "(zkráceno)" in text or "\u2026 (zkráceno)" in text


# ── NotificationService: event -> category mapping ───────────────

def test_event_to_category_mapping():
    assert CATEGORY_BY_EVENT["outbox_pending"] == "pending_review"
    assert CATEGORY_BY_EVENT["needs_human"] == "human_intervention"
    assert CATEGORY_BY_EVENT["unknown_delivery"] == "operational_failure"
    assert CATEGORY_BY_EVENT["important_inbound_email"] == "incoming_email"
    assert CATEGORY_BY_EVENT["human_intervention"] == "human_intervention"
    assert CATEGORY_BY_EVENT["operational_failure"] == "operational_failure"
    assert CATEGORY_BY_EVENT["system_status"] == "system_status"


# ── NotificationService: dedup / cooldown ────────────────────────

@pytest.mark.asyncio
async def test_should_notify_first_time_is_true(tmp_path):
    state = StateManager(str(tmp_path / "rflow.db"))
    await state.init_db()
    service = NotificationService(state)
    assert await service.should_notify("needs_human", "conv-1") is True


@pytest.mark.asyncio
async def test_should_notify_suppressed_within_cooldown(tmp_path):
    state = StateManager(str(tmp_path / "rflow.db"))
    await state.init_db()
    service = NotificationService(state)
    assert await service.should_notify("needs_human", "conv-1") is True
    await service.record_sent("needs_human", "conv-1", "human_intervention")
    assert await service.should_notify("needs_human", "conv-1") is False


@pytest.mark.asyncio
async def test_should_notify_different_reference_not_suppressed(tmp_path):
    state = StateManager(str(tmp_path / "rflow.db"))
    await state.init_db()
    service = NotificationService(state)
    await service.record_sent("needs_human", "conv-1", "human_intervention")
    assert await service.should_notify("needs_human", "conv-2") is True


@pytest.mark.asyncio
async def test_should_notify_system_status_no_cooldown(tmp_path):
    state = StateManager(str(tmp_path / "rflow.db"))
    await state.init_db()
    service = NotificationService(state)
    assert COOLDOWN_SECONDS["system_status"] == 0
    await service.record_sent("system_status", "pause-all", "system_status")
    assert await service.should_notify("system_status", "pause-all") is True


@pytest.mark.asyncio
async def test_record_sent_persists(tmp_path):
    state = StateManager(str(tmp_path / "rflow.db"))
    await state.init_db()
    service = NotificationService(state)
    await service.record_sent("outbox_pending", "item-1", "pending_review", telegram_message_id=42)
    assert await service.should_notify("outbox_pending", "item-1") is False


# ── telegram: missing config ─────────────────────────────────────

def test_notify_operator_returns_false_when_not_configured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert asyncio.run(notify_operator("outbox_pending", "item_1")) is False


def test_require_telegram_config_raises_without_creds(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    with pytest.raises(TelegramConfigurationError):
        require_telegram_config()


# ── telegram: delivery failures ──────────────────────────────────

def test_telegram_api_failure_raises_delivery_error(monkeypatch):
    _set_creds(monkeypatch)
    client, _ = _mock_client(failures={0})

    async def send():
        await notify_operator("needs_human", "conv-1", client=client)

    with pytest.raises(TelegramDeliveryError):
        asyncio.run(send())


def test_telegram_delivery_error_does_not_leak_token(monkeypatch):
    _set_creds(monkeypatch)

    def handle(request):
        return httpx.Response(401, text=BOT_TOKEN, request=request)

    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await notify_operator("needs_human", "conv-1", client=client)

    with pytest.raises(TelegramDeliveryError) as exc:
        asyncio.run(send())
    assert BOT_TOKEN not in str(exc.value)


def test_telegram_timeout_is_delivery_failure(monkeypatch):
    _set_creds(monkeypatch)

    async def hang(*args, **kwargs):
        raise httpx.ConnectTimeout("timeout")

    async def send():
        async with httpx.AsyncClient() as client:
            client._send = hang  # type: ignore[attr-defined]
            await notify_operator("outbox_pending", "item_1", client=client)

    with pytest.raises(TelegramDeliveryError):
        asyncio.run(send())


# ── telegram: allowlist (unauthorized users) ─────────────────────

def test_allowlist_blocks_unauthorized_chat(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100999999")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "-100123456")

    assert asyncio.run(notify_operator("needs_human", "conv-1")) is False


def test_allowlist_allows_authorized_chat(monkeypatch):
    _set_creds(monkeypatch)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "-100123456,-100789012")

    client, _ = _mock_client()
    assert asyncio.run(notify_operator("needs_human", "conv-1", client=client)) is True


def test_allowlist_invalid_ids_raise(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "not-a-chat-id")
    from sellbird.integrations.telegram import _parse_allowlist
    with pytest.raises(TelegramConfigurationError):
        _parse_allowlist()


# ── rich text support ────────────────────────────────────────────

def test_notify_operator_with_rich_text(monkeypatch):
    _set_creds(monkeypatch)
    client, requests = _mock_client()

    rich_text = "R FLOW – upozornění pro operátora\nKategorie: D\u016fle\u017eit\u00fd p\u0159\u00edchoz\u00ed e-mail"

    async def send():
        return await notify_operator(
            "important_inbound_email", "conv-1", client=client, text=rich_text,
        )

    assert asyncio.run(send()) is True
    body = requests[0].read().decode()
    assert "D\u016fle\u017eit\u00fd p\u0159\u00edchoz\u00ed e-mail" in body


# ── state-level dedup integration ────────────────────────────────

@pytest.mark.asyncio
async def test_state_notify_operator_dedup_suppresses_repeat(tmp_path, monkeypatch):
    from sellbird.integrations import telegram as telegram_module

    _set_creds(monkeypatch)
    sent = []

    async def fake_notify(event, reference, *, client=None, text=None):
        sent.append((event, reference, text))
        return True

    monkeypatch.setattr(telegram_module, "notify_operator", fake_notify)

    state = StateManager(str(tmp_path / "rflow.db"))
    await state.init_db()

    from sellbird.state import _notify_operator

    # First call should send
    await _notify_operator("needs_human", "conv-1", state=state)
    assert len(sent) == 1

    # Immediate second call should be suppressed by dedup
    await _notify_operator("needs_human", "conv-1", state=state)
    assert len(sent) == 1  # still 1, suppressed


@pytest.mark.asyncio
async def test_state_notify_operator_rich_details(tmp_path, monkeypatch):
    from sellbird.integrations import telegram as telegram_module

    _set_creds(monkeypatch)
    texts = []

    async def fake_notify(event, reference, *, client=None, text=None):
        texts.append(text)
        return True

    monkeypatch.setattr(telegram_module, "notify_operator", fake_notify)

    state = StateManager(str(tmp_path / "rflow.db"))
    await state.init_db()

    from sellbird.state import _notify_operator

    await _notify_operator(
        "important_inbound_email", "conv-1", state=state,
        company="Acme s.r.o.", subject="Nabidka spoluprace",
        summary="Zajemce o spolupraci.", reason="Genuinni zajem.",
        next_action="Odpovedet do 24 hodin.",
    )
    assert len(texts) == 1
    assert "D\u016fle\u017eit\u00fd p\u0159\u00edchoz\u00ed e-mail" in texts[0]
    assert "Acme s.r.o." in texts[0]
    assert "Nabidka spoluprace" in texts[0]

