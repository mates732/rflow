"""Telegram push notifications for the single operator; never sends email.

Push-only delivery via the Telegram Bot API sendMessage endpoint. No
polling, no webhook, no command handling -- Telegram is a notification
and monitoring interface, not a control channel.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import httpx

logger = logging.getLogger("sellbird.telegram")


class TelegramConfigurationError(RuntimeError):
    """Telegram notification credentials are missing or malformed."""


class TelegramDeliveryError(RuntimeError):
    """A Telegram notification could not be delivered."""


_EVENT_TEXT = {
    "outbox_pending": "An email draft is waiting for manual review.",
    "needs_human": "A conversation needs operator attention.",
    "unknown_delivery": (
        "Email delivery is ambiguous; manual reconciliation is required."
    ),
}
_REFERENCE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_BOT_TOKEN = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
_CHAT_ID = re.compile(r"^-?\d+$")
_API = "https://api.telegram.org"


def _parse_allowlist() -> set[str] | None:
    """Parse TELEGRAM_ALLOWED_CHAT_IDS (comma-separated numeric chat IDs).

    Returns an empty set when not configured -- fail closed: no chat is
    authorized unless explicitly listed. Returns a set of authorized IDs
    when configured.
    """
    raw = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
    if not raw:
        return set()
    ids = {part.strip() for part in raw.split(",") if part.strip()}
    invalid = [i for i in ids if not _CHAT_ID.fullmatch(i)]
    if invalid:
        raise TelegramConfigurationError(
            "TELEGRAM_ALLOWED_CHAT_IDS contains invalid chat IDs: "
            + ", ".join(sorted(invalid))
        )
    return ids


def _credentials() -> tuple[str, str] | None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token and not chat_id:
        return None
    if not _BOT_TOKEN.fullmatch(token) or not _CHAT_ID.fullmatch(chat_id):
        raise TelegramConfigurationError(
            "Set a valid TELEGRAM_BOT_TOKEN and numeric TELEGRAM_CHAT_ID."
        )
    return token, chat_id


def require_telegram_config() -> None:
    """Fail production dashboard startup unless operator alerts are configured.

    Requires both credentials and an explicit allowlist. Missing allowlist
    fails closed -- no operator notification would be authorized.
    """
    credentials = _credentials()
    if credentials is None:
        raise TelegramConfigurationError(
            "Production requires Telegram operator notifications."
        )
    allowlist = _parse_allowlist()
    if not allowlist:
        raise TelegramConfigurationError(
            "Production requires TELEGRAM_ALLOWED_CHAT_IDS to list at least "
            "one authorized operator chat ID."
        )


async def notify_operator(
    event: str,
    reference: str,
    *,
    client: httpx.AsyncClient | None = None,
    text: str | None = None,
) -> bool:
    """Send a Telegram operator alert; returns False when not configured.

    When ``text`` is provided it is sent verbatim (rich Czech content from
    the notification service). Otherwise a content-free alert is built from
    the event type -- no inbound message content, no PII.
    """
    credentials = _credentials()
    if credentials is None:
        return False

    allowlist = _parse_allowlist()
    if allowlist is not None:
        token, chat_id = credentials
        if chat_id not in allowlist:
            logger.warning(
                "Telegram chat %s is not in the operator allowlist; notification suppressed.",
                chat_id,
            )
            return False
    else:
        token, chat_id = credentials

    if text is None:
        if event not in _EVENT_TEXT or not _REFERENCE.fullmatch(str(reference or "")):
            raise ValueError("Unsupported Telegram notification event or reference.")
        text = f"R FLOW: {_EVENT_TEXT[event]}\nReference: {reference}"

    payload = {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
    }
    try:
        if client is None:
            response = await _post_notification(token, payload)
        else:
            response = await client.post(f"{_API}/bot{token}/sendMessage", json=payload)
        response.raise_for_status()
        result: Any = response.json()
    except (httpx.HTTPError, ValueError):
        raise TelegramDeliveryError("Telegram notification delivery failed.") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise TelegramDeliveryError("Telegram rejected the notification.")
    return True


async def _post_notification(token: str, payload: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=10) as client:
        return await client.post(f"{_API}/bot{token}/sendMessage", json=payload)
