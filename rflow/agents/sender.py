"""Sender — deploys campaigns via Instantly, or sends natively via the
configured mail provider (Gmail / SMTP) through the outbox approval ladder.

Native flow:
  1. Draft campaigns are STAGED: merge variables rendered per prospect,
     one outbox row per (prospect, step) with a scheduled send_at.
     Rows start as pending_review (copilot) or approved (autopilot).
  2. Each heartbeat DRAINS due approved rows: kill-switch check, stop-on-
     reply check, deterministic pre-send gate, then provider.send_email
     with jittered pacing and the daily cap.
"""

import asyncio
import logging
import random
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta

from rflow import extensions
from rflow.brain import Brain
from rflow.config import (
    EnvConfig,
    rFlowConfig,
    cold_daily_cap,
    compliance_footer_lines,
    compliance_notice,
    compliance_of,
    live_do_not_contact,
    operator_timezone,
    send_window_of,
    sending_mode_of,
)
from rflow.email_style import style_problems
from rflow.gate import autopilot_review, do_not_contact_match, pre_send_check
from rflow.integrations.instantly import InstantlyClient
from rflow.integrations.mail_provider import NATIVE_PROVIDERS, get_mail_provider
from rflow.integrations.precleared import (
    UNKNOWN_ATTEMPTS,
    UNKNOWN_RETRY_AFTER,
    PreclearedClient,
    clear_hold,
    record_hold,
)
from rflow.integrations.signature import signature_problem
from rflow.mailboxes import Inboxes, load_inboxes
from rflow.send_gateway import SendDecision, SendGateway
from rflow.send_hooks import (
    NO_HEADERS_HOLD,
    SendCheck,
    SendHookError,
    extra_headers,
    first_verdict,
)
from rflow.czech_calendar import holidays_between as _czech_holidays_between
from rflow.first_touch import FirstTouchGuard
from rflow.send_window import (
    add_work_days,
    in_window,
    next_send_time,
    recipient_country,
    recipient_zone,
)
from rflow.sending_mode import SIGNATURE_HOLD_PREFIX, sync_sending_mode
from rflow.state import (
    AUTOPILOT_OFF_REASON,
    COLLEAGUE_REPLIED,
    HAND_SENT_REASON,
    HELD_FOR_REVIEW,
    MANUAL_SEND_KEY,
    MAYBE_SENT_PREFIX,
    MOVED_BACK_PREFIXES,
    RECHECK_PREFIX,
    StateManager,
)
from rflow.outreach_ledger import OutreachLedger

# A follow-up waits at least this long after the email it follows went out,
# whatever its schedule says.
MIN_FOLLOW_UP_GAP = timedelta(days=1)

logger = logging.getLogger("rflow.sender")

# Max sends drained per heartbeat cycle — spreads volume through the day
# instead of bursting the daily cap in one minute.
MAX_SENDS_PER_CYCLE = 8
# How many due emails quiet hours look through for one that can go now.
QUIET_HOURS_SCAN = 200
SEND_JITTER_SECONDS = (4, 15)
# Optional Precleared check: an email whose address Precleared couldn't
# check is moved back this far, behind other email, rather than asked about
# again every cycle. Failures for this many different domains with no answer
# in between (across cycles) mean Precleared itself is in trouble, so checks
# pause. And no new check starts after this many seconds of checking in one
# cycle.
ADDRESS_RETRY_AFTER = timedelta(hours=6)
DOMAINS_FAILING_TO_PAUSE = 2
CHECK_SECONDS_PER_CYCLE = 90

# Prospect pipeline statuses that mean "stop emailing this person".
STOP_STATUSES = {"replied", "opted_out", "lost", "meeting", "closed"}

KILL_SWITCH_KEY = "sending_paused"
BOUNCE_COUNT_KEY = "bounce_count"

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# Only prospects in these statuses may be added as leads. This guarantees
# we never re-send to someone already contacted, replied, opted out, or lost.
SENDABLE_STATUSES = {"new", "queued"}

# Email confidence levels safe to send to. "verified" only by default;
# "risky" (catch-all domains) is opt-in via config. Never send to a "guess"
# or "invalid" address — that bounces and burns the sending domain.
SENDABLE_EMAIL_STATUSES = {"verified"}
SENDABLE_EMAIL_STATUSES_WITH_RISKY = {"verified", "risky"}


def _outbox_approval_matches_content(item: dict) -> bool:
    if item.get("status") not in {"approved", "sending"}:
        return False
    from rflow.state import _outbox_content_hash

    digest = _outbox_content_hash(
        item.get("to_email", ""), item.get("subject", ""), item.get("body", "")
    )
    return (
        str(item.get("approved_recipient") or "").strip().lower()
        == str(item.get("to_email") or "").strip().lower()
        and item.get("content_sha256") == digest
        and item.get("approved_content_sha256") == digest
    )


def _human_approved_outbox_item(item: dict) -> bool:
    approver = str(item.get("approved_by") or "").strip()
    return (
        bool(approver)
        and approver not in {"autopilot", "earlier"}
        and _outbox_approval_matches_content(item)
    )


def _autopilot_approved_outbox_item(item: dict) -> bool:
    return (
        item.get("approved_by") == "autopilot"
        and _outbox_approval_matches_content(item)
    )


def _utcnow() -> datetime:
    """Naive UTC now, as the outbox stores times. Tests pin it."""
    return datetime.now(UTC).replace(tzinfo=None)


def _local_now() -> datetime:
    """Timezone-aware local now, for "today" counted from local midnight.
    Tests pin it."""
    return datetime.now().astimezone()


async def _autopilot_reply_still_allowed(state, config, item: dict) -> tuple[bool, str]:
    """Revalidate the exact inbound answer, conversation claim, and policy."""
    inbound_id = str(item.get("campaign_id") or "").removeprefix("inbox:")
    conversation_id = str(item.get("conversation_id") or "")
    if not inbound_id or not conversation_id:
        return False, inbound_id
    inbound = await state.get_inbox_message(inbound_id)
    if not inbound or inbound.get("conversation_id") != conversation_id:
        return False, inbound_id
    analysis = inbound.get("analysis") or {}
    review = analysis.get("review") or {}
    category = str(inbound.get("category") or "")
    autonomy = await state.get_conversation_automation_state(conversation_id)
    from rflow.operator_center import (
        REPLY_MODE_KEY,
        _calendar_booking_url,
        automatic_reply_allowed,
        controls,
    )
    from rflow.state import _outbox_content_hash

    current = await controls(state)
    digest = _outbox_content_hash(
        item.get("to_email") or "", item.get("subject") or "", item.get("body") or "",
    )
    if category == "availability":
        evidence = (analysis.get("policy_evidence") or {}).get("booking_url")
        if evidence != _calendar_booking_url(config):
            return False, inbound_id
    allowed = (
        await state.get_setting(REPLY_MODE_KEY) == "guarded_automation"
        and sending_mode_of(config.channels.email) == "automatic"
        and config.channels.email.provider in NATIVE_PROVIDERS
        and await automatic_reply_allowed(state, category, analysis=analysis)
        and autonomy.get("state") == "auto_reply_pending"
        and autonomy.get("message_id") == inbound_id
        and await state.latest_inbox_message_id(conversation_id) == inbound_id
        and item.get("body") == analysis.get("draft_reply")
        and review.get("approved_response") == item.get("body")
        and item.get("content_sha256") == digest
        and item.get("approved_content_sha256") == digest
        and item.get("approved_recipient", "").strip().lower()
        == item.get("to_email", "").strip().lower()
        and await state.count_conversation_automatic_replies(conversation_id)
        <= current["max_auto_interactions_per_conversation"]
    )
    return bool(allowed), inbound_id


