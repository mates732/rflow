"""Centralized outbound email gateway — the single chokepoint for all
automated email leaving rFlow.

Every automated send (cold email, follow-up, auto-reply, warmup) MUST go
through SendGateway.send().  It enforces ten pre-send checks:

  1. ContactSuppression — REPLIED/UNSUBSCRIBED/BOUNCED/MANUALLY_SUPPRESSED/
     COMPLETED contacts are never emailed again (REPLIED is irreversible).
  2. IMAP health — must be HEALTHY; DEGRADED/STALE/DISCONNECTED/ERROR blocks.
  3. Conversation lock — one worker at a time per (conversation, sender).
  4. Idempotency key — same key never sends twice.
  5. Kill switch — rflow.yaml kill_switch blocks all sends.
  6. Stop-on-reply — contact who replied is suppressed before the SMTP call.
  7. Daily limit — atomic DailySendingGuard reservation (reserved+sending+
     sent for the Europe/Prague date against the 15/15/20/25/30 schedule),
     taken immediately before the provider call. Denial defers the outbox
     row back to 'approved'; no provider call is made.
  8. Send window — configured send_window (09:00–20:00 Prague).
  9. Outbox status — row must be 'sending' (claimed, not cancelled).
 10. Deterministic gate — banned phrases, length, links (gate.pre_send_check).
 11. First-touch (step-1 sequence only) — atomic global reservation per
     (environment, normalized email) across ALL campaigns; acquired
     before the daily reservation, released only if the provider was
     never called. Sent/uncertain outcomes block forever.

On block, the outbox row is marked failed/cancelled with a reason and an
observability event is emitted (FOLLOWUP_SEND_AUTHORIZED / BLOCKED_* /
CANCELLED_*).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

import aiosqlite

from rflow.daily_guard import DailySendingGuard
from rflow.first_touch import FirstTouchGuard
from rflow.recovery_policy import (
    ALLOW_CANARY,
    PAUSE_BOUNCE_GUARD,
    PAUSE_SOURCE_SETTING_KEY,
    classify_pause_source,
    evaluate_recovery_for_prospect,
)
from rflow.gate import pre_send_check
from rflow.outbound_ledger import OutboundLedger
from rflow.integrations.mail_provider import MailProvider, SendResult
from rflow.state import MAYBE_SENT_PREFIX, StateManager

logger = logging.getLogger("rflow.send_gateway")


class IMAPHealth(str, Enum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    STALE = "STALE"
    DISCONNECTED = "DISCONNECTED"
    ERROR = "ERROR"


class SendDecision(str, Enum):
    AUTHORIZED = "AUTHORIZED"
    BLOCKED_SUPPRESSED = "BLOCKED_SUPPRESSED"
    BLOCKED_IMAP_HEALTH = "BLOCKED_IMAP_HEALTH"
    BLOCKED_CONVERSATION_LOCK = "BLOCKED_CONVERSATION_LOCK"
    BLOCKED_IDEMPOTENCY = "BLOCKED_IDEMPOTENCY"
    BLOCKED_KILL_SWITCH = "BLOCKED_KILL_SWITCH"
    BLOCKED_DAILY_LIMIT = "BLOCKED_DAILY_LIMIT"
    BLOCKED_FOLLOWUP_EARLY = "BLOCKED_FOLLOWUP_EARLY"
    BLOCKED_SEND_WINDOW = "BLOCKED_SEND_WINDOW"
    BLOCKED_OUTBOX_STATUS = "BLOCKED_OUTBOX_STATUS"
    BLOCKED_GATE = "BLOCKED_GATE"
    BLOCKED_DUPLICATE_FIRST_TOUCH = "BLOCKED_DUPLICATE_FIRST_TOUCH"
    CANCELLED_OUTBOX = "CANCELLED_OUTBOX"


@dataclass
class SendResultEnvelope:
    decision: SendDecision
    ok: bool
    message_id: str = ""
    thread_ref: str = ""
    error: str = ""
    reason: str = ""
    observability_event: str = ""
    uncertain: bool = False


class SendGateway:
    """Single outbound gateway for all automated email.

    Wraps provider.send_email() with mandatory pre-send checks.  Construct
    once per process and share across all senders (Sender, warmup, etc.).
    """

    def __init__(
        self,
        state: StateManager,
        config: Any,
        provider: MailProvider | None = None,
        daily_guard: DailySendingGuard | None = None,
        first_touch_guard: FirstTouchGuard | None = None,
    ):
        self.state = state
        self.config = config
        self.provider = provider
        self._sent_idempotency_keys: set[str] = set()
        self._guard_unavailable = False
        if daily_guard is not None:
            self.daily_guard = daily_guard
        else:
            try:
                self.daily_guard = DailySendingGuard(state, config=config)
            except Exception:
                logger.warning("send gateway: daily guard unavailable; sends will fail closed",
                               exc_info=True)
                self.daily_guard = None  # type: ignore[assignment]
                self._guard_unavailable = True
        try:
            self.outbound_ledger = OutboundLedger(state)
        except Exception:
            logger.warning("send gateway: outbound ledger unavailable; reconcile will backfill",
                           exc_info=True)
            self.outbound_ledger = None  # type: ignore[assignment]
        self._first_touch_unavailable = False
        if first_touch_guard is not None:
            self.first_touch_guard = first_touch_guard
        else:
            try:
                self.first_touch_guard = FirstTouchGuard(state)
            except Exception:
                logger.warning(
                    "send gateway: first-touch guard unavailable; "
                    "step-1 sends will fail closed", exc_info=True)
                self.first_touch_guard = None  # type: ignore[assignment]
                self._first_touch_unavailable = True

    def _send_window_clock(self) -> tuple[str, str]:
        window = getattr(getattr(getattr(self.config, "channels", None), "email", None),
                         "send_window", None)
        start = getattr(window, "start", None) or "09:00"
        end = getattr(window, "end", None) or "20:00"
        return str(start), str(end)

    # ── configuration ──

    def set_provider(self, provider: MailProvider | None) -> None:
        self.provider = provider

    async def _current_imap_health(self) -> IMAPHealth:
        """Read the cached IMAP health from the state database."""
        try:
            value = await self.state.get_imap_health()
            return IMAPHealth(value)
        except ValueError:
            return IMAPHealth.HEALTHY

    # ── the single send entry point ──

    async def send(
        self,
        to_email: str,
        subject: str,
        body: str,
        *,
        conversation_id: str = "",
        sender_email: str = "",
        idempotency_key: str = "",
        thread_ref: str = "",
        in_reply_to: str = "",
        outbox_id: str = "",
        kind: str = "sequence",
        step: int = 1,
        headers: list[tuple[str, str]] | None = None,
        extra: dict[str, Any] | None = None,
        provider: MailProvider | None = None,
    ) -> SendResultEnvelope:
        """Send one email through all ten pre-send checks.

        Returns a SendResultEnvelope with the decision and outcome.
        The caller must never call provider.send_email() directly.

        `provider` overrides the gateway's configured provider for this
        single send (used by tests that inject a fake provider).
        """
        send_provider = provider or self.provider
        norm_to = (to_email or "").strip().lower()
        norm_sender = (sender_email or "").strip().lower()
        extra = extra or {}
        # Avoid passing headers both explicitly and via **extra.
        extra = {k: v for k, v in extra.items() if k != "headers"}
        headers = headers or []

        # ── Check 0: operator/bounce pause (DB kill switch) ──
        # The `sending_paused` setting (bounce guard, manual pause,
        # dashboard) gates EVERY production path through the gateway —
        # autonomous sender, warmup, and manual campaigns alike.
        # Fails closed if the setting cannot be read. The outbox row is
        # deferred (not failed): resuming needs explicit operator action.
        #
        # Controlled Recovery (v66): the ONLY exception is a narrow
        # canary branch — pause provably BOUNCE_GUARD-originated, a
        # valid operator authorization exists, this prospect is on its
        # allowlist, gate/verification/suppression/first-touch facts
        # pass (recovery_policy), step-1 cold mail only. The budget is
        # consumed atomically in the daily reservation below; every
        # other check still runs. Manual/dashboard/compliance/security
        # or unattributed pauses can never enter this branch.
        canary_authorization: dict | None = None
        canary_prospect_id = ""
        canary_reservation_id = ""

        async def _canary_revoke(reason: str) -> None:
            if not canary_authorization:
                return
            try:
                await self.state.revoke_canary_authorization(
                    str(canary_authorization.get("id") or ""), reason=reason,
                    operator="system",
                    created_at=datetime.now(UTC).isoformat())
            except Exception as exc:
                logger.warning(f"send gateway: canary revoke failed ({reason}): {exc}")

        try:
            paused_reason = await self.state.get_setting("sending_paused")
        except Exception:
            paused_reason = "sending_paused state unavailable (fail closed)"
        if paused_reason:
            canary_ok = False
            if kind in ("sequence", "first_email") and step == 1:
                try:
                    stored_source = (
                        await self.state.get_setting(PAUSE_SOURCE_SETTING_KEY) or ""
                    )
                except Exception:
                    stored_source = ""
                if classify_pause_source(paused_reason, stored_source) == PAUSE_BOUNCE_GUARD:
                    auth = None
                    try:
                        auth = await self.state.get_active_canary_authorization()
                    except Exception:
                        auth = None
                    if auth:
                        cprospect = None
                        try:
                            cprospect = await self.state.get_prospect_by_email(norm_to)
                        except Exception:
                            cprospect = None
                        if cprospect is not None and cprospect != "lookup_failed":
                            decision = await evaluate_recovery_for_prospect(
                                self.state, auth, cprospect)
                            if decision.get("decision") == ALLOW_CANARY:
                                canary_ok = True
                                canary_authorization = auth
                                canary_prospect_id = str(
                                    getattr(cprospect, "id", "")
                                    or (cprospect.get("id") if isinstance(cprospect, dict) else "")
                                )
                                logger.warning(
                                    "send gateway: CANARY branch admitted "
                                    f"auth={auth.get('id')} prospect={canary_prospect_id} "
                                    f"(historical metric unchanged: "
                                    f"{(decision.get('metric') or {}).get('bounces')}/"
                                    f"{(decision.get('metric') or {}).get('sent')})"
                                )
                            else:
                                logger.warning(
                                    "send gateway: canary denied: "
                                    + "; ".join(decision.get("reasons") or [])[:300])
            if not canary_ok:
                await self._defer_outbox_daily_limit(
                    outbox_id,
                    f"waiting: sending paused — {str(paused_reason)[:160]}")
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_KILL_SWITCH,
                    ok=False,
                    error=f"sending paused: {paused_reason}",
                    reason="sending_paused",
                    observability_event="BLOCKED_KILL_SWITCH",
                )

        # ── Check 0b: verified-address gate (cold sends only) ──
        # First/follow-up outreach may go only to addresses whose
        # verification state is 'verified' (MX exists + verifier passed).
        # Risky/guess/invalid/unknown/unverifiable = blocked, regardless
        # of sender-side staging checks — this is the last line covering
        # manual, autonomous, warmup-adjacent and legacy paths alike.
        # Replies (answering inbound mail) and warmup are exempt.
        # Fail closed when the prospect lookup itself errors; a missing
        # prospect row (adhoc/internal sends) keeps prior behaviour.
        if kind in ("sequence", "followup"):
            try:
                _prospect = await self.state.get_prospect_by_email(norm_to)
            except Exception:
                _prospect = "lookup_failed"
            _estatus = (
                str(getattr(_prospect, "email_status", "") or "")
                if _prospect not in (None, "lookup_failed") else None
            )
            prospect_status = (
                str(_prospect.get("email_status") or "")
                if isinstance(_prospect, dict) else _estatus
            )
            if _prospect == "lookup_failed" or (
                _prospect is not None and prospect_status != "verified"
            ):
                await self._defer_outbox_daily_limit(
                    outbox_id,
                    "waiting: recipient address not verified "
                    f"(email_status={prospect_status or 'lookup_failed'})")
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_GATE,
                    ok=False,
                    error=("recipient address is not verified "
                           f"(email_status={prospect_status or 'lookup_failed'}); "
                           "risky/unverifiable addresses are never sent"),
                    reason="unverified_email",
                    observability_event="BLOCKED_GATE",
                )

        # ── Check 1: ContactSuppression (REPLIED is irreversible) ──
        # A genuine conversational reply (kind="reply") to a contact who
        # replied is the one exception to the REPLIED state: the follow-up
        # *sequence* stays blocked by the durable followup_suppressed flag
        # (Check 6b) and the daily guard, but answering their message is
        # legitimate. UNSUBSCRIBED/BOUNCED/UNCERTAIN/etc. block even replies.
        if await self.state.is_contact_suppressed(norm_to):
            state_row = await self.state.get_contact_suppression(norm_to)
            state_val = state_row["state"] if state_row else "UNKNOWN"
            if not (kind == "reply" and state_val == "REPLIED"):
                reason = state_row.get("reason", "") if state_row else ""
                await self._fail_outbox(outbox_id, "contact_suppressed", reason)
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_SUPPRESSED,
                    ok=False,
                    error=f"contact {norm_to} is {state_val}: {reason}",
                    reason=state_val,
                    observability_event="BLOCKED_SUPPRESSED",
                )

        # ── Check 2: IMAP health ──
        imap_health = await self._current_imap_health()
        if imap_health not in (IMAPHealth.HEALTHY,):
            await self._fail_outbox(outbox_id, "imap_health", imap_health.value)
            return SendResultEnvelope(
                decision=SendDecision.BLOCKED_IMAP_HEALTH,
                ok=False,
                error=f"IMAP health is {imap_health.value}; not sending",
                reason=imap_health.value,
                observability_event="BLOCKED_IMAP_HEALTH",
            )

        # ── Check 3: Conversation lock ──
        lock_token = ""
        if conversation_id:
            lock_token = await self.state.acquire_conversation_lock(
                conversation_id, norm_sender, ttl_seconds=300)
            if not lock_token:
                await self._fail_outbox(outbox_id, "conversation_locked", conversation_id)
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_CONVERSATION_LOCK,
                    ok=False,
                    error=f"conversation {conversation_id} is locked by another worker",
                    reason=conversation_id,
                    observability_event="BLOCKED_CONVERSATION_LOCK",
                )

        try:
            # ── Check 4: Idempotency key ──
            if idempotency_key:
                if idempotency_key in self._sent_idempotency_keys:
                    await self._fail_outbox(outbox_id, "duplicate_idempotency_key", idempotency_key)
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_IDEMPOTENCY,
                        ok=False,
                        error=f"idempotency key already sent: {idempotency_key}",
                        reason=idempotency_key,
                        observability_event="BLOCKED_IDEMPOTENCY",
                    )
                # Also check the DB for previously sent with this key
                already = await self._idempotency_key_sent(idempotency_key)
                if already:
                    self._sent_idempotency_keys.add(idempotency_key)
                    await self._fail_outbox(outbox_id, "duplicate_idempotency_key", idempotency_key)
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_IDEMPOTENCY,
                        ok=False,
                        error=f"idempotency key already sent (DB): {idempotency_key}",
                        reason=idempotency_key,
                        observability_event="BLOCKED_IDEMPOTENCY",
                    )

            # ── Check 5: Kill switch ──
            if await self._kill_switch_active():
                await self._fail_outbox(outbox_id, "kill_switch", "rflow.yaml kill_switch=1")
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_KILL_SWITCH,
                    ok=False,
                    error="kill switch is active; no sends allowed",
                    reason="kill_switch",
                    observability_event="BLOCKED_KILL_SWITCH",
                )

            # ── Check 6: Stop-on-reply (redundant with Check 1 but explicit) ──
            if kind != "reply" and await self.state.is_contact_replied(norm_to):
                await self._fail_outbox(outbox_id, "stop_on_reply", "contact already replied")
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_SUPPRESSED,
                    ok=False,
                    error=f"contact {norm_to} already replied; stop-on-reply",
                    reason="replied",
                    observability_event="BLOCKED_STOP_ON_REPLY",
                )

            # ── Check 6b: durable follow-up suppression (v60) ──
            # Automated follow-ups (kind=followup or step>1, except genuine
            # conversation replies) are blocked by the persisted flag even
            # if the suppression state row is ACTIVE for any reason.
            if kind == "followup" or (step > 1 and kind != "reply"):
                try:
                    followup_suppressed = await self.state.is_followup_suppressed(norm_to)
                except AttributeError:
                    followup_suppressed = await self.state.is_contact_suppressed(norm_to)
                if followup_suppressed:
                    await self._fail_outbox(outbox_id, "followup_suppressed",
                                            "contact replied/suppressed; follow-up blocked")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_SUPPRESSED,
                        ok=False,
                        error=f"contact {norm_to} is follow-up suppressed; stop-on-reply",
                        reason="followup_suppressed",
                        observability_event="BLOCKED_FOLLOWUP_SUPPRESSED",
                    )

            # ── Check 6c: four-business-day follow-up eligibility (v62) ──
            # When a persisted schedule exists for this contact, no
            # automated follow-up may go out before its calculated
            # eligibility moment (4 Czech business days after the actual
            # first outreach send, adjusted to the sending window).
            if kind == "followup" or (step > 1 and kind != "reply"):
                schedule = None
                get_schedule = getattr(self.state, "get_followup_schedule", None)
                if get_schedule is not None:
                    try:
                        schedule = await get_schedule(norm_to)
                    except Exception:
                        schedule = None
                eligible_raw = (schedule or {}).get("calculated_followup_eligible_at") or ""
                if schedule and not eligible_raw and str(schedule.get("followup_status") or "") == "deferred":
                    await self._defer_outbox_daily_limit(
                        outbox_id,
                        "waiting: follow-up schedule deferred ("
                        f"{schedule.get('delay_reason') or 'eligibility unknown'})")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_FOLLOWUP_EARLY,
                        ok=False,
                        error=("follow-up schedule deferred: "
                               f"{schedule.get('delay_reason') or 'eligibility unknown'}"),
                        reason="followup_deferred",
                        observability_event="BLOCKED_FOLLOWUP_EARLY",
                    )
                if eligible_raw:
                    eligible_text = str(eligible_raw).replace("Z", "+00:00")
                    try:
                        eligible_at = datetime.fromisoformat(eligible_text)
                    except ValueError:
                        eligible_at = None
                    if eligible_at is not None:
                        if eligible_at.tzinfo is None:
                            eligible_at = eligible_at.replace(tzinfo=UTC)
                        if datetime.now(UTC) < eligible_at:
                            await self._defer_outbox_daily_limit(
                                outbox_id,
                                f"waiting: follow-up eligible at {eligible_at.isoformat()} "
                                f"(4 Czech business days after first outreach)"
                                if outbox_id else "follow-up not yet eligible")
                            return SendResultEnvelope(
                                decision=SendDecision.BLOCKED_FOLLOWUP_EARLY,
                                ok=False,
                                error=(f"follow-up not eligible until "
                                       f"{eligible_at.isoformat()} (Europe/Prague schedule)"),
                                reason="followup_not_eligible",
                                observability_event="BLOCKED_FOLLOWUP_EARLY",
                            )

            # ── Check 7 (daily limit) is enforced atomically below, after
            # the outbox/gate checks and immediately before the provider
            # call, via DailySendingGuard.try_reserve(). ──

            # ── Check 8: Send window ──
            if kind in ("sequence", "followup") and not await self._in_send_window():
                await self._fail_outbox(outbox_id, "send_window", "outside configured send window")
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_SEND_WINDOW,
                    ok=False,
                    error="outside configured send window",
                    reason="send_window",
                    observability_event="BLOCKED_SEND_WINDOW",
                )

            # ── Check 9: Outbox status ──
            outbox_campaign_id = ""
            outbox_prospect_id = ""
            if outbox_id:
                current = await self.state.get_outbox_item(outbox_id)
                if not current or current["status"] != "sending":
                    await self._fail_outbox(outbox_id, "outbox_status",
                                            current["status"] if current else "missing")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_OUTBOX_STATUS,
                        ok=False,
                        error=f"outbox item {outbox_id} not in 'sending' status",
                        reason=current["status"] if current else "missing",
                        observability_event="BLOCKED_OUTBOX_STATUS",
                    )
                try:
                    outbox_campaign_id = str(current.get("campaign_id") or "")
                    outbox_prospect_id = str(current.get("prospect_id") or "")
                except Exception:
                    pass

            # ── Check 10: Deterministic pre-send gate ──
            gate = pre_send_check(subject=subject, body=body, to_email=norm_to)
            if not gate.ok:
                await self._fail_outbox(outbox_id, "pre_send_gate", "; ".join(gate.reasons))
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_GATE,
                    ok=False,
                    error=f"pre-send gate: {'; '.join(gate.reasons)}",
                    reason="; ".join(gate.reasons),
                    observability_event="BLOCKED_GATE",
                )

            # ── All checks passed: send via provider ──
            if send_provider is None:
                error = "no mail provider configured"
                await self._fail_outbox(outbox_id, "no_provider", error)
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_OUTBOX_STATUS,
                    ok=False,
                    error=error,
                    reason="no_provider",
                    observability_event="BLOCKED_NO_PROVIDER",
                )

            # ── Check 11: global first-touch reservation (step-1 only) ──
            # Exactly one initial outreach per (environment, normalized
            # email) across ALL campaigns. Acquired BEFORE the daily
            # reservation; released only while still 'reserved' (i.e.
            # the provider was provably never called). Any provider
            # outcome below moves the row to a terminal state.
            is_first_touch = kind in ("sequence", "first_email") and step == 1
            first_reservation_id = ""

            async def _release_first_touch() -> None:
                if first_reservation_id and self.first_touch_guard is not None:
                    try:
                        await asyncio.to_thread(
                            self.first_touch_guard.release, first_reservation_id)
                    except Exception as exc:
                        logger.warning(
                            f"send gateway: first-touch release failed: {exc}")

            if is_first_touch:
                if self.first_touch_guard is None or self._first_touch_unavailable:
                    if outbox_id:
                        await self._defer_outbox_daily_limit(
                            outbox_id, "first-touch guard unavailable")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_DUPLICATE_FIRST_TOUCH,
                        ok=False,
                        error="first-touch guard unavailable; deferred without sending",
                        reason="first_touch_unavailable",
                        observability_event="BLOCKED_DUPLICATE_FIRST_TOUCH",
                    )
                try:
                    acquired = await asyncio.to_thread(
                        self.first_touch_guard.acquire, norm_to,
                        campaign_id=str(extra.get("campaign_id")
                                        or outbox_campaign_id or ""),
                        outbox_id=outbox_id or "",
                        idempotency_key=idempotency_key or "",
                        contact_id=str(extra.get("contact_id")
                                       or extra.get("prospect_id")
                                       or outbox_prospect_id or ""))
                except Exception as exc:
                    logger.warning(f"send gateway: first-touch acquire failed: {exc}")
                    if outbox_id:
                        await self._defer_outbox_daily_limit(
                            outbox_id, "first-touch guard unavailable")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_DUPLICATE_FIRST_TOUCH,
                        ok=False,
                        error=f"first-touch guard unavailable; deferred without sending: {exc}",
                        reason="first_touch_unavailable",
                        observability_event="BLOCKED_DUPLICATE_FIRST_TOUCH",
                    )
                if not acquired.allowed:
                    await self._fail_outbox(
                        outbox_id, "duplicate_first_touch",
                        f"first touch already {acquired.state} ({acquired.reason}) "
                        f"campaign={acquired.existing_campaign_id or '?'} "
                        f"outbox={acquired.existing_outbox_id or '?'}")
                    try:
                        await self.state.log_action(
                            action_type="first_touch_blocked", agent="send_gateway",
                            details={
                                "to_email": norm_to,
                                "state": acquired.state,
                                "reason": acquired.reason,
                                "existing_campaign_id": acquired.existing_campaign_id,
                                "existing_outbox_id": acquired.existing_outbox_id,
                                "attempted_campaign_id": str(
                                    extra.get("campaign_id") or outbox_campaign_id or ""),
                                "attempted_outbox_id": outbox_id or "",
                            })
                    except Exception as log_exc:
                        logger.warning(
                            f"send gateway: first_touch_blocked log failed: {log_exc}")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_DUPLICATE_FIRST_TOUCH,
                        ok=False,
                        error=(f"duplicate first touch for {norm_to}: "
                               f"already {acquired.state} ({acquired.reason})"),
                        reason=acquired.reason or "duplicate_first_touch",
                        observability_event="BLOCKED_DUPLICATE_FIRST_TOUCH",
                    )
                first_reservation_id = acquired.reservation_id

            # ── Check 7: atomic daily reservation, immediately before the
            # provider call. Counts reserved+sending+sent for the Prague
            # date under the 15/15/20/25/30 hard schedule. ──
            reservation_id = ""
            event_id = ""
            if self.daily_guard is None or self._guard_unavailable:
                # Fail closed: no atomic hard-limit enforcement, no send.
                await _release_first_touch()
                if outbox_id:
                    await self._defer_outbox_daily_limit(outbox_id, "daily guard unavailable")
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_DAILY_LIMIT,
                    ok=False,
                    error="daily send guard unavailable; deferred without sending",
                    reason="daily_limit",
                    observability_event="BLOCKED_DAILY_LIMIT",
                )
            if self.daily_guard is not None:
                reserve_kwargs: dict = {}
                if canary_authorization:
                    reserve_kwargs = {
                        "canary_authorization_id": str(canary_authorization.get("id") or ""),
                        "canary_prospect_id": canary_prospect_id,
                        "canary_max_total": int(canary_authorization.get("max_messages") or 0),
                        "canary_max_daily": int(canary_authorization.get("max_daily_messages") or 0),
                    }
                try:
                    reservation = await asyncio.to_thread(
                        self.daily_guard.try_reserve,
                        norm_to, to_email=norm_to, outbox_id=outbox_id or "",
                        idempotency_key=idempotency_key or "", kind=kind, step=step,
                        **reserve_kwargs)
                except Exception as exc:  # guard DB unavailable: fail closed only for real sends with a DB
                    logger.warning(f"send gateway: daily reserve failed: {exc}")
                    reservation = None
                if reservation is None:
                    # Fail closed when a guard is configured but broken:
                    # defer rather than risk breaching the hard maximum.
                    await _release_first_touch()
                    if outbox_id:
                        await self._defer_outbox_daily_limit(outbox_id, "daily guard unavailable")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_DAILY_LIMIT,
                        ok=False,
                        error="daily send guard unavailable; deferred without sending",
                        reason="daily_limit",
                        observability_event="BLOCKED_DAILY_LIMIT",
                    )
                if not reservation.allowed:
                    await _release_first_touch()
                    if getattr(reservation, "reason", "") == "canary_limit":
                        if outbox_id:
                            await self._defer_outbox_daily_limit(
                                outbox_id, "waiting: canary budget exhausted")
                        return SendResultEnvelope(
                            decision=SendDecision.BLOCKED_DAILY_LIMIT,
                            ok=False,
                            error="canary budget exhausted (max 3 total, 1/Prague day)",
                            reason="canary_limit",
                            observability_event="BLOCKED_DAILY_LIMIT",
                        )
                    if reservation.existing and reservation.state in ("sent", "sending"):
                        await self._fail_outbox(outbox_id, "duplicate_idempotency_key",
                                                idempotency_key or reservation.reservation_id)
                        return SendResultEnvelope(
                            decision=SendDecision.BLOCKED_IDEMPOTENCY,
                            ok=False,
                            error=(f"idempotency key already {reservation.state}: "
                                   f"{idempotency_key or reservation.reservation_id}"),
                            reason=idempotency_key or reservation.reservation_id,
                            observability_event="BLOCKED_IDEMPOTENCY",
                        )
                    if outbox_id:
                        await self._defer_outbox_daily_limit(
                            outbox_id,
                            f"waiting: daily limit reached ({reservation.limit} on "
                            f"{reservation.prague_date}, Europe/Prague)")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_DAILY_LIMIT,
                        ok=False,
                        error=(f"daily send limit reached ({reservation.used}/"
                               f"{reservation.limit} on {reservation.prague_date} Europe/Prague)"),
                        reason="daily_limit",
                        observability_event="BLOCKED_DAILY_LIMIT",
                    )
                reservation_id = reservation.reservation_id or ""
                canary_reservation_id = getattr(reservation, "canary_reservation_id", "") or ""
                if reservation_id:
                    await asyncio.to_thread(self.daily_guard.mark_sending, reservation_id)
                if canary_authorization:
                    if not canary_reservation_id and reservation_id:
                        try:
                            _crow = await asyncio.to_thread(
                                self.daily_guard.get_canary_reservation_for_daily,
                                reservation_id)
                            canary_reservation_id = str((_crow or {}).get("id") or "")
                        except Exception:
                            canary_reservation_id = ""
                    _canary_sending = False
                    if canary_reservation_id:
                        try:
                            _canary_sending = await asyncio.to_thread(
                                self.daily_guard.canary_mark_sending, canary_reservation_id)
                        except Exception as exc:
                            logger.warning(f"send gateway: canary mark_sending failed: {exc}")
                    if not _canary_sending:
                        # Canary budget could not be claimed atomically:
                        # fail closed, release daily + first-touch (provider
                        # provably never called), defer the outbox row.
                        if reservation_id:
                            try:
                                await asyncio.to_thread(
                                    self.daily_guard.release, reservation_id,
                                    failure_certainty="definite", uncertain=False)
                            except Exception:
                                pass
                        if canary_reservation_id:
                            try:
                                await asyncio.to_thread(
                                    self.daily_guard.canary_release_pre_provider,
                                    canary_reservation_id)
                            except Exception:
                                pass
                        await _release_first_touch()
                        if outbox_id:
                            await self._defer_outbox_daily_limit(
                                outbox_id, "canary guard unavailable")
                        return SendResultEnvelope(
                            decision=SendDecision.BLOCKED_DAILY_LIMIT,
                            ok=False,
                            error="canary guard unavailable; deferred without sending",
                            reason="canary_limit",
                            observability_event="BLOCKED_DAILY_LIMIT",
                        )

            # First-touch: 'reserved' -> 'sending' immediately before the
            # provider call. From here on the row can never be deleted:
            # every provider outcome is terminal (or an atomic
            # re-acquire after a definite failure).
            if is_first_touch and first_reservation_id and self.first_touch_guard is not None:
                try:
                    ft_sending = await asyncio.to_thread(
                        self.first_touch_guard.mark_sending, first_reservation_id)
                except Exception as exc:
                    logger.warning(f"send gateway: first-touch mark_sending failed: {exc}")
                    ft_sending = False
                if not ft_sending:
                    if reservation_id and self.daily_guard is not None:
                        try:
                            await asyncio.to_thread(
                                self.daily_guard.release, reservation_id,
                                failure_certainty="definite", uncertain=False)
                        except Exception:
                            pass
                    if canary_reservation_id:
                        try:
                            await asyncio.to_thread(
                                self.daily_guard.canary_release_pre_provider,
                                canary_reservation_id)
                        except Exception:
                            pass
                    await _release_first_touch()
                    if outbox_id:
                        await self._defer_outbox_daily_limit(
                            outbox_id, "first-touch guard unavailable")
                    return SendResultEnvelope(
                        decision=SendDecision.BLOCKED_DUPLICATE_FIRST_TOUCH,
                        ok=False,
                        error="first-touch guard unavailable; deferred without sending",
                        reason="first_touch_unavailable",
                        observability_event="BLOCKED_DUPLICATE_FIRST_TOUCH",
                    )

            # ── Outbound ledger (v61): record the attempt BEFORE the
            # provider call. If this write fails, reconciliation rebuilds
            # the event from the daily reservation + outbox row. ──
            if self.outbound_ledger is not None:
                try:
                    campaign_id = str(extra.get("campaign_id") or outbox_campaign_id or "")
                    event_id = await asyncio.to_thread(
                        self.outbound_ledger.create_event,
                        normalized_email=norm_to, email_type=kind,
                        sequence_number=step, subject=subject, body=body,
                        contact_id=str(extra.get("contact_id")
                                       or extra.get("prospect_id")
                                       or outbox_prospect_id or ""),
                        campaign_id=campaign_id,
                        campaign_name=str(extra.get("campaign_name") or campaign_id),
                        message_id=outbox_id or "", outbox_id=outbox_id or "",
                        idempotency_key=idempotency_key or "",
                        daily_reservation_id=reservation_id, status="reserved")
                    if event_id:
                        await asyncio.to_thread(
                            self.outbound_ledger.mark_sending, event_id)
                except Exception as exc:
                    logger.warning(f"send gateway: outbound ledger create failed: {exc}")
                    event_id = ""

            try:
                result = await send_provider.send_email(
                    to_email, subject, body,
                    thread_ref=thread_ref,
                    in_reply_to=in_reply_to,
                    headers=headers,
                    **extra,
                )
            except Exception as exc:
                # Provider outcome unknown: the message may have been
                # accepted. Keep the daily slot consumed (sending) and
                # never allow an automatic retry.
                if reservation_id and self.daily_guard is not None:
                    await asyncio.to_thread(
                        self.daily_guard.release, reservation_id,
                        failure_certainty="uncertain", uncertain=True)
                if event_id and self.outbound_ledger is not None:
                    try:
                        await asyncio.to_thread(
                            self.outbound_ledger.mark_failed, event_id,
                            f"provider error: {exc}", uncertain=True)
                    except Exception as ledger_exc:
                        logger.warning(f"send gateway: ledger uncertain write failed: {ledger_exc}")
                if is_first_touch and first_reservation_id and self.first_touch_guard is not None:
                    try:
                        await asyncio.to_thread(
                            self.first_touch_guard.mark_uncertain,
                            first_reservation_id, f"provider error: {exc}")
                    except Exception as ft_exc:
                        logger.warning(f"send gateway: first-touch uncertain write failed: {ft_exc}")
                if canary_authorization and canary_reservation_id:
                    try:
                        await asyncio.to_thread(
                            self.daily_guard.canary_mark_uncertain, canary_reservation_id)
                    except Exception as exc2:
                        logger.warning(f"send gateway: canary uncertain write failed: {exc2}")
                    await _canary_revoke("uncertain_provider_outcome")
                error = f"{MAYBE_SENT_PREFIX}provider error: {exc}"
                await self._fail_outbox(outbox_id, "provider_uncertain", error)
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_OUTBOX_STATUS,
                    ok=False,
                    error=error,
                    reason="provider_uncertain",
                    observability_event="BLOCKED_PROVIDER_ERROR",
                    uncertain=True,
                )

            if result.ok:
                accepted_at = datetime.now(UTC)  # actual provider acceptance
                if reservation_id and self.daily_guard is not None:
                    await asyncio.to_thread(
                        self.daily_guard.mark_sent, reservation_id,
                        result.message_id or "")
                if canary_authorization and canary_reservation_id:
                    try:
                        await asyncio.to_thread(
                            self.daily_guard.canary_mark_sent,
                            canary_reservation_id, result.message_id or "")
                    except Exception as exc2:
                        logger.warning(f"send gateway: canary sent write failed: {exc2}")
                if is_first_touch and first_reservation_id and self.first_touch_guard is not None:
                    try:
                        await asyncio.to_thread(
                            self.first_touch_guard.mark_sent,
                            first_reservation_id, result.message_id or "",
                            daily_reservation_id=reservation_id)
                    except Exception as ft_exc:
                        logger.warning(f"send gateway: first-touch sent write failed: {ft_exc}")
                # Outbound ledger: sent (with the acceptance timestamp),
                # then persist the four-business-day schedule / mark the
                # follow-up schedule sent. Failures here are recoverable
                # via reconcile(); they must not un-send the email.
                if self.outbound_ledger is not None:
                    try:
                        if event_id:
                            await asyncio.to_thread(
                                self.outbound_ledger.mark_sent, event_id,
                                result.message_id or "", "", accepted_at)
                        window_start, window_end = self._send_window_clock()
                        if step == 1 and kind in ("sequence", "first_email"):
                            await asyncio.to_thread(
                                self.outbound_ledger.upsert_followup_schedule,
                                normalized_email=norm_to, first_sent_at=accepted_at,
                                contact_id=str(extra.get("contact_id")
                                               or extra.get("prospect_id") or ""),
                                campaign_id=str(extra.get("campaign_id") or ""),
                                first_message_id=outbox_id or "",
                                provider_message_id=result.message_id or "",
                                window_start=window_start, window_end=window_end)
                        elif kind == "followup" or (step > 1 and kind != "reply"):
                            await asyncio.to_thread(
                                self.outbound_ledger.mark_followup_schedule_sent, norm_to)
                    except Exception as exc:
                        logger.warning(f"send gateway: outbound ledger sent write failed: {exc}")
                # Record idempotency key
                if idempotency_key:
                    self._sent_idempotency_keys.add(idempotency_key)
                    await self._record_idempotency_key(idempotency_key, to_email, subject)
                # Mark outbox as sent
                if outbox_id:
                    await self.state.update_outbox_item(
                        outbox_id, status="sent",
                        sent_at=datetime.now(UTC).isoformat(),
                        message_id=result.message_id or "",
                    )
                # Durable per-contact communication state (v60), best effort:
                # a failed bookkeeping write must not un-send the email.
                try:
                    record_sent = getattr(self.state, "record_outbound_sent", None)
                    if record_sent is not None:
                        await record_sent(
                            norm_to,
                            contact_id=str(extra.get("contact_id")
                                           or extra.get("prospect_id") or ""),
                            kind=kind, step=step, thread_ref=thread_ref,
                            conversation_id=conversation_id,
                            message_id=result.message_id or "")
                except Exception as exc:
                    logger.warning(f"send gateway: record_outbound_sent failed: {exc}")
                return SendResultEnvelope(
                    decision=SendDecision.AUTHORIZED,
                    ok=True,
                    message_id=result.message_id or "",
                    thread_ref=getattr(result, "thread_ref", "") or "",
                    error="",
                    reason="",
                    observability_event="FOLLOWUP_SEND_AUTHORIZED",
                )
            else:
                error = result.error or "provider returned non-ok"
                uncertain = bool(getattr(result, "uncertain", False))
                if reservation_id and self.daily_guard is not None:
                    # Definite failure frees the slot; uncertain keeps it.
                    await asyncio.to_thread(
                        self.daily_guard.release, reservation_id,
                        failure_certainty="uncertain" if uncertain else "definite",
                        uncertain=uncertain)
                if event_id and self.outbound_ledger is not None:
                    try:
                        await asyncio.to_thread(
                            self.outbound_ledger.mark_failed, event_id, error,
                            uncertain=uncertain)
                    except Exception as ledger_exc:
                        logger.warning(f"send gateway: ledger failed write failed: {ledger_exc}")
                if is_first_touch and first_reservation_id and self.first_touch_guard is not None:
                    try:
                        if uncertain:
                            await asyncio.to_thread(
                                self.first_touch_guard.mark_uncertain,
                                first_reservation_id, error)
                        else:
                            await asyncio.to_thread(
                                self.first_touch_guard.mark_failed_definite,
                                first_reservation_id, error)
                    except Exception as ft_exc:
                        logger.warning(f"send gateway: first-touch failed write failed: {ft_exc}")
                if canary_authorization and canary_reservation_id:
                    try:
                        if uncertain:
                            await asyncio.to_thread(
                                self.daily_guard.canary_mark_uncertain,
                                canary_reservation_id)
                        else:
                            await asyncio.to_thread(
                                self.daily_guard.canary_mark_failed_definite,
                                canary_reservation_id)
                    except Exception as exc2:
                        logger.warning(f"send gateway: canary failed write failed: {exc2}")
                    await _canary_revoke(
                        "uncertain_provider_outcome" if uncertain else "provider_rejection")
                if uncertain:
                    await self._fail_outbox(
                        outbox_id, "provider_uncertain", MAYBE_SENT_PREFIX + error)
                else:
                    await self._fail_outbox(outbox_id, "provider_error", error)
                return SendResultEnvelope(
                    decision=SendDecision.BLOCKED_OUTBOX_STATUS,
                    ok=False,
                    error=error,
                    reason="provider_error",
                    observability_event="BLOCKED_PROVIDER_ERROR",
                    uncertain=uncertain,
                )

        finally:
            # Always release the conversation lock
            if lock_token and conversation_id:
                await self.state.release_conversation_lock(
                    conversation_id, norm_sender, lock_token)

    # ── internal helpers ──

    async def _fail_outbox(self, outbox_id: str, status: str, error: str) -> None:
        if not outbox_id:
            return
        try:
            await self.state.update_outbox_item(
                outbox_id, expected_status="sending", status="failed", error=error[:300])
        except Exception as e:
            logger.warning(f"send gateway: could not mark outbox {outbox_id} failed: {e}")

    async def _kill_switch_active(self) -> bool:
        try:
            from rflow.config import config as _cfg
            return bool(getattr(_cfg, "kill_switch", False))
        except Exception:
            return False

    async def _defer_outbox_daily_limit(self, outbox_id: str, error: str) -> None:
        """Return a claimed outbox row to 'approved' (deferred, not failed)."""
        if not outbox_id:
            return
        try:
            await self.state.update_outbox_item(
                outbox_id, expected_status="sending", status="approved",
                error=error[:300])
        except Exception as e:
            logger.warning(f"send gateway: could not defer outbox {outbox_id}: {e}")

    async def daily_stats(self) -> dict:
        """Current Europe/Prague daily-limit stats from the guard."""
        if self.daily_guard is None:
            return {}
        try:
            return await asyncio.to_thread(self.daily_guard.stats)
        except Exception:
            return {}

    async def first_touch_stats(self) -> dict:
        """First-touch reservation counts (v64) for status surfaces."""
        if self.first_touch_guard is None:
            return {"state": "unavailable"}
        try:
            return await asyncio.to_thread(self.first_touch_guard.stats)
        except Exception:
            return {"state": "error"}

    async def _daily_limit_exceeded(self, kind: str = "sequence") -> bool:
        """Compatibility helper: True when today's Prague quota is used up.

        The authoritative enforcement is the atomic reservation in send();
        this read-only check remains for callers/tests that probe it.
        """
        try:
            if self.daily_guard is None:
                return False
            stats = await asyncio.to_thread(self.daily_guard.stats)
            limit = int(stats.get("limit", 0) or 0)
            return limit > 0 and int(stats.get("used", 0)) >= limit
        except Exception:
            return False

    async def _in_send_window(self) -> bool:
        try:
            from rflow.config import config as _cfg
            from rflow.send_window import in_window, send_window_of
            window = send_window_of(_cfg)
            if window is None:
                return True
            return in_window(datetime.now(UTC), window)
        except Exception:
            return True

    async def _idempotency_key_sent(self, key: str) -> bool:
        try:
            async with self.state._connect() as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT 1 FROM outbox WHERE idempotency_key = ? AND status = 'sent' LIMIT 1",
                    (key,),
                ) as cursor:
                    return (await cursor.fetchone()) is not None
        except Exception:
            return False

    async def _record_idempotency_key(self, key: str, to_email: str, subject: str) -> None:
        try:
            async with self.state._connect() as db:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute(
                    """INSERT OR IGNORE INTO idempotency_keys
                       (key, to_email, subject, sent_at)
                       VALUES (?, ?, ?, ?)""",
                    (key, to_email, subject, datetime.now(UTC).isoformat()),
                )
                await db.commit()
        except Exception:
            # Table may not exist yet; that's OK — in-memory set is the primary guard
            pass
