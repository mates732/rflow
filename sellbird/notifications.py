"""Telegram notification service for the operator.

Handles deduplication, cooldowns, and Czech-language message formatting
for R FLOW operator alerts. Never exposes credentials, API keys, or
full email contents. Built on top of sellbird.integrations.telegram.

This is a service layer on the existing Telegram delivery mechanism --
not a second notification system.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta

logger = logging.getLogger("sellbird.notifications")

# Cooldown window per event type (seconds). A repeated identical alert
# within this window is suppressed.
COOLDOWN_SECONDS: dict[str, int] = {
    "outbox_pending": 7200,        # 2 h per pending item
    "needs_human": 3600,           # 1 h per conversation
    "unknown_delivery": 1800,      # 30 min per delivery issue
    "important_inbound_email": 3600,  # 1 h per conversation
    "human_intervention": 1800,    # 30 min per conversation
    "operational_failure": 900,    # 15 min per failure type
    "system_status": 0,            # fires only on state change; no cooldown
}

# Event -> Telegram notification category
CATEGORY_BY_EVENT: dict[str, str] = {
    "outbox_pending": "pending_review",
    "needs_human": "human_intervention",
    "unknown_delivery": "operational_failure",
    "important_inbound_email": "incoming_email",
    "human_intervention": "human_intervention",
    "operational_failure": "operational_failure",
    "system_status": "system_status",
}

_CATEGORY_LABELS_CZ = {
    "incoming_email": "Důležitý příchozí e-mail",
    "human_intervention": "Vyžaduje lidský zásah",
    "operational_failure": "Operační selhání",
    "system_status": "Stav systému",
    "pending_review": "Čeká na schválení",
}


class NotificationService:
    """Send operator notifications via Telegram with dedup and cooldowns."""

    def __init__(self, state) -> None:
        self.state = state

    # ── dedup / cooldown ──────────────────────────────────────────

    async def should_notify(self, event: str, reference: str) -> bool:
        """Return True when the alert is not suppressed by dedup/cooldown.

        An alert is suppressed when the same (event, reference) pair was
        already sent within the event's cooldown window.
        """
        cooldown = COOLDOWN_SECONDS.get(event, 3600)
        if cooldown <= 0:
            return True
        cutoff = (datetime.now(UTC) - timedelta(seconds=cooldown)).isoformat()
        try:
            async with self.state._connect() as db:
                async with db.execute(
                    """SELECT 1 FROM sent_notifications
                       WHERE event = ? AND reference = ? AND sent_at > ?
                       LIMIT 1""",
                    (event, reference, cutoff),
                ) as cursor:
                    row = await cursor.fetchone()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "Notification dedup check failed (event=%s, reference=%s): %s",
                event, reference, exc,
            )
            return True
        return row is None

    async def record_sent(
        self,
        event: str,
        reference: str,
        category: str,
        telegram_message_id: int | None = None,
    ) -> None:
        """Persist that a notification was delivered."""
        notification_id = hashlib.sha256(
            f"{event}:{reference}:{datetime.now(UTC).isoformat()}".encode()
        ).hexdigest()
        try:
            async with self.state._connect() as db:
                await db.execute(
                    """INSERT INTO sent_notifications
                       (id, event, reference, category, sent_at, telegram_message_id)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        notification_id,
                        event,
                        reference,
                        category,
                        datetime.now(UTC).isoformat(),
                        telegram_message_id,
                    ),
                )
                await db.commit()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "Notification record failed (event=%s, reference=%s): %s",
                event, reference, exc,
            )

    # ── message formatting (Czech) ────────────────────────────────

    @staticmethod
    def format_message(
        category: str,
        *,
        company: str = "",
        contact: str = "",
        subject: str = "",
        summary: str = "",
        reason: str = "",
        next_action: str = "",
        reference: str = "",
    ) -> str:
        """Build a concise Czech Telegram notification.

        Never includes credentials, API keys, or full email contents.
        Only short excerpts or summaries are used.
        """
        lines: list[str] = [
            "R FLOW – upozornění pro operátora",
            f"Kategorie: {_CATEGORY_LABELS_CZ.get(category, category)}",
        ]
        if company:
            lines.append(f"Společnost: {company}")
        if contact:
            lines.append(f"Kontakt: {contact}")
        if subject:
            lines.append(f"Předmět: {subject}")
        if summary:
            lines.append(f"Shrnutí: {summary}")
        if reason:
            lines.append(f"Proč je nutná pozornost: {reason}")
        if next_action:
            lines.append(f"Doporučený další krok: {next_action}")
        if reference:
            lines.append(f"Odkaz: {reference}")
        text = "\n".join(lines)
        # Telegram limit is 4096 characters; keep well under for mobile.
        if len(text) > 3500:
            text = text[:3500] + "\n… (zkráceno)"
        return text

    # ── full pipeline ─────────────────────────────────────────────

    async def send(
        self,
        event: str,
        reference: str,
        *,
        category: str | None = None,
        company: str = "",
        contact: str = "",
        subject: str = "",
        summary: str = "",
        reason: str = "",
        next_action: str = "",
    ) -> bool:
        """Send a notification unless suppressed by dedup/cooldown.

        Returns True when the notification was sent (or suppressed by
        dedup), False on delivery failure.
        """
        category = category or CATEGORY_BY_EVENT.get(event, "system_status")
        try:
            if not await self.should_notify(event, reference):
                logger.debug(
                    "Notification suppressed by dedup/cooldown (event=%s, reference=%s)",
                    event, reference,
                )
                return True
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "Dedup check failed, sending anyway (event=%s, reference=%s): %s",
                event, reference, exc,
            )

        from sellbird.integrations.telegram import (
            TelegramConfigurationError,
            TelegramDeliveryError,
            notify_operator,
        )

        text = self.format_message(
            category,
            company=company,
            contact=contact,
            subject=subject,
            summary=summary,
            reason=reason,
            next_action=next_action,
            reference=reference,
        )

        try:
            ok = await notify_operator(event, reference, text=text)
        except (TelegramConfigurationError, TelegramDeliveryError) as exc:
            logger.error(
                "Operator notification failed (event=%s, reference=%s): %s",
                event, reference, exc,
            )
            return False

        if ok:
            await self.record_sent(event, reference, category)
        return ok