class Sender:
    def __init__(
        self,
        brain: Brain,
        state: StateManager,
        config: rFlowConfig,
        env: EnvConfig,
    ):
        self.brain = brain
        self.state = state
        self.config = config
        self.env = env
        self.instantly = InstantlyClient(env.instantly_api_key, config=config, state=state)
        self.provider = get_mail_provider(config, env)
        if self.provider is not None:
            self.provider.outreach_state = state
        # Centralized outbound gateway: every automated send must go through it.
        self.send_gateway = SendGateway(state, config, provider=self.provider)
        # Every inbox this cycle may send from (rflow.mailboxes), read once
        # per run; None outside a run. Tests pass a SecretStore for extra inboxes.
        self.inboxes: Inboxes | None = None
        self.secrets = None
        self._inbox_providers: dict = {}   # extra inboxes' providers, kept across cycles
        # Optional per-recipient compliance check; None unless enabled.
        self.precleared = PreclearedClient.from_config(config, env)
        # Domains whose check failed since Precleared last answered. Kept
        # across cycles: one new address a cycle failing is still a pattern.
        self._failing_domains: set[str] = set()
        # Disabled in tests to skip inter-send sleeps.
        self.send_pacing = True
        # Set by the heartbeat in quiet hours (send windows in recipients'
        # zones): only cold email goes, inside its window; replies wait for
        # the operator's own hours, as they always have.
        self.cold_only = False
        # The last drain couldn't ask Precleared: quiet hours wake only for
        # cold email it has already cleared until a drain outside them has run.
        self.compliance_held = False

    @property
    def is_native(self) -> bool:
        return (
            self.config.channels.email.provider in NATIVE_PROVIDERS
            and self.provider is not None
        )

    async def _quality_gate_decision(self, prospect) -> str:
        """Latest Phase-2 Quality Gate decision for this prospect/company.

        Empty when no gate row exists. Callers decide the consequence:
        cold staging/deploy blocks on empty (universal gate), drain
        blocks empty only for cold first touches.
        """
        getter = getattr(self.state, "get_latest_quality_gate", None)
        if getter is None or prospect is None:
            return ""
        try:
            gate = await getter(
                company_id=str(getattr(prospect, "company_id", "") or ""),
                prospect_id=str(getattr(prospect, "id", "") or ""),
            )
        except Exception:
            return ""
        if not isinstance(gate, dict):
            return ""
        return str(gate.get("decision") or "")

    async def _quality_gate_blocks(self, prospect) -> bool:
        """Universal gate for automated cold outreach (deploy/staging).

        Missing Phase-2 gate history BLOCKS (no legacy fallback):
        every prospect entering automated cold outreach needs an
        explicit, current APPROVED Quality Gate decision. The send
        gateway and FirstTouchGuard/DailyGuard still apply on top.
        """
        decision = await self._quality_gate_decision(prospect)
        return decision != "APPROVED"

    def _uses_postgres_rate_limits(self) -> bool:
        return str(self.state.db_path).startswith("pg:")

    async def _release_before_delivery(
        self, item_id: str, attempt_id: str | None, status: str, error: str,
    ) -> bool:
        if attempt_id is not None:
            released = await self.state.release_unsent_outbox_claim(
                item_id, attempt_id, error, status=status,
            )
        else:
            released = await self.state.update_outbox_item(
                item_id, expected_status="sending", status=status, error=error,
            )
        if not released:
            logger.error("Sender: outbox claim %s could not be released", item_id)
        return bool(released)

    async def _save_delivery_outcome(
        self, item_id: str, attempt_id: str | None, **fields,
    ) -> bool:
        fence = (
            {"expected_status": "sending", "expected_attempt_id": attempt_id}
            if attempt_id is not None else {}
        )
        if await self.state.update_outbox_item(item_id, **fence, **fields):
            return True
        logger.error("Sender: delivery outcome for %s lost its claim; reconciliation required", item_id)
        outcome = fields.get("status", "")
        if outcome == "failed" and str(fields.get("error") or "").startswith(MAYBE_SENT_PREFIX):
            outcome = "unknown_delivery"
        await self.state.log_action(
            "outbox_delivery_reconciliation_needed", "sender",
            {"outbox_id": item_id, "attempt_id": attempt_id, "outcome": outcome},
        )
        return False

    async def _reserve_postgres_rate_slot(self, provider, inbox, item, max_daily):
        from rflow.rate_limiter import RateLimiter

        identity = getattr(provider, "identity", None)
        sender = (
            (inbox.address if inbox is not None else "")
            or getattr(identity, "address", "")
            or getattr(provider, "smtp_user", "")
            or self.config.persona.email
        ).strip().lower()
        recipient = str(item.get("to_email") or "").strip().lower()
        if not EMAIL_RE.fullmatch(sender) or not EMAIL_RE.fullmatch(recipient):
            return False, "Sender or recipient address is invalid"
        limiter = RateLimiter(
            self.state.db_path, global_daily_limit=max_daily,
            global_hourly_limit=self.config.channels.email.max_hourly_sends,
        )
        return await asyncio.to_thread(limiter.try_reserve, sender, recipient.rpartition("@")[2])

    async def _record_postgres_rate_result(self, success: bool) -> bool:
        if not self._uses_postgres_rate_limits():
            return True
        from psycopg import Error as PostgresError
        from rflow.rate_limiter import RateLimiter

        try:
            limiter = RateLimiter(self.state.db_path)
            if success:
                await asyncio.to_thread(limiter.record_success)
                return True
            paused = await asyncio.to_thread(limiter.record_failure)
            if paused:
                await self.state.note_sends_held("Rate limiter paused after delivery failures")
            return not paused
        except (PostgresError, sqlite3.Error, OSError, ValueError, TypeError) as error:
            logger.error("Sender: rate-limit result recording failed: %s", error)
            await self.state.note_sends_held("Rate limiter is unavailable")
            return False

    async def _send_zone(self, prospect, country: str = "", given: str = "",
                         names: tuple[str, str] = ("", "")) -> str:
        """The time zone this recipient's send window is in: their own when
        it can be told (with recipient_timezone on), otherwise the zone in
        usage.quiet_hours, as before. ``country`` is the recipient's country
        from Precleared, ``given`` the one rFlow gave the check (see
        _recipient_country) and ``names`` the company and person names it
        gave (see _recipient_names), which a cached verdict is keyed on."""
        window = send_window_of(self.config)
        if window is not None and window.recipient_timezone:
            if not country and self.precleared is not None and prospect is not None:
                # A country Precleared already found counts on every check,
                # not only on the one that asked it.
                company, name = names
                country = await self.precleared.known_country(
                    prospect.email, self.state, given, company=company, name=name)
            zone = await recipient_zone(self.state, prospect, self.config, country)
            if zone:
                return zone
        return operator_timezone(self.config)

    async def _zone_or_default(self, prospect, country: str = "", given: str = "",
                               names: tuple[str, str] = ("", "")) -> str:
        """_send_zone, but a failure to work the zone out falls back to
        usage.quiet_hours.timezone for this one email instead of stopping
        the whole drain (replies included)."""
        try:
            return await self._send_zone(prospect, country, given, names)
        except (ValueError, TypeError, OSError) as e:
            logger.warning(
                f"Sender: couldn't work out the time zone for "
                f"{getattr(prospect, 'email', '?')}, using quiet_hours.timezone: {e}")
            return operator_timezone(self.config)

    async def _recipient_country(self, prospect) -> str:
        """The recipient's country when rFlow is sure of it, for the
        compliance check (see send_window.recipient_country). A failure to
        work it out means none for this one email, which Precleared then
        works out itself, instead of stopping the drain."""
        try:
            return await recipient_country(self.state, prospect)
        except (ValueError, TypeError, OSError, RuntimeError) as e:
            logger.warning(
                f"Sender: couldn't work out the country for "
                f"{getattr(prospect, 'email', '?')}, leaving it to Precleared: {e}")
            return ""

    async def _recipient_names(self, prospect) -> tuple[str, str]:
        """The company's name and the person's full name, for the compliance
        check: the company record's name, else the prospect's own company
        field, and the prospect's first and last name. A company inbox has no
        person, so no name. A failure to load the company record falls back
        to the prospect's own field for this one email instead of stopping
        the drain."""
        if prospect is None:
            return "", ""
        company = ""
        if getattr(prospect, "company_id", ""):
            try:
                record = await self.state.get_company(prospect.company_id)
                company = (getattr(record, "name", "") or "") if record else ""
            except (sqlite3.Error, OSError, RuntimeError) as e:
                logger.warning(
                    f"Sender: couldn't load the company for "
                    f"{getattr(prospect, 'email', '?')}, using the prospect's own "
                    f"({type(e).__name__})")
        company = company.strip() or (getattr(prospect, "company", "") or "").strip()
        name = ""
        if not getattr(prospect, "is_company_inbox", False):
            first = (getattr(prospect, "first_name", "") or "").strip()
            last = (getattr(prospect, "last_name", "") or "").strip()
            name = f"{first} {last}".strip()
        return company, name

    async def _has_cached_verdict(self, item: dict) -> bool:
        """Use the send loop's recipient facts when counting held email."""
        prospect = await self.state.get_prospect(item["prospect_id"])
        country = await self._recipient_country(prospect)
        company, name = await self._recipient_names(prospect)
        return await self.precleared.cached(
            item["to_email"], self.state, country, company=company, name=name) is not None

    async def cold_due_in_window(self) -> bool:
        """Quiet hours: whether a cold email is due, inside its recipient's
        send window and free to go now (sending not paused, under the daily
        and warmup caps, and after a compliance hold only to someone
        Precleared has already cleared). Only then is it worth waking to read
        replies and send."""
        window = send_window_of(self.config)
        if window is None or not self.is_native:
            return False
        if await self.state.get_setting(KILL_SWITCH_KEY):
            return False
        email = self.config.channels.email
        # Separate daily limits: new emails vs follow-ups
        new_today = await self.state.count_outbox_sent_today(kind="sequence")
        if email.max_daily_sends - new_today <= 0:
            return False
        followup_today = await self.state.count_outbox_sent_today(kind="followup")
        followup_limit = int(getattr(email, "followup_daily_limit", 10) or 10)
        if followup_limit - followup_today <= 0:
            return False
        inboxes = await self._load_inboxes()
        if inboxes.several:
            # Any inbox with cold room left today is worth waking for.
            if not any(i.cold_left > 0 for i in inboxes.sendable()):
                return False
        else:
            if not self.provider.is_configured():
                return False
            midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
            if cold_daily_cap(email) - await self.state.count_outbox_sent_today(
                    kind="sequence",
                    since=midnight.astimezone(UTC).replace(tzinfo=None).isoformat()) <= 0:
                return False
        now = _utcnow()
        due_before = datetime.now(UTC).replace(tzinfo=None).isoformat()
        due = await self.state.get_outbox(
            status="approved", due_before=due_before,
            limit=QUIET_HOURS_SCAN, skip_unready_follow_ups=True, kind="sequence",
        )
        if self.compliance_held and self.precleared is not None:
            # Match the drain's separate follow-up scan: waiting first emails
            # must not hide a cleared follow-up and prevent the loop waking.
            seen = {item["id"] for item in due}
            follow_ups = await self.state.get_outbox(
                status="approved", due_before=due_before,
                limit=QUIET_HOURS_SCAN, skip_unready_follow_ups=True, follow_ups_only=True,
            )
            due += [item for item in follow_ups if item["id"] not in seen]
        for item in due:
            if item["kind"] != "sequence":
                continue
            prospect = await self.state.get_prospect(item["prospect_id"])
            country = await self._recipient_country(prospect) if self.precleared is not None else ""
            names = await self._recipient_names(prospect) if self.precleared is not None else ("", "")
            if self.compliance_held and self.precleared is not None:
                # New addresses wait for a drain outside quiet hours; a
                # stored verdict still lets email go, as in the drain.
                clearance = await self.precleared.cached(
                    item["to_email"], self.state, country, company=names[0], name=names[1])
                if clearance is None or not clearance.allowed:
                    continue
            if prospect is not None and in_window(
                    now, await self._zone_or_default(prospect, given=country, names=names), window):
                return True
        return False

    async def _outside_window(self, item: dict, zone: str, window) -> bool:
        """Move a cold email that isn't in its send window to the window's
        next opening. True when it was moved and must wait."""
        now = _utcnow()
        if in_window(now, zone, window):
            return False
        later = next_send_time(now, zone, window)
        await self.state.update_outbox_item(item["id"], send_at=later.isoformat())
        return True

    async def run(self):
        """Deploy campaigns — natively through the outbox, or via Instantly."""
        from rflow import outreach
        from rflow.operator_center import automation_allowed
        await self.state.bind_outreach_policy(self.config)
        if not await automation_allowed(self.state, "outbound_email_sending"):
            logger.info("Sender: outbound email sending is disabled.")
            await self.state.note_sends_held("Operator outbound sending control is disabled")
            return
        if await self.state.get_setting(KILL_SWITCH_KEY):
            logger.info("Sender: sending paused.")
            return
        if outreach.enabled(self.config):
            problems = outreach.configuration_problems(self.config)
            problem = await outreach.activation_problem(self.state, self.config)
            if problem:
                problems.append(problem)
            if problems:
                await outreach.record_block(self.state, "", problems)
                return
        if not self.config.channels.email.enabled:
            logger.info("Sender: Email channel disabled. Skipping.")
            return

        workflow = getattr(self.config, "daily_workflow", None)
        acquisition_mode = bool(
            workflow and workflow.enabled and workflow.mode in ("draft", "outreach"))
        if acquisition_mode and not self.is_native:
            reason = "Acquisition mode requires native, manually reviewed Outbox sending"
            logger.warning("Sender: %s; holding.", reason)
            await self.state.note_sends_held(reason)
            return

        if self.is_native:
            await self._run_native()
            return

        logger.info("Sender: Checking for campaigns to deploy...")
        draft_campaigns = await self.state.get_campaigns_by_status("draft")
        if not draft_campaigns:
            logger.info("Sender: No draft campaigns to deploy.")
            return

        # Enforce daily send limit
        max_sends = self.config.channels.email.max_daily_sends
        sends_today = await self._count_sends_today()
        remaining = max_sends - sends_today
        if remaining <= 0:
            logger.info(f"Sender: Daily send limit reached ({sends_today}/{max_sends}). Skipping.")
            return

        for campaign in draft_campaigns:
            try:
                await self._deploy_campaign(campaign)
            except (ValueError, TypeError, OSError) as e:
                logger.error(f"Sender: Failed to deploy campaign {campaign.name}: {e}")

    def _validate_sequence(self, campaign) -> bool:
        """Never deploy a broken or empty sequence."""
        if not campaign.sequence:
            logger.error(f"Sender: Campaign '{campaign.name}' has no email sequence. Marking failed.")
            return False
        for step in campaign.sequence:
            if not (step.subject or "").strip() or not (step.body or "").strip():
                logger.error(
                    f"Sender: Campaign '{campaign.name}' step {step.step} has an empty "
                    "subject or body. Marking failed."
                )
                return False
            if step.delay_days < 0:
                logger.error(
                    f"Sender: Campaign '{campaign.name}' step {step.step} has a negative delay."
                )
                return False
        return True

    def _reviewed_leads(self, prospects: list) -> list:
        """The prospects whose merge fields pass the autopilot review."""
        kept = []
        for p in prospects:
            fields = " \n".join(str(v or "") for v in (
                p.first_name, p.last_name, p.company, p.title, p.personalization_notes))
            held = autopilot_review("", fields, self.config, recipient=p.email)
            if listed := do_not_contact_match(p.email, live_do_not_contact(self.config)):
                held = [f"'{listed}' is on the do-not-contact list", *held]
            if held:
                logger.warning(f"Sender: left {p.email} out of the Instantly upload: {held}")
            else:
                kept.append(p)
        return kept

    async def _deploy_campaign(self, campaign):
        """Deploy a single campaign to Instantly. Idempotent: safe to retry."""
        if self._uses_postgres_rate_limits():
            reason = "Instantly sends cannot use PostgreSQL per-message rate reservations"
            logger.warning("Sender: %s; holding.", reason)
            await self.state.note_sends_held(reason)
            return
        await self.state.bind_outreach_policy(self.config)
        from rflow.operator_center import automation_allowed
        if (any(step.step > 1 for step in campaign.sequence)
                and not await automation_allowed(self.state, "follow_up_automation")):
            await self.state.note_sends_held(
                "Instantly sequence contains follow-ups while follow-up automation is disabled")
            return
        # Instantly owns campaign scheduling and has no per-message outbox
        # approval here. Fail closed rather than silently bypass the setting,
        # including retries of an already-created remote campaign.
        await sync_sending_mode(self.config, self.state)
        from rflow import outreach
        if outreach.single_operator_mode(self.state):
            await self.state.log_action(
                "instantly_campaign_blocked", "sender",
                {"campaign_id": campaign.id,
                 "reason": "single-operator mode requires per-email approval"},
            )
            logger.warning(
                "Sender: Instantly campaign held because single-operator mode "
                "requires manual per-email approval."
            )
            return
        if outreach.enabled(self.config):
            await outreach.record_block(self.state, "", ["strict outreach cannot deploy through Instantly"])
            return
        if getattr(self.config.channels.email, "require_approval", True):
            logger.warning(
                "Sender: Instantly campaign held because require_approval is true. "
                "Use a native mail provider for outbox review, or explicitly set "
                "channels.email.require_approval: false for Instantly autopilot."
            )
            return
        logger.info(f"Sender: Deploying campaign '{campaign.name}'...")

        # 0. Validate before touching the network
        if not self._validate_sequence(campaign):
            await self.state.update_campaign(campaign.id, status="failed")
            return
        # Instantly only deploys on autopilot, so nobody has read these
        # templates: what a planted instruction would add holds the campaign.
        held = [f"step {s.step} {r}" for s in campaign.sequence
                for r in autopilot_review(s.subject, s.body, self.config)]
        if held:
            logger.warning(f"Sender: Instantly campaign '{campaign.name}' held for review: {held}")
            key = "instantly_review_hold:" + campaign.id
            if not await self.state.get_setting(key):
                await self.state.set_setting(key, "1")
                await self.state.log_action(
                    action_type="escalation", agent="sender",
                    details={"campaign_name": campaign.name,
                             "reason": "campaign held: " + "; ".join(held)[:200]},
                )
            return

        # 1. Create campaign in Instantly — or resume one from a previous
        # partially-failed deploy. Never create a duplicate.
        campaign_id = campaign.instantly_campaign_id
        if campaign_id:
            logger.info(
                f"Sender: Campaign '{campaign.name}' already has Instantly ID "
                f"{campaign_id}. Resuming deploy instead of recreating."
            )
        else:
            instantly_campaign = await self.instantly.create_campaign(campaign.name)
            if not instantly_campaign or not isinstance(instantly_campaign, dict):
                logger.error(f"Sender: Failed to create Instantly campaign: {campaign.name}")
                return

            campaign_id = instantly_campaign.get("id")
            if not campaign_id:
                logger.error("Sender: No campaign ID returned from Instantly.")
                return

            # Persist the ID immediately so a crash mid-deploy resumes this
            # campaign instead of creating a second one (double-send guard).
            await self.state.update_campaign(campaign.id, instantly_campaign_id=campaign_id)
            campaign.instantly_campaign_id = campaign_id

        # 2. Set email sequence
        sequences = [
            {
                "subject": step.subject.strip(),
                "body": self._with_footer(step.body.strip()),
                "wait": step.delay_days,
            }
            for step in campaign.sequence
        ]

        await self.state.remember_footer_lines(compliance_footer_lines(self.config))
        result = await self.instantly.set_campaign_emails(campaign_id, sequences)
        if result is None:
            logger.error(f"Sender: Failed to set emails for campaign {campaign_id}")
            return

        # 3. Add leads — validated, deduped, never-contacted, deliverable-only
        allow_risky = getattr(self.config.channels.email, "send_to_risky", False)
        sendable_email = (
            SENDABLE_EMAIL_STATUSES_WITH_RISKY if allow_risky
            else SENDABLE_EMAIL_STATUSES
        )
        prospects = []
        seen_emails: set[str] = set()
        skipped_unverified = 0
        for prospect_id in campaign.prospect_ids:
            prospect = await self.state.get_prospect(prospect_id)
            if not prospect or not prospect.email:
                continue
            email = prospect.email.strip().lower()
            if not EMAIL_RE.match(email):
                logger.warning(f"Sender: Skipping invalid email '{prospect.email}'")
                continue
            if email in seen_emails:
                continue
            if prospect.status not in SENDABLE_STATUSES:
                # Already contacted / replied / opted out — never double-send.
                logger.debug(
                    f"Sender: Skipping {email} (status '{prospect.status}' is not sendable)."
                )
                continue
            if await self.state.get_setting(MANUAL_SEND_KEY + prospect.id):
                continue  # the user emailed them by hand
            if await self.state.is_suppressed(email):  # never emailed, on Instantly too
                logger.debug(f"Sender: Skipping {email} (suppressed).")
                continue
            if await self._quality_gate_blocks(prospect):
                logger.debug(f"Sender: Skipping {email} (company quality gate).")
                continue
            # Deliverability gate: never send to unverified/guessed addresses —
            # bounces are the fastest way to torch a sending domain.
            if (prospect.email_status or "guess") not in sendable_email:
                skipped_unverified += 1
                logger.debug(
                    f"Sender: Skipping {email} (email_status "
                    f"'{prospect.email_status or 'guess'}' not deliverable)."
                )
                continue
            seen_emails.add(email)
            prospects.append(prospect)

        if skipped_unverified:
            logger.info(
                f"Sender: Held back {skipped_unverified} prospect(s) with "
                f"unverified emails from '{campaign.name}'."
            )

        if not prospects:
            # Retry path: leads were already staged and marked 'contacted'
            # on a previous cycle but activation failed. Just activate.
            already_staged = False
            for pid in campaign.prospect_ids:
                p = await self.state.get_prospect(pid)
                if p and p.status == "contacted":
                    already_staged = True
                    break
            if already_staged:
                logger.info(
                    f"Sender: Leads for '{campaign.name}' already staged. Retrying activation."
                )
                if await self.instantly.activate_campaign(campaign_id) is not None:
                    await self.state.update_campaign(campaign.id, status="active")
                    logger.info(f"Sender: Campaign '{campaign.name}' activated on retry.")
                return
            logger.warning(f"Sender: No valid prospects for campaign {campaign.name}")
            return

        # Check remaining daily send budget
        max_sends = self.config.channels.email.max_daily_sends
        sends_today = await self._count_sends_today()
        remaining = max_sends - sends_today
        if remaining <= 0:
            logger.info(f"Sender: Daily limit reached. Deferring campaign '{campaign.name}'.")
            return
        if len(prospects) > remaining:
            logger.info(f"Sender: Capping leads from {len(prospects)} to {remaining} (daily limit).")
            prospects = prospects[:remaining]

        # Instantly fills these into the templates on its side, unseen:
        # scraped text carrying a planted link keeps that lead out.
        prospects = self._reviewed_leads(prospects)
        if not prospects:
            return
        # Global first-touch reservation (v64): exactly one initial
        # outreach per (environment, normalized email) across ALL
        # campaigns and approval paths. Acquire BEFORE add_leads;
        # blocked leads are excluded and logged. Fail closed on error.
        ft_guard = FirstTouchGuard(self.state)
        ft_reservations: dict[str, str] = {}
        ft_prospects = []
        for prospect in prospects:
            email = prospect.email.strip().lower()
            idem = f"instantly:{campaign.id}:{prospect.id}"
            try:
                acquired = await asyncio.to_thread(
                    ft_guard.acquire, email, campaign_id=campaign.id,
                    outbox_id="", idempotency_key=idem,
                    contact_id=prospect.id)
            except Exception as exc:
                logger.error(
                    f"Sender: first-touch guard unavailable for {email}; "
                    f"holding Instantly deploy: {exc}")
                for rid in ft_reservations.values():
                    try:
                        await asyncio.to_thread(ft_guard.release, rid)
                    except Exception:
                        pass
                return
            if not acquired.allowed:
                logger.warning(
                    f"Sender: duplicate first-touch blocked for {email} "
                    f"in campaign '{campaign.name}': already {acquired.state} "
                    f"({acquired.reason})")
                try:
                    await self.state.log_action(
                        action_type="first_touch_blocked", agent="sender",
                        details={
                            "to_email": email,
                            "state": acquired.state,
                            "reason": acquired.reason,
                            "existing_campaign_id": acquired.existing_campaign_id,
                            "existing_outbox_id": acquired.existing_outbox_id,
                            "attempted_campaign_id": campaign.id,
                            "provider": "instantly",
                        })
                except Exception:
                    pass
                continue
            ft_reservations[prospect.id] = acquired.reservation_id
            ft_prospects.append(prospect)
        prospects = ft_prospects
        if not prospects:
            logger.warning(
                f"Sender: No leads left for campaign {campaign.name} "
                "after first-touch filtering; holding deploy.")
            return
        leads = [
            {
                "email": p.email.strip().lower(),
                "first_name": p.first_name,
                "last_name": p.last_name,
                "company_name": p.company,
                "variables": {
                    "title": p.title,
                    "personalization": p.personalization_notes,
                },
            }
            for p in prospects
        ]

        for rid in ft_reservations.values():
            try:
                await asyncio.to_thread(ft_guard.mark_sending, rid)
            except Exception as exc:
                logger.warning(f"Sender: first-touch mark_sending failed: {exc}")

        try:
            result = await self.instantly.add_leads(campaign_id, leads)
        except Exception as exc:
            # Outcome unknown: leads may be staged remotely. Never
            # release; the reservation stays as a hard block.
            logger.error(
                f"Sender: add_leads raised for campaign {campaign_id}: {exc}")
            for rid in ft_reservations.values():
                try:
                    await asyncio.to_thread(
                        ft_guard.mark_uncertain, rid, f"add_leads error: {exc}")
                except Exception:
                    pass
            return
        if result is None:
            # The Instantly client returns None for both definite client
            # errors and ambiguous timeouts after retries; it exposes no
            # certainty signal. Fail closed: keep the block instead of
            # risking a duplicate first touch on retry elsewhere.
            logger.error(f"Sender: Failed to add leads to campaign {campaign_id}")
            for rid in ft_reservations.values():
                try:
                    await asyncio.to_thread(
                        ft_guard.mark_uncertain, rid,
                        "add_leads failed (outcome ambiguous)")
                except Exception:
                    pass
            return

        # Mark prospects as contacted BEFORE activation: if activation
        # succeeds but this write failed, a retry would re-add the same
        # leads. Better to under-count than double-send.
        for prospect in prospects:
            await self.state.update_prospect_status(prospect.id, "contacted")

        # 4. Activate campaign
        result = await self.instantly.activate_campaign(campaign_id)
        if result is None:
            logger.error(
                f"Sender: Failed to activate campaign {campaign_id}. "
                "Leads are staged; will retry activation next cycle."
            )
            # Reservations stay 'sending' (staged in Instantly): the
            # already-staged retry path activates without re-acquiring,
            # and every other campaign is blocked as a duplicate.
            return

        for rid in ft_reservations.values():
            try:
                await asyncio.to_thread(ft_guard.mark_sent, rid)
            except Exception as exc:
                logger.warning(f"Sender: first-touch mark_sent failed: {exc}")

        # 5. Update our records
        await self.state.update_campaign(
            campaign.id,
            instantly_campaign_id=campaign_id,
            status="active",
        )

        await self.state.log_action(
            action_type="send_campaign",
            agent="sender",
            details={
                "campaign_name": campaign.name,
                "instantly_campaign_id": campaign_id,
                "leads_added": len(leads),
            },
        )

        logger.info(
            f"Sender: Campaign '{campaign.name}' deployed to Instantly "
            f"with {len(leads)} leads. Campaign ID: {campaign_id}"
        )

    async def _count_sends_today(self) -> int:
        """Count how many prospects were contacted today (the local day).

        prospects.updated_at is stored as naive UTC, so "today" is measured
        from local midnight converted to UTC. Matching the stored text
        against the local date would shift the day by the UTC offset.
        """
        from rflow import storage
        midnight = _local_now().replace(hour=0, minute=0, second=0, microsecond=0)
        since = midnight.astimezone(UTC).replace(tzinfo=None).isoformat()
        async with storage.connect(self.state.db_path) as db, db.execute(
            "SELECT COUNT(*) FROM prospects "
            "WHERE status = 'contacted' AND datetime(updated_at) >= datetime(?)",
            (since,),
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

    # ── Native provider flow (Gmail / SMTP via the outbox) ──

    async def _run_native(self):
        """Stage new campaigns into the outbox, then drain what's due."""
        # Before any early return: a send cut off mid-way must show up as
        # failed even while sending is paused or no mailbox is connected.
        stale = await self.state.fail_stale_sending_outbox()
        if stale:
            logger.warning(
                f"Sender: {stale} email(s) were interrupted mid-send and won't be "
                "retried. Check your Sent folder; they're under Didn't send."
            )
        paused = await self.state.get_setting(KILL_SWITCH_KEY)
        if paused:
            logger.warning(
                f"Sender: SENDING PAUSED ({paused}). Resume from the dashboard "
                "or `rflow sending resume` once the cause is fixed."
            )
            return
        from rflow.operator_center import automation_status
        if (await automation_status(self.state))["pause_all"]:
            logger.info("Sender: Operator Pause All is active.")
            return

        # Read once, before staging, so a new thread only goes to an inbox
        # that can send, and each pick sees the threads assigned before it.
        self.inboxes = await self._load_inboxes()
        try:
            for campaign in await self.state.get_campaigns_by_status("draft"):
                try:
                    await self._stage_campaign_native(campaign)
                except (ValueError, TypeError, OSError) as e:
                    logger.error(f"Sender: staging '{campaign.name}' failed: {e}")

            await self._drain_due()
        finally:
            self.inboxes = None

    async def _load_inboxes(self) -> Inboxes:
        return await load_inboxes(self.state, self.config, self.env, self.provider,
                                  secrets=self.secrets, cache=self._inbox_providers)

    def _render(self, text: str, prospect) -> str:
        """Fill merge variables. The pre-send gate rejects any leftovers."""
        replacements = {
            # A company inbox has no name; "there" keeps "Hi {{first_name}}," readable.
            "first_name": prospect.first_name or ("there" if prospect.is_company_inbox else ""),
            "last_name": prospect.last_name,
            "company": prospect.company,
            "title": prospect.title,
            "personalization": prospect.personalization_notes,
        }
        # "{{company}}'s" for "Parkes Builders" should read "Builders'".
        company = prospect.company or ""
        if company.endswith(("s", "S")):
            for tag in ("{{company}}", "{{ company }}"):
                text = text.replace(tag + "'s", company + "'")
                text = text.replace(tag + "’s", company + "’")
        for key, value in replacements.items():
            text = text.replace("{{" + key + "}}", value or "")
            text = text.replace("{{ " + key + " }}", value or "")
        return text.strip()

    async def _stage_campaign_native(self, campaign):
        """Render + schedule a draft campaign's emails into the outbox."""
        from rflow.operator_center import automation_allowed

        if not self._validate_sequence(campaign):
            await self.state.update_campaign(campaign.id, status="failed")
            return

        await sync_sending_mode(self.config, self.state)
        from rflow.outreach import single_operator_mode
        workflow = getattr(self.config, "daily_workflow", None)
        acquisition_mode = bool(
            workflow and workflow.enabled and workflow.mode in ("draft", "outreach"))
        reviewed_acquisition = False
        if acquisition_mode:
            from rflow import reviewed_sending
            reviewed_acquisition = reviewed_sending.enabled(self.config)
        require_approval = (
            sending_mode_of(self.config.channels.email) != "automatic"
            or reviewed_acquisition
            or single_operator_mode(self.state)
        )
        initial_status = "pending_review" if require_approval else "approved"
        allow_risky = getattr(self.config.channels.email, "send_to_risky", False)
        sendable_email = (
            SENDABLE_EMAIL_STATUSES_WITH_RISKY if allow_risky
            else SENDABLE_EMAIL_STATUSES
        )

        staged = 0
        skipped = 0
        answered = 0
        now = _utcnow()
        seen_emails: set[str] = set()
        window = send_window_of(self.config)

        for prospect_id in campaign.prospect_ids:
            prospect = await self.state.get_prospect(prospect_id)
            if not prospect or not prospect.email:
                continue
            email = prospect.email.strip().lower()
            if not EMAIL_RE.match(email) or email in seen_emails:
                continue
            if prospect.status not in SENDABLE_STATUSES:
                continue
            if await self.state.is_suppressed(email):  # never staged
                continue
            if await self._quality_gate_blocks(prospect):
                continue
            if (prospect.email_status or "guess") not in sendable_email:
                skipped += 1
                continue
            if await self.state.colleague_who_replied(prospect.id):
                answered += 1     # their company already answered
                continue
            seen_emails.add(email)

            # With a send window, each email is planned for the recipient's
            # office hours; follow-ups keep their delay, then move into it.
            zone = await self._zone_or_default(prospect) if window is not None else ""
            cumulative_days = 0
            new_rows = 0
            for step in campaign.sequence:
                workflow = getattr(self.config, "daily_workflow", None)
                acquisition_mode = bool(
                    workflow and workflow.enabled and workflow.mode == "outreach")
                if step.step > 1 and (
                    acquisition_mode
                    or not await automation_allowed(
                        self.state, "follow_up_automation")
                    or not getattr(self.config.channels.email, "follow_ups", True)
                ):
                    continue    # first email only; a reply is still answered
                cumulative_days += max(0, step.delay_days)
                if step.step > 1:
                    # Follow-ups land N work days after the prior email (the
                    # drain re-anchors to the actual sent time via
                    # _follow_up_order); the first email sends immediately.
                    send_at = add_work_days(now, cumulative_days, holidays=frozenset(
                        _czech_holidays_between(now.date(), (now + timedelta(days=cumulative_days + 14)).date())))
                else:
                    send_at = now + timedelta(days=cumulative_days)
                if window is not None:
                    send_at = next_send_time(send_at, zone, window)
                item_id = await self.state.add_outbox_item(
                    prospect_id=prospect.id,
                    campaign_id=campaign.id,
                    step=step.step,
                    to_email=email,
                    subject=self._render(step.subject, prospect),
                    body=self._render(step.body, prospect),
                    send_at=send_at.isoformat(),
                    status=initial_status,
                    provider=self.provider.name,
                    approved_by="" if require_approval else "autopilot",
                )
                if item_id:
                    staged += 1
                    new_rows += 1
            if new_rows and self.inboxes is not None and self.inboxes.several:
                # The thread's inbox: every one of its emails leaves from it.
                await self.inboxes.assign(campaign.id, prospect.id, staged_now=True)
            # Conditional: never overwrite a status set while staging
            # (marked sent by hand, a reply).
            await self.state.queue_prospect_if_unsent(prospect.id)

        await self.state.update_campaign(campaign.id, status="active")
        if skipped:
            logger.info(
                f"Sender: held back {skipped} prospect(s) with unverified "
                f"emails from '{campaign.name}'."
            )
        if answered:
            logger.info(
                f"Sender: left out {answered} prospect(s) from '{campaign.name}': "
                f"{COLLEAGUE_REPLIED} at their company."
            )
        if staged:
            mode = "awaiting your approval" if require_approval else "approved"
            logger.info(
                f"Sender: staged {staged} email(s) for '{campaign.name}' "
                f"({mode}). Review in the dashboard Outbox tab."
            )
            await self.state.log_action(
                action_type="stage_campaign",
                agent="sender",
                details={"campaign": campaign.name, "staged": staged, "mode": mode},
            )

    def _with_footer(self, body: str) -> str:
        """A cold email as it leaves: the postal address and opt-out line
        underneath (CAN-SPAM). Added at send time, so a changed address
        applies to mail already queued; not added again when the body already
        ends with it."""
        footer = "\n".join(compliance_footer_lines(self.config))
        if not footer or body.rstrip().endswith(footer):
            return body
        return body.rstrip() + "\n\n" + footer

    def _outgoing_body(self, item: dict) -> str:
        """The exact body that goes out: cold email gets the footer, replies don't."""
        from rflow import reviewed_sending
        if item["kind"] in ("sequence", "followup") or reviewed_sending.enabled(self.config):
            return self._with_footer(item["body"])
        return item["body"]

    async def _follow_up_order(self, item: dict, prospect=None) -> str | tuple[str, str] | None:
        """For a follow-up: "wait" until the email before it went out and its
        gap has passed, (status, error) when that email never will, else None.

        Without this, a step held for any reason (approval, a pause, a
        compliance hold, the warmup ramp) lets its follow-ups' scheduled
        times arrive first: a late "Approve all" sent the whole sequence in
        one go, or step 2 before step 1.
        """
        if item["kind"] != "sequence" or int(item["step"]) <= 1:
            return None
        from rflow import reviewed_sending
        if reviewed_sending.enabled(self.config):
            prospect = prospect or await self.state.get_prospect(item["prospect_id"])
            if not prospect:
                return "failed", "prospect missing"
            problem = await reviewed_sending.content_problem(self.state, self.config, item, prospect)
            return ("failed", problem) if problem else None
        prev = await self.state.get_previous_step(item)
        if prev is None:
            return None
        if prev["status"] in ("pending_review", "approved", "sending"):
            return "wait"
        if prev["status"] != "sent":
            return "cancelled", f"step {prev['step']} wasn't sent ({prev['status']})"

        def _at(value):
            try:
                return datetime.fromisoformat(str(value))
            except (TypeError, ValueError):
                return None
        sent_at = _at(prev["sent_at"])
        if sent_at is None:
            return None
        delay = await self.state.get_step_delay_days(item.get("campaign_id"), item["step"])
        if delay is None:  # campaign unknown: fall back to the planned spacing
            planned, prev_planned = _at(item["send_at"]), _at(prev["send_at"])
            gap = (planned - prev_planned) if planned and prev_planned else MIN_FOLLOW_UP_GAP
            ready_at = sent_at + max(MIN_FOLLOW_UP_GAP, gap)
        else:
            # Follow-up gaps run in work days (Mon-Fri): a "3 days later"
            # follow-up skips the weekend instead of landing on Saturday.
            ready_at = max(add_work_days(sent_at, delay, holidays=frozenset(
                _czech_holidays_between(sent_at.date(), (sent_at + timedelta(days=delay + 14)).date()))), sent_at + MIN_FOLLOW_UP_GAP)
        window = send_window_of(self.config)
        if window is not None and prospect is not None:
            ready_at = next_send_time(ready_at, await self._zone_or_default(prospect), window)
        if _utcnow() >= ready_at:
            return None
        # Reschedule it for then, so it leaves the due queue until it's ready.
        await self.state.update_outbox_item(item["id"], send_at=ready_at.isoformat())
        return "wait"

    async def _retry_later(self, item: dict, reason: str, after: timedelta = ADDRESS_RETRY_AFTER,
                           prefix: str = RECHECK_PREFIX) -> datetime:
        """Move a cold email back by ``after`` (ADDRESS_RETRY_AFTER unless
        said otherwise), saying why; return the new time. Sending it clears
        the note."""
        retry_at = _utcnow() + after
        await self.state.update_outbox_item(
            item["id"], send_at=retry_at.isoformat(),
            error=f"{prefix}{retry_at:%Y-%m-%d %H:%M} UTC: {reason}"[:300])
        return retry_at

    async def _record_claim_delivery(
        self, item: dict, body: str, *, decision: str, confirmation: dict,
    ) -> None:
        await self.state.validate_outbox_claims(
            item["id"],
            freshness_days=getattr(
                getattr(self.config, "evidence", None), "freshness_days", {}
            ),
            final_decision=decision,
            subject=item.get("subject", ""),
            body=body,
            provider_confirmation=confirmation,
        )

    async def _blocked(self, item: dict, prospect, allow_risky: bool) -> tuple[str, str] | None:
        """Why this email must not go out, as (status, error), or None."""
        await self.state.bind_outreach_policy(self.config)
        await sync_sending_mode(self.config, self.state)   # "Turn off autopilot" counts at once
        if prospect is None:
            if item.get("kind") == "followup":
                return "pending_review", (
                    "ledger follow-up delivery is held until cold-email controls are verified"
                )
            return "failed", "prospect missing"
        from rflow.operator_center import scope_pause_reason

        paused_scope = await scope_pause_reason(
            self.state, company_id=str(getattr(prospect, "company_id", "") or ""),
            contact_id=str(getattr(prospect, "id", "") or ""),
        )
        if paused_scope:
            return "cancelled", paused_scope
        from rflow import outreach
        strict_outreach = outreach.enabled(self.config)
        human_reply = outreach.human_reviewed_reply(item)
        single_operator = outreach.single_operator_mode(self.state)
        single_operator_review = single_operator and not (
            item.get("kind") == "reply" and item.get("approved_by") == "autopilot"
        )
        from rflow.config import compliance_of
        bypass = compliance_of(self.config).czech_outreach.bypass
        if not bypass and (strict_outreach or single_operator_review):
            problems = await outreach.eligibility_problems(
                self.state, self.config, prospect, item=item)
            if strict_outreach:
                from rflow import reviewed_sending
                reviewed = reviewed_sending.enabled(self.config)
                if not self.config.channels.email.enabled:
                    problems.append("email channel disabled")
                if await self.state.get_setting(KILL_SWITCH_KEY):
                    problems.append("sending paused")
                problem = await outreach.mailbox_problem(self.state, self.config)
                if problem:
                    problems.append(problem)
                if reviewed:
                    problem = await reviewed_sending.content_problem(
                        self.state, self.config, item, prospect)
                    if problem:
                        problems.append(problem)
                elif not human_reply and (item["kind"] != "sequence" or item["step"] != 1):
                    problems.append("no approved rule for automated replies or follow-ups")
                if not reviewed and not human_reply and (
                    item["subject"] != outreach.SUBJECT
                    or item["body"] != outreach.draft(self.config, prospect)
                ):
                    problems.append("message differs from the evidence-only Czech template")
            if problems:
                await outreach.record_block(self.state, prospect.company_id, problems)
                status = outreach.eligibility_status(problems)
                return status, (
                    "strict outreach: " if strict_outreach else "single-operator mode: "
                ) + "; ".join(problems)[:250]
        workflow = getattr(self.config, "daily_workflow", None)
        if (workflow and workflow.enabled and workflow.mode == "outreach"
                and item["kind"] == "sequence" and item["step"] > 1):
            return "pending_review", "follow-ups are disabled in acquisition mode until separately approved"
        # A suppressed address or domain is never emailed, whatever the kind.
        suppressed = await self.state.is_suppressed(item["to_email"])
        if suppressed:
            return "cancelled", f"suppressed ({suppressed})"
        # Phase-2 Company Quality Gate (universal for cold outreach):
        # an explicit non-APPROVED decision blocks sequences and
        # follow-ups; MISSING history blocks cold first touches
        # (step-1 sequence/first_email) — no legacy fallback. Approved
        # follow-ups to already-contacted prospects keep flowing when
        # no gate row exists yet. Replies are exempt.
        if item["kind"] in ("sequence", "followup", "first_email"):
            gate_decision = await self._quality_gate_decision(prospect)
            is_cold_first = (
                item["kind"] in ("sequence", "first_email") and item.get("step") == 1
            )
            if gate_decision and gate_decision != "APPROVED":
                return "cancelled", f"company quality gate: {gate_decision}"
            if not gate_decision and is_cold_first:
                return "cancelled", "company quality gate: MISSING (no Phase-2 research)"
        if item["kind"] == "reply" and prospect.status in {
            "opted_out", "unsubscribed", "bounced",
        }:
            return "cancelled", f"prospect status '{prospect.status}'"
        if item["kind"] in ("sequence", "followup"):
            # Stop-on-reply / opt-out: never continue a sequence after contact.
            if prospect.status in STOP_STATUSES:
                return "cancelled", f"prospect status '{prospect.status}'"
            # The user already emailed them by hand: whatever rFlow staged
            # (before, during or after that) would be a second email.
            if await self.state.get_setting(MANUAL_SEND_KEY + prospect.id):
                return "cancelled", HAND_SENT_REASON
            # A first email to someone already contacted is always a duplicate.
            if item["kind"] == "sequence" and item["step"] == 1 and prospect.status == "contacted":
                return "cancelled", "already contacted"
            # Someone else at their company answered: the rest of the
            # company gets no more cold email.
            colleague = await self.state.colleague_who_replied(prospect.id)
            if colleague:
                return "cancelled", f"{COLLEAGUE_REPLIED} ({colleague})"
        if item["kind"] == "followup":
            return "pending_review", (
                "ledger follow-up delivery is held until cold-email controls are verified"
            )
        # With Czech-outreach bypass on, skip every downstream
        # compliance / writing-rule / approval gate: the operator has
        # chosen to send on their own responsibility.
        from rflow.config import compliance_of
        if compliance_of(self.config).czech_outreach.bypass:
            return None
        workflow = getattr(self.config, "daily_workflow", None)
        manual_acquisition = bool(
            workflow and workflow.enabled and workflow.mode in ("draft", "outreach"))
        reviewed_acquisition = False
        if manual_acquisition:
            from rflow import reviewed_sending
            reviewed_acquisition = reviewed_sending.enabled(self.config)
        human_approved = _human_approved_outbox_item(item)
        if (manual_acquisition and not human_approved
                and (sending_mode_of(self.config.channels.email) != "automatic"
                     or reviewed_acquisition)):
            return "pending_review", "manual approval is required in acquisition mode"
        # rFlow's writing rules (no dashes, no exclamation marks, no AI
        # phrases): a draft that breaks them waits for an edit instead of
        # going out. Length and shape were checked when it was written, so an
        # edit you made on purpose isn't second-guessed here.
        style = style_problems(item["subject"], item["body"],
                               kind="reply" if item["kind"] == "reply" else "cold",
                               names=_names(prospect), shape=False)
        if style:
            logger.warning(f"Sender: holding email to {item['to_email']}: {style}")
            return "pending_review", (HELD_FOR_REVIEW + "the email " + "; ".join(style))[:300]
        gate = pre_send_check(
            item["to_email"], item["subject"], self._outgoing_body(item),
            prospect=prospect, allow_risky=allow_risky, kind=item["kind"],
            postal_address=compliance_of(self.config).postal_address,
            do_not_contact=live_do_not_contact(self.config),
        )
        if not gate:
            logger.warning(
                f"Sender: gate blocked email to {item['to_email']}: "
                f"{gate.reasons}"
            )
            from rflow import outreach
            status = outreach.eligibility_status(gate.reasons)
            return status, "gate: " + "; ".join(gate.reasons)[:300]
        if (item.get("approved_by") == "autopilot"
                and getattr(self.config.channels.email, "require_approval", True)):
            # Autopilot approved it, and autopilot has since been turned off.
            return "pending_review", AUTOPILOT_OFF_REASON
        if not human_approved and not _autopilot_approved_outbox_item(item):
            return "pending_review", (
                "outbox approval is missing or does not match the current content"
            )
        if not human_approved:
            # Nobody approved this one (autopilot): what a planted
            # instruction would add sends it back to you instead.
            held = autopilot_review(item["subject"], self._outgoing_body(item), self.config,
                                    recipient=item["to_email"])
            if held:
                logger.warning(f"Sender: holding email to {item['to_email']} for review: {held}")
                return "pending_review", (HELD_FOR_REVIEW + "; ".join(held))[:300]
        evidence_policy = getattr(
            getattr(self.config, "evidence", None), "freshness_days", {}
        )
        claim_review = await self.state.validate_outbox_claims(
            item["id"], freshness_days=evidence_policy,
            final_decision=(
                "operator_approved_delivery_check"
                if human_approved
                else "automatic_delivery_check"
            ),
            subject=item["subject"],
            body=self._outgoing_body(item),
        )
        if not claim_review["safe_for_automatic_send"] and not human_approved:
            warning = "; ".join(claim_review.get("warnings") or [
                "one or more claims lack current direct evidence"
            ])
            logger.warning(
                "Sender: holding email to %s for unsupported factual claims.",
                item["to_email"],
            )
            return "pending_review", ("claim validation: " + warning)[:300]
        # Extensions' send rules (rflow.send_hooks): after every built-in
        # check, so they can only hold or cancel, never let through.
        rules = extensions.registry().send_rules
        if rules:
            verdict = await first_verdict(rules, SendCheck(
                item=item, prospect=prospect, config=self.config, state=self.state))
            if verdict:
                logger.info(f"Sender: {verdict[1]} ({item['to_email']})")
                return verdict
        return None

    async def _drain_due(self, *, item_id: str | None = None):
        """Send due, approved outbox items through the provider."""
        if self.precleared is None:
            # Check switched off: cold email no longer waits on it, so a
            # hold recorded while it was on must not stay on Today.
            await clear_hold(self.state)
        loaded = self.inboxes if self.inboxes is not None else await self._load_inboxes()
        # Several inboxes: each email is routed to its thread's inbox. One
        # inbox (the main mailbox only): exactly as before.
        inboxes = loaded if loaded.several else None
        if inboxes is None and not self.provider.is_configured():
            logger.warning(
                f"Sender: mail provider '{self.provider.name}' is not configured "
                "yet — outbox is holding. See CLAUDE.md → provider setup."
            )
            return
        if inboxes is not None and not inboxes.sendable():
            logger.warning("Sender: no inbox can send right now (each is paused or not "
                           "connected) — outbox is holding. See `rflow inboxes list`.")
            return
        # Every email carries the configured logo, or none goes out: a
        # broken logo holds approved email rather than failing it.
        problem = signature_problem(self.config)
        if problem:
            logger.warning(f"Sender: email signature can't be used ({problem}) — outbox is holding.")
            await self.state.note_sends_held(f"{SIGNATURE_HOLD_PREFIX}{problem}")
            return

        workflow = getattr(self.config, "daily_workflow", None)
        acquisition_mode = bool(
            workflow and workflow.enabled and workflow.mode == "outreach")
        configured_cap = self.config.channels.email.max_daily_sends
        from rflow import reviewed_sending
        reviewed = reviewed_sending.enabled(self.config)
        max_daily = min(configured_cap, 5) if acquisition_mode and not reviewed else configured_cap
        sent_today = await self.state.count_outbox_sent_today()
        # Each inbox sends up to MAX_SENDS_PER_CYCLE a cycle; max_daily_sends
        # stays the ceiling on everything sent in a day.
        per_cycle = MAX_SENDS_PER_CYCLE * (len(inboxes.sendable()) if inboxes else 1)
        budget = min(per_cycle, max_daily - sent_today) if (not reviewed or acquisition_mode) else per_cycle
        if item_id is not None:
            budget = min(budget, 1)
        if budget <= 0:
            logger.info(f"Sender: daily send cap reached ({sent_today}/{max_daily}).")
            return
        # Cold email has its own cap under the warmup ramp; replies don't.
        # Counted from local midnight, the day the ramp counts in.
        cold_cap = cold_daily_cap(self.config.channels.email)
        if acquisition_mode and not reviewed:
            cold_cap = min(cold_cap, 5)
        midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        cold_left = cold_cap - await self.state.count_outbox_sent_today(
            kind=("sequence", "followup"),
            since=midnight.astimezone(UTC).replace(tzinfo=None).isoformat())

        now = datetime.now(UTC).replace(tzinfo=None).isoformat()
        # In quiet hours only cold email can go, so only cold email is
        # fetched: replies due ahead of it can't fill the page.
        due = await self.state.get_outbox(
            status="approved", due_before=now, limit=budget * 3,
            skip_unready_follow_ups=True, kind="sequence" if self.cold_only else None,
        )
        # Cold emails held (by an unavailable compliance check, the cold
        # cap, a follow-up's spacing) stay approved and could fill the
        # page above, so replies (and any other kind) are fetched on
        # their own too and never wait behind them. Bounded: one extra
        # query of the same size.
        seen = {item["id"] for item in due}
        unchecked = [] if self.cold_only else await self.state.get_outbox(
            status="approved", due_before=now, limit=budget * 3,
            exclude_kind=("sequence", "followup"),
        )
        extra = [item for item in unchecked if item["id"] not in seen]
        if not self.cold_only and any(item["kind"] == "followup" for item in due):
            seen.update(item["id"] for item in extra)
            sequences = await self.state.get_outbox(
                status="approved", due_before=now, limit=budget * 3,
                skip_unready_follow_ups=True, kind="sequence",
            )
            extra += [item for item in sequences if item["id"] not in seen]
        if self.precleared is not None or reviewed:
            # First emails waiting on Precleared keep their place and could
            # fill the page too, hiding follow-ups to people already cleared,
            # which a stored verdict lets go out. Fetched on their own as well.
            seen.update(item["id"] for item in extra)
            follow_ups = await self.state.get_outbox(
                status="approved", due_before=now, limit=budget * 3,
                skip_unready_follow_ups=True, follow_ups_only=True,
            )
            extra += [item for item in follow_ups if item["id"] not in seen]
        if extra:
            due = sorted(
                due + extra,
                key=lambda i: (i.get("send_at") or "", i.get("created_at") or ""),
            )
        if item_id is not None:
            selected = await self.state.get_outbox_item(item_id)
            scheduled_at = selected.get("send_at") if selected else None
            try:
                scheduled = datetime.fromisoformat(scheduled_at) if scheduled_at else None
                if scheduled and scheduled.tzinfo:
                    scheduled = scheduled.astimezone(UTC).replace(tzinfo=None)
                due_at = datetime.fromisoformat(now)
                is_due = scheduled is None or scheduled <= due_at
            except (TypeError, ValueError):
                is_due = False
            due = ([selected] if selected and selected["status"] == "approved" and is_due
                   else [])
        if not due:
            return

        allow_risky = getattr(self.config.channels.email, "send_to_risky", False)
        window = send_window_of(self.config)
        sent = 0
        sent_cold = 0
        outside_window = 0
        # Set when Precleared can't be asked (allowance used up, network):
        # cold emails wait for a later cycle, replies still go out.
        compliance_paused = False
        held_cold = 0
        # For the Today page and `rflow status`: what held cold email this
        # cycle, how many waited behind it, and whether a fresh call was
        # answered (which clears an earlier hold).
        hold = None
        waiting_on_check = 0
        answered = False
        # Cold emails held this cycle on an "unknown" answer (a fact Precleared
        # couldn't establish), asked about again later.
        unknown_held = 0
        # Addresses Precleared couldn't check this cycle: their other emails
        # aren't asked about again. (self._failing_domains: failures across
        # several domains pause checks.)
        failed_addresses: set[str] = set()
        # Anti-doubling: never send to the same email address twice in one cycle.
        sent_addresses: set[str] = set()
        check_seconds = 0.0
        # Several inboxes: why emails waited on their inbox, by reason.
        inbox_waits: dict[str, int] = {}
        for item in due:
            if sent >= budget:
                break
            from rflow.operator_center import automation_allowed
            if not await automation_allowed(self.state, "outbound_email_sending"):
                break
            if self.cold_only and item["kind"] != "sequence":
                continue  # quiet hours: replies wait for the operator's hours
            provider, inbox = self.provider, None
            if inboxes is not None:
                route = await inboxes.route(item)
                if route.action == "cancel":
                    await self.state.update_outbox_item(
                        item["id"], status="cancelled", error=route.reason)
                    continue
                if route.action == "hold":
                    inbox_waits[route.reason] = inbox_waits.get(route.reason, 0) + 1
                    continue
                inbox = inboxes.get(route.mailbox_id)
                if inbox.sent_this_cycle >= MAX_SENDS_PER_CYCLE:
                    continue
                if item["kind"] in ("sequence", "followup") and inbox.cold_left <= 0:
                    held_cold += 1
                    continue
                provider = inbox.provider
            elif (not reviewed and item["kind"] in ("sequence", "followup")
                  and sent_cold >= cold_left):
                held_cold += 1
                continue
            from rflow import outreach
            if outreach.enabled(self.config) and outreach.sender_problem(provider, self.config):
                await self.state.update_outbox_item(
                    item["id"], expected_status="approved", status="failed",
                    error="strict outreach: unreviewed sending identity/provider")
                continue
            is_cold = item["kind"] in ("sequence", "followup")
            needs_check = self.precleared is not None and is_cold

            prospect = await self.state.get_prospect(item["prospect_id"])
            blocked = await self._blocked(item, prospect, allow_risky)
            if blocked:
                await self.state.update_outbox_item(
                    item["id"], expected_status="approved", status=blocked[0], error=blocked[1])
                continue
            if item["kind"] == "followup" and item.get("provider") != provider.name:
                await self.state.update_outbox_item(
                    item["id"], expected_status="approved", status="pending_review",
                    error="ledger follow-up originating provider is unavailable",
                )
                continue
            # Anti-doubling: skip if we already sent to this address this cycle.
            address = (item["to_email"] or "").strip().lower()
            if address and address in sent_addresses:
                logger.info(
                    f"Sender: anti-double — skipping {item['to_email']}, "
                    f"already sent to this address this cycle")
                await self.state.update_outbox_item(
                    item["id"], expected_status="approved", status="cancelled",
                    error="anti_double: already sent to this address this cycle")
                continue
            if is_cold and item.get("approved_by") == "autopilot":
                policy = (
                    "follow_up_automation"
                    if item["kind"] == "followup" or int(item["step"]) > 1
                    else "initial_cold_outreach"
                )
                if not await automation_allowed(self.state, policy):
                    continue
            order = await self._follow_up_order(item, prospect)
            if order == "wait":
                continue
            if order:
                await self.state.update_outbox_item(item["id"], status=order[0], error=order[1])
                continue
            # The recipient's country when rFlow is sure of it, and the
            # company's and person's names: they go with the compliance
            # check, and a cached verdict is keyed on them.
            country = await self._recipient_country(prospect) if needs_check else ""
            names = await self._recipient_names(prospect) if needs_check else ("", "")
            # Cold email waits for the recipient's send window, however
            # late it was approved; replies don't.
            if (window is not None and is_cold
                    and await self._outside_window(
                        item, await self._zone_or_default(prospect, given=country, names=names),
                        window)):
                outside_window += 1
                continue

            # Optional compliance check (compliance.precleared): one per
            # address, before the first cold email. Replies are never checked.
            receipt_id = ""
            if needs_check:
                company, name = names
                # A stored verdict still counts once checks are paused, so
                # people already cleared keep getting their follow-ups; only
                # new addresses wait for the next cycle.
                clearance = await self.precleared.cached(
                    item["to_email"], self.state, country, company=company, name=name)
                if clearance is None and (compliance_paused
                                          or check_seconds > CHECK_SECONDS_PER_CYCLE):
                    waiting_on_check += 1
                    continue
                address = (item["to_email"] or "").strip().lower()
                if clearance is None and address in failed_addresses:
                    await self._retry_later(item, "the check failed for this address earlier this cycle")
                    continue
                if clearance is None:
                    started = time.monotonic()
                    clearance = await self.precleared.check(
                        item["to_email"], self.state, country, company=company, name=name)
                    check_seconds += time.monotonic() - started
                if clearance.held and not clearance.pause_checks:
                    # Possibly about this address alone: move its email back,
                    # behind other email, and carry on with the rest. Only a
                    # first failure counts towards pausing: an address failing
                    # again says nothing new about Precleared.
                    again = (item.get("error") or "").startswith(RECHECK_PREFIX)
                    failed_addresses.add(address)
                    if not again:
                        self._failing_domains.add(address.rpartition("@")[2])
                    waiting_on_check += 1
                    retry_at = await self._retry_later(item, clearance.reason)
                    logger.warning(
                        f"Sender: Precleared couldn't check {item['to_email']}, trying "
                        f"again after {retry_at:%Y-%m-%d %H:%M} UTC: {clearance.reason}"
                    )
                    if again or len(self._failing_domains) < DOMAINS_FAILING_TO_PAUSE:
                        continue
                if clearance.held:
                    # About Precleared, not just this address: the others
                    # would likely fail too, so no more fresh checks this cycle.
                    compliance_paused = True
                    hold = clearance
                    if clearance.pause_checks:  # else counted just above
                        waiting_on_check += 1
                        if clearance.retry_address:
                            # It may still be this address: don't let it be
                            # first in line, and asked first, every cycle.
                            await self._retry_later(item, clearance.reason)
                    logger.warning(
                        f"Sender: compliance check unavailable, holding cold "
                        f"email until a later cycle: {clearance.reason}"
                    )
                    continue
                if not clearance.cached:
                    answered = True
                    self._failing_domains.clear()
                if clearance.verdict == "unknown" and not clearance.unknown_final:
                    # Not a verdict but a fact Precleared couldn't establish
                    # (usually the recipient's country). Hold the email and
                    # ask again later, in case the fact turns up: a slow
                    # register answers, or the user sets prospect_country or
                    # adds the company's location. The note says what would
                    # settle it. The first retry is soon, for a passing
                    # problem; later ones leave time to fix the config.
                    after = ADDRESS_RETRY_AFTER if clearance.unknown_attempts <= 1 else UNKNOWN_RETRY_AFTER
                    retry_at = await self._retry_later(
                        item, clearance.reason, after=after, prefix=UNKNOWN_HOLD_PREFIX)
                    unknown_held += 1
                    logger.warning(
                        f"Sender: Precleared couldn't settle {item['to_email']} "
                        f"(unknown, answer {clearance.unknown_attempts} of "
                        f"{UNKNOWN_ATTEMPTS}); trying again after "
                        f"{retry_at:%Y-%m-%d %H:%M} UTC: {clearance.reason}"
                    )
                    continue
                if not clearance.allowed:
                    verdict = clearance.verdict
                    if verdict == "unknown":
                        # UNKNOWN_ATTEMPTS answers of unknown on the same facts.
                        verdict = f"unknown after {clearance.unknown_attempts} checks"
                    await self.state.update_outbox_item(
                        item["id"], status="failed",
                        error=f"precleared: {verdict}: {clearance.reason}"[:300],
                    )
                    logger.warning(
                        f"Sender: Precleared held back email to {item['to_email']}: "
                        f"{verdict} ({clearance.reason})"
                    )
                    continue
                receipt_id = clearance.receipt_id
                # Precleared found where the recipient is, and nothing else
                # had: their own window applies from now on.
                if (window is not None and window.recipient_timezone and clearance.country
                        and not prospect.timezone):
                    zone = await self._zone_or_default(prospect, clearance.country)
                    if zone and await self._outside_window(item, zone, window):
                        outside_window += 1
                        continue

            # Claim it. A reply, bounce, hand send or rejection may have
            # cancelled it since the queue was read; then it stays cancelled.
            attempt_id = None
            if str(self.state.db_path).startswith("pg:"):
                strict = compliance_of(self.config).czech_outreach
                if strict.require_recipient_identity_review and strict.require_recipient_authorization:
                    attempt_id = await self.state.claim_postgres_outbox_for_delivery(item["id"])
                else:
                    attempt_id = await self.state.claim_postgres_outbox_for_delivery(
                        item["id"],
                        require_identity_review=strict.require_recipient_identity_review,
                        require_authorization=strict.require_recipient_authorization,
                    )
                claimed = attempt_id is not None
            else:
                claimed = await self.state.claim_outbox_item(item["id"])
            if not claimed:
                continue
            # Send the email as it is now, not as the queue read it: it may
            # have been edited and approved again since.
            claimed_id = item["id"]
            item = await self.state.get_outbox_item(claimed_id)
            if item is None:
                logger.error("Sender: claimed outbox item %s could not be reloaded", claimed_id)
                continue
            if item["status"] != "sending":
                logger.warning("Sender: claimed outbox item %s is no longer sending", claimed_id)
                continue
            if item.get("kind") == "reply" and item.get("approved_by") == "autopilot":
                still_allowed, inbound_id = await _autopilot_reply_still_allowed(
                    self.state, self.config, item)
                if not still_allowed:
                    await self.state.hold_automatic_inbox_reply(
                        item["id"], "guarded automation or a required permission is no longer active",
                        **({"attempt_id": attempt_id} if attempt_id is not None else {}),
                    )
                    if item.get("conversation_id"):
                        await self.state.set_conversation_automation_state(
                            item["conversation_id"], "awaiting_operator",
                            message_id=inbound_id,
                            actor="sender", reason="automatic reply failed final policy recheck",
                            expected_states={"processing", "auto_reply_pending"},
                        )
                    await self.state.log_action(
                        "claude_auto_reply_held", "sender",
                        {"outbox_id": item["id"], "reason": "guarded_permission_changed"},
                    )
                    continue
            # Whatever landed between the checks above and the claim (a reply
            # sets the status before it cancels) is caught here, with fresh
            # data. From now on nothing else can cancel this email.
            prospect = await self.state.get_prospect(item["prospect_id"])
            blocked = await self._blocked(item, prospect, allow_risky)
            if blocked:
                if blocked[0] in ("approved", "pending_review", "cancelled"):
                    await self._release_before_delivery(item["id"], attempt_id, *blocked)
                else:
                    await self.state.update_outbox_item(
                        item["id"], expected_status="sending", status=blocked[0], error=blocked[1])
                continue
            if (item["kind"] == "followup"
                    and (item.get("provider") != provider.name
                         or (item.get("mailbox_id") or "") != (inbox.id if inbox else ""))):
                await self._release_before_delivery(
                    item["id"], attempt_id, "pending_review",
                    "ledger follow-up originating inbox or provider changed",
                )
                continue

            body = self._outgoing_body(item)
            try:
                headers = extra_headers(extensions.registry().send_headers, item)
            except SendHookError as e:
                logger.error(f"Sender: holding email to {item['to_email']}: {e}")
                await self._release_before_delivery(
                    item["id"], attempt_id, "approved", f"held: {e}"[:300],
                )
                continue
            if headers and not getattr(provider, "carries_headers", False):
                # Never send it without them: it waits for an inbox that can.
                await self._release_before_delivery(
                    item["id"], attempt_id, "approved", f"held: {NO_HEADERS_HOLD}",
                )
                continue
            sequence_policy = (
                "follow_up_automation"
                if item["kind"] == "followup" or int(item["step"]) > 1
                else "initial_cold_outreach"
            )
            sequence_policy_blocked = (
                item["kind"] in ("sequence", "followup")
                and item.get("approved_by") == "autopilot"
                and not await automation_allowed(self.state, sequence_policy)
            )
            if (not await automation_allowed(self.state, "outbound_email_sending")
                    or sequence_policy_blocked):
                await self._release_before_delivery(
                    item["id"], attempt_id, "approved", "waiting: operator automation control changed",
                )
                continue
            rate_now = _utcnow()
            rate = await self.state.outbox_send_rate(
                rate_now, exclude_item_id=item["id"])
            hourly_cap = getattr(self.config.channels.email, "max_hourly_sends", 60)
            if rate["hour_count"] >= hourly_cap:
                logger.info(f"Sender: hourly send cap reached ({rate['hour_count']}/{hourly_cap}).")
                await self._release_before_delivery(
                    item["id"], attempt_id, "approved",
                    f"waiting: hourly send cap reached ({hourly_cap})",
                )
                break
            minimum_gap = getattr(
                self.config.channels.email, "min_send_interval_minutes", 0)
            last_sent = rate["last_sent_at"]
            if minimum_gap and last_sent:
                last_sent_at = datetime.fromisoformat(last_sent)
                if last_sent_at.tzinfo is not None:
                    last_sent_at = last_sent_at.astimezone(UTC).replace(tzinfo=None)
                if rate_now < last_sent_at + timedelta(minutes=minimum_gap):
                    logger.info("Sender: waiting for the configured minimum send interval.")
                    await self._release_before_delivery(
                        item["id"], attempt_id, "approved",
                        "waiting: minimum send interval has not elapsed",
                    )
                    break
            extra = {"headers": headers} if headers else {}
            if item["kind"] in ("sequence", "followup") and getattr(provider, "carries_headers", False):
                from_email = (getattr(getattr(self.config, "persona", None), "email", "") or "").strip()
                if from_email and "@" in from_email:
                    lu = list(extra.get("headers") or [])
                    lu.append(("List-Unsubscribe", f"<mailto:{from_email}?subject=odhlasit>"))
                    extra["headers"] = lu
            if provider.name == "smtp" and item["kind"] == "reply":
                from rflow.integrations.smtp_mail import reply_references

                inbound_id = str(item.get("campaign_id") or "").removeprefix("inbox:")
                inbound = await self.state.get_inbox_message(inbound_id) if inbound_id else None
                extra["references"] = reply_references(inbound or {})
            if self._uses_postgres_rate_limits():
                from psycopg import Error as PostgresError
                try:
                    allowed, reason = await self._reserve_postgres_rate_slot(
                        provider, inbox, item, max_daily,
                    )
                except (PostgresError, sqlite3.Error, OSError, ValueError, TypeError) as error:
                    logger.error("Sender: rate-limit reservation failed: %s", error)
                    allowed, reason = False, "rate limiter unavailable"
                if not allowed:
                    await self._release_before_delivery(
                        item["id"], attempt_id, "approved", f"waiting: rate limit: {reason}"[:300],
                    )
                    continue
            from rflow import outreach
            strict_outreach = outreach.enabled(self.config)
            human_reply = outreach.human_reviewed_reply(item)
            if strict_outreach:
                from zoneinfo import ZoneInfo
                day = datetime.now(ZoneInfo(operator_timezone(self.config))).date().isoformat()
                if reviewed:
                    reserved = await reviewed_sending.reserve(
                        self.state, self.config, item, prospect)
                elif human_reply:
                    reserved = True
                else:
                    reserved = await self.state.reserve_outreach_send(
                        item, prospect.company_id, day, min(5, max_daily))
                if not reserved:
                    reason = "strict outreach: paused, daily attempts exhausted or duplicate company"
                    if reviewed:
                        await self._release_before_delivery(
                            item["id"], attempt_id, "approved", reason,
                        )
                    else:
                        await self.state.update_outbox_item(
                            item["id"], expected_status="sending", status="failed", error=reason,
                        )
                    continue
            extra["outreach_permit"] = outreach.SendPermit(
                self.state, item["id"], prospect.id)
            sequence_policy_blocked = (
                item["kind"] in ("sequence", "followup")
                and item.get("approved_by") == "autopilot"
                and not await automation_allowed(self.state, sequence_policy)
            )
            if (not await automation_allowed(self.state, "outbound_email_sending")
                    or sequence_policy_blocked):
                await self._release_before_delivery(
                    item["id"], attempt_id, "approved", "waiting: operator automation control changed",
                )
                continue
            if item.get("kind") == "reply" and item.get("approved_by") == "autopilot":
                still_allowed, inbound_id = await _autopilot_reply_still_allowed(
                    self.state, self.config, item)
                if not still_allowed:
                    await self.state.hold_automatic_inbox_reply(
                        item["id"], "conversation or reply policy changed before delivery",
                        **({"attempt_id": attempt_id} if attempt_id is not None else {}),
                    )
                    if item.get("conversation_id"):
                        await self.state.set_conversation_automation_state(
                            item["conversation_id"], "awaiting_operator",
                            message_id=inbound_id, actor="sender",
                            reason="automatic reply failed final delivery recheck",
                            expected_states={"processing", "auto_reply_pending"},
                        )
                    await self.state.log_action(
                        "claude_auto_reply_held", "sender",
                        {"outbox_id": item["id"], "reason": "final_delivery_recheck"},
                    )
                    continue
                if item["kind"] == "followup":
                    current = await self.state.get_outbox_item(item["id"])
                    if current is None or current["status"] != "sending":
                        if strict_outreach:
                            await self.state.finish_outreach_send(
                                item["id"], "failed", "follow-up no longer sending")
                        logger.warning(
                            "Sender: claimed follow-up %s is unavailable or no longer sending",
                            item["id"],
                        )
                        continue
                    fields = (
                        "kind", "prospect_id", "to_email", "subject", "body",
                        "approved_by", "provider", "mailbox_id", "thread_ref", "in_reply_to",
                    )
                    if any(current.get(field) != item.get(field) for field in fields):
                        if strict_outreach:
                            await self.state.finish_outreach_send(
                                item["id"], "failed", "follow-up changed before delivery")
                        await self._release_before_delivery(
                            item["id"], attempt_id, "pending_review",
                            "ledger follow-up changed before delivery",
                        )
                        continue
            # All pre-send checks pass: send via the centralized gateway.
            # The gateway enforces ContactSuppression, IMAP health,
            # conversation locks, idempotency, kill switch, daily limit,
            # send window, outbox status, and the deterministic gate.
            persona_email = (
                getattr(getattr(self.config, "persona", None), "email", "") or "").strip()
            try:
                envelope = await self.send_gateway.send(
                    item["to_email"], item["subject"], body,
                    conversation_id=item.get("conversation_id", ""),
                    sender_email=persona_email,
                    idempotency_key=item.get("idempotency_key", ""),
                    thread_ref=item.get("thread_ref", ""),
                    in_reply_to=item.get("in_reply_to", ""),
                    outbox_id=item["id"],
                    kind=item.get("kind", "sequence"),
                    step=int(item.get("step", 1)),
                    headers=extra.get("headers", []),
                    extra=extra,
                    provider=self.provider,
                )
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError) as e:
                # It may have gone out before the error: never retry it.
                if not await self._save_delivery_outcome(
                    item["id"], attempt_id, status="failed",
                    error=f"{MAYBE_SENT_PREFIX}gateway error: {e}"[:300],
                ):
                    break
                if strict_outreach:
                    await self.state.finish_outreach_send(item["id"], "uncertain", type(e).__name__)
                await self._record_claim_delivery(
                    item, body, decision="gateway_outcome_uncertain",
                    confirmation={
                        "provider": provider.name, "status": "unknown",
                        "error_type": type(e).__name__,
                    },
                )
                logger.warning(f"Sender: gateway send to {item['to_email']} raised: {e}")
                if not await self._record_postgres_rate_result(False):
                    break
                continue
            if not envelope.ok:
                    # Daily-limit deferral: the gateway already returned the
                    # outbox row to 'approved' without calling the provider.
                    # Do not burn a strict-outreach attempt or a rate-limiter
                    # failure for a send that simply waits until tomorrow.
                    if envelope.decision == SendDecision.BLOCKED_DAILY_LIMIT:
                        logger.warning(
                            f"Sender: daily limit deferred send to "
                            f"{item['to_email']}: {envelope.error}")
                        break
                    # Operator/bounce pause: gateway deferred the row back
                    # to 'approved'. Stop the cycle; resuming requires
                    # explicit operator action (never automatic).
                    if envelope.decision == SendDecision.BLOCKED_KILL_SWITCH:
                        logger.warning(
                            f"Sender: sending paused, cycle stopped: "
                            f"{envelope.error}")
                        break
                    # Follow-up not yet eligible (4-business-day rule): the
                    # gateway already returned the row to 'approved'. Skip
                    # this item without burning attempts; do not stop the
                    # cycle, other contacts may already be eligible.
                    if envelope.decision == SendDecision.BLOCKED_FOLLOWUP_EARLY:
                        logger.warning(
                            f"Sender: follow-up deferred until eligibility for "
                            f"{item['to_email']}: {envelope.error}")
                        continue
                    # Global first-touch already consumed (v64): another
                    # campaign/approval path already sent the initial
                    # outreach. The gateway failed this outbox row; skip
                    # without burning a rate-limiter attempt.
                    if envelope.decision == SendDecision.BLOCKED_DUPLICATE_FIRST_TOUCH:
                        logger.warning(
                            f"Sender: duplicate first-touch blocked for "
                            f"{item['to_email']}: {envelope.error}")
                        continue
                    # Uncertain provider outcome: the message may have gone
                    # out. Never retry it; record it as uncertain.
                    if getattr(envelope, "uncertain", False):
                        await self._record_claim_delivery(
                            item, body, decision="provider_outcome_uncertain",
                            confirmation={
                                "provider": provider.name,
                                "status": "unknown",
                                "message_id": str(getattr(envelope, "message_id", "") or ""),
                                "error_type": str(envelope.error or "").split(":", 1)[0][:80],
                            },
                        )
                        if strict_outreach:
                            await self.state.finish_outreach_send(
                                item["id"], "uncertain", envelope.error)
                        if not await self._record_postgres_rate_result(False):
                            break
                        continue
                    # Gateway already marked outbox as failed with a reason.
                    logger.warning(
                        f"Sender: gateway blocked send to {item['to_email']}: {envelope.error}")
                    if strict_outreach:
                        await self.state.finish_outreach_send(
                            item["id"], "failed", envelope.error)
                    await self._record_claim_delivery(
                        item, body, decision="gateway_blocked",
                        confirmation={
                            "provider": provider.name,
                            "status": "blocked",
                            "error_type": envelope.reason,
                        },
                    )
                    if not await self._record_postgres_rate_result(False):
                        break
                    continue
            result = envelope
            if not result.ok and not result.uncertain and result.error.startswith("signature:"):
                # The logo broke after this drain checked it, and the provider
                # refused before sending: this email waits, like the others.
                if not await self._release_before_delivery(
                    item["id"], attempt_id, "approved", "",
                ):
                    break
                if strict_outreach:
                    await self.state.finish_outreach_send(item["id"], "failed", result.error)
                await self._record_claim_delivery(
                    item, body, decision="provider_refused_before_send",
                    confirmation={
                        "provider": provider.name, "status": "refused",
                        "error_type": "signature",
                    },
                )
                await self.state.note_sends_held(SIGNATURE_HOLD_PREFIX + result.error[10:].strip())
                logger.warning(f"Sender: {result.error} — outbox is holding.")
                break
            if not result.ok:
                # The provider says it may have accepted it: never retry, and
                # say so, as for a send that raised.
                prefix = MAYBE_SENT_PREFIX if getattr(result, "uncertain", False) else ""
                if not await self._save_delivery_outcome(
                    item["id"], attempt_id, status="failed", error=f"{prefix}{result.error}"[:300],
                ):
                    break
                if strict_outreach:
                    await self.state.finish_outreach_send(
                        item["id"], "uncertain" if result.uncertain else "failed", result.error,
                    )
                await self._record_claim_delivery(
                    item, body,
                    decision=(
                        "provider_outcome_uncertain" if getattr(result, "uncertain", False)
                        else "provider_rejected"
                    ),
                    confirmation={
                        "provider": provider.name,
                        "status": "unknown" if getattr(result, "uncertain", False) else "rejected",
                        "message_id": str(getattr(result, "message_id", "") or ""),
                        "error_type": str(result.error or "").split(":", 1)[0][:80],
                    },
                )
                if not await self._record_postgres_rate_result(False):
                    break
                continue

            note_inbox = {"mailbox_id": inbox.id, "provider": provider.name} if inbox is not None else {}
            now_iso = datetime.now(UTC).replace(tzinfo=None).isoformat()
            # A note that the check moved it back no longer applies.
            note = {"error": ""} if (item.get("error") or "").startswith(MOVED_BACK_PREFIXES) else {}
            if not await self._save_delivery_outcome(
                item["id"], attempt_id, status="sent", sent_at=now_iso, body=body,
                message_id=result.message_id, thread_ref=result.thread_ref, **note,
                references_header=str(extra.get("references") or ""), **note_inbox,
            ):
                break
            if strict_outreach:
                await self.state.finish_outreach_send(item["id"], "sent", result.error)

            # Route through OutreachLedger: mark sent and schedule follow-up.
            # This is the single source of truth for contact/message tracking
            # and follow-up scheduling. Emails sent without going through the
            # ledger bypass follow-up scheduling and contact deduplication.
            try:
                if item["kind"] in ("sequence", "followup") and prospect:
                    db_path = self.state.db_path if hasattr(self.state, "db_path") else "/opt/rflow/data/rflow.db"
                    ledger = OutreachLedger(db_path)
                    company_name = (getattr(prospect, "company", "") or "").strip()
                    contact_name = ""
                    if getattr(prospect, "first_name", "") or getattr(prospect, "last_name", ""):
                        contact_name = f"{getattr(prospect, 'first_name', '')} {getattr(prospect, 'last_name', '')}".strip()
                    campaign_id = item.get("campaign_id", "") or f"camp-{item['id'][:8]}"
                    reservation = ledger.reserve_first_email(
                        email=item["to_email"],
                        company_name=company_name,
                        contact_name=contact_name,
                        source="outbox",
                        campaign_id=campaign_id,
                        message_type="followup" if item["kind"] == "followup" else "first_email",
                    )
                    if reservation.success:
                        sent_at = datetime.fromisoformat(now_iso) if now_iso else datetime.now(UTC)
                        ledger.mark_sent(
                            reservation.message_id,
                            provider_message_id=result.message_id or "",
                            sent_at=sent_at,
                        )
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError) as e:
                logger.warning(f"Sender: ledger mark_sent failed for {item['to_email']}: {e}")
            sent += 1
            if item["kind"] in ("sequence", "followup"):
                sent_cold += 1
            address = (item["to_email"] or "").strip().lower()
            if address:
                sent_addresses.add(address)
            if inbox is not None:
                inbox.sent_this_cycle += 1
                if item["kind"] in ("sequence", "followup"):
                    inbox.sent_today += 1
            await self._record_claim_delivery(
                item, body, decision="provider_confirmed_sent",
                confirmation={
                    "provider": provider.name, "status": "accepted",
                    "message_id": result.message_id,
                    "thread_ref": result.thread_ref,
                },
            )
            if prospect.status in ("new", "queued"):
                await self.state.update_prospect_status(prospect.id, "contacted")

            # A sent reply belongs in its conversation thread.
            if item["kind"] == "reply" and item.get("conversation_id"):
                try:
                    convo = await self.state.get_conversation(item["conversation_id"])
                    if convo:
                        from rflow.models.conversation import Message
                        convo.thread.append(
                            Message(
                                sender=(
                                    item["approved_by"]
                                    if item.get("kind") == "reply"
                                    and item.get("approved_by") not in ("", "autopilot", "earlier")
                                    else "rflow"
                                ),
                                content=item["body"],
                            )
                        )
                        await self.state.update_conversation(
                            convo.id, thread_json=convo.thread_json(), status="open"
                        )
                except (sqlite3.Error, OSError) as e:
                    logger.debug(f"Sender: convo append failed: {e}")
            details = {
                "outbox_id": item["id"],
                "to": item["to_email"], "step": item["step"],
                "kind": item["kind"], "provider": provider.name,
                "smtp_code": getattr(result, "smtp_code", None),
                "smtp_attempts": getattr(result, "smtp_attempts", 0),
            }
            if inbox is not None:
                details["from"] = inbox.address
            if receipt_id:
                details["precleared_receipt"] = receipt_id
            if item["kind"] == "reply" and item.get("approved_by"):
                details["approved_by"] = item["approved_by"]
            await self.state.log_action(
                action_type="email_sent",
                agent="sender",
                details=details,
            )
            logger.info(
                f"Sender: sent step {item['step']} to {item['to_email']} "
                f"via {provider.name}"
                + (f" from {inbox.address}." if inbox is not None else ".")
            )
            if not await self._record_postgres_rate_result(True):
                break
            # Human-ish pacing BETWEEN sends (not after the last, and never
            # in tests where pacing is disabled).
            if self.send_pacing and sent < budget:
                await asyncio.sleep(random.uniform(*SEND_JITTER_SECONDS))

        self.compliance_held = compliance_paused
        for reason, count in inbox_waits.items():
            logger.info(f"Sender: {count} email(s) wait: {reason}.")
        if outside_window:
            logger.info(
                f"Sender: {outside_window} cold email(s) wait for the recipient's "
                f"send window ({window.start}-{window.end} their time).")
        if unknown_held:
            logger.info(
                f"Sender: {unknown_held} cold email(s) wait on a fact Precleared couldn't "
                f"establish; the Outbox says what would settle each one.")
        if self.precleared is not None:
            if hold is not None:
                # The page read above stops at a few times the cycle's
                # budget; count every cold email still waiting on the check:
                # due with no stored verdict to go on, or moved back by it.
                waiting_on_check = max(waiting_on_check, await self.state.count_due_cold_outbox(
                    now, has_cached_verdict=self._has_cached_verdict,
                    moved_back_prefix=RECHECK_PREFIX))
                await record_hold(self.state, hold, waiting_on_check)
            elif answered:
                await clear_hold(self.state)
        if held_cold and inboxes is not None:
            logger.info(f"Sender: {held_cold} cold email(s) wait for their inbox's daily cap. "
                        "Replies still go out. See `rflow inboxes list`.")
        elif held_cold:
            warmup = getattr(self.config.channels.email, "warmup", None)
            days = warmup.days_in() if warmup is not None else None
            if days is not None and cold_cap < max_daily:
                logger.info(
                    f"Sender: warmup day {days}: {held_cold} cold email(s) wait; today's "
                    f"cold cap is {cold_cap}. Replies still go out. See `rflow warmup`.")
            else:
                logger.info(f"Sender: cold email cap reached for today ({cold_cap}).")
        if sent_cold:
            await self.state.remember_footer_lines(compliance_footer_lines(self.config))
            notice = compliance_notice(self.config)
            if notice:
                logger.warning(f"Sender: {notice}")
        if sent:
            logger.info(f"Sender: {sent} email(s) sent this cycle "
                        f"({sent_today + sent}/{max_daily} today).")


def _names(prospect) -> list[str]:
    """The prospect's own name and company: never read as an AI tell."""
    if prospect is None:
        return []
    return [n for n in (prospect.company, prospect.first_name, prospect.last_name) if n]
