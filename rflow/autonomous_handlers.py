"""Real job handlers for autonomous runtime using actual rFlow agents."""

import asyncio
import json
import logging
from typing import Any

from rflow.agents.scout import Scout
from rflow.agents.writer import Writer
from rflow.agents.sender import Sender
from rflow.agents.handler import Handler
from rflow.agents.analyst import Analyst
from rflow.autonomous_runtime import JobHandler, Job, RuntimeContext, AutonomousRuntime, JobPriority
from rflow.brain import Brain
from rflow.config import rFlowConfig, EnvConfig, sending_mode_of
from rflow.state import StateManager
from rflow import outreach
from rflow.sender_health import DeliverabilityGuardian, WarmupScheduler
from rflow.mailboxes import load_inboxes
from rflow.operator_center import (
    analyze_inbox_message,
    automatic_reply_allowed,
    automatic_reply_capacity_available,
    automation_allowed,
    controls,
    reply_mode_status,
    stage_inbox_reply,
    sync_provider,
)
from rflow.sending_mode import sync_sending_mode
from rflow.integrations.mail_provider import NATIVE_PROVIDERS

logger = logging.getLogger("rflow.autonomous_handlers")


class RealDiscoveryHandler(JobHandler):
    """Real handler for discovery/prospecting jobs using Scout agent."""

    @property
    def job_type(self) -> str:
        return "discovery"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.scout = Scout(brain, state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        logger.info("Running discovery cycle via Scout agent")
        await self.scout.run()

        summary = await self.scout.state.get_state_summary()
        return {
            "prospects_found": summary.get("prospects", {}).get("new", 0),
            "companies_discovered": summary.get("companies", {}).get("new", 0),
            "mock": False,
        }


class RealProfilingHandler(JobHandler):
    """Real handler for profiling jobs using Scout's profiling."""

    @property
    def job_type(self) -> str:
        return "profiling"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.scout = Scout(brain, state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        logger.info("Profiling companies")
        from rflow.pipeline import run_profile_stage
        result = await run_profile_stage(self.scout.state, limit=1, config=self.scout.config)

        return {
            "profiled": result[0] if result else 0,
            "mock": False,
        }


class RealEmailVerificationHandler(JobHandler):
    """Real handler for email verification jobs."""

    @property
    def job_type(self) -> str:
        return "email_verification"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.scout = Scout(brain, state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        logger.info("Verifying prospect emails")
        # Look up unverified emails from prospects/contacts
        from rflow.integrations.email_finder import verify_published_address

        verified = 0
        async with self.scout.state._connect() as db:
            async with db.execute(
                """SELECT DISTINCT email FROM prospects
                   WHERE email IS NOT NULL AND email != ''
                     AND (email_status IS NULL OR email_status = 'guess')
                   LIMIT 10"""
            ) as cursor:
                rows = await cursor.fetchall()
        for row in rows:
            email = row[0]
            if not email:
                continue
            result = await verify_published_address(email, self.scout.env)
            if result:
                verified += 1

        return {"verified": verified, "mock": False}


class RealDraftGenerationHandler(JobHandler):
    """Real handler for draft generation jobs using Writer agent."""

    @property
    def job_type(self) -> str:
        return "draft_generation"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.writer = Writer(brain, state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        logger.info("Generating drafts for prospects")
        max_prospects = job.payload.get("max_prospects", 1)
        result = await self.writer.run(max_prospects=max_prospects)

        return {
            "drafts_created": result if isinstance(result, int) else 1,
            "mock": False,
        }


class RealInboxPollingHandler(JobHandler):
    """Real handler for inbox polling jobs using Handler agent."""

    @property
    def job_type(self) -> str:
        return "inbox_polling"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.handler = Handler(brain, state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        safety_only = job.payload.get("safety_only", False)
        logger.info(f"Polling inbox (safety_only={safety_only})")
        await self.handler.run(safety_only=safety_only)

        return {
            "polled": True,
            "new_messages": 0,
            "mock": False,
        }



class RealFollowupHandler(JobHandler):
    """Real handler for follow-up scheduling jobs."""

    @property
    def job_type(self) -> str:
        return "followup_scheduling"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.sender = Sender(brain, state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        logger.info("Scheduling follow-ups")
        from rflow.outreach_ledger import schedule_followups, OutreachLedger
        ledger = OutreachLedger(self.sender.state.db_path if hasattr(self.sender.state, "db_path") else "/opt/rflow/data/rflow.db")
        count = schedule_followups(self.sender.state, self.sender.config)

        return {
            "scheduled": True,
            "followup_count": count,
            "mock": False,
        }


class RealSenderHandler(JobHandler):
    """Real handler for sending jobs using Sender agent."""

    @property
    def job_type(self) -> str:
        return "send_campaign"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.sender = Sender(brain, state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        cold_only = job.payload.get("cold_only", False)
        self.sender.cold_only = cold_only

        logger.info(f"Running sender (cold_only={cold_only})")
        await self.sender.run()

        return {
            "sent": True,
            "cold_only": cold_only,
            "mock": False,
        }


class RealIcfScoreHandler(JobHandler):
    """Real handler for ICF scoring jobs."""

    @property
    def job_type(self) -> str:
        return "icf_score"

    def __init__(self, state: StateManager, config: rFlowConfig):
        from rflow.icf_scorer import ICFScorer
        self.scorer = ICFScorer(state, config)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        prospect_id = job.payload.get("prospect_id")
        company_id = job.payload.get("company_id")
        batch_size = job.payload.get("batch_size", 50)
        force_recalculate = job.payload.get("force_recalculate", False)

        results = []

        if prospect_id:
            result = await self.scorer.score_prospect(prospect_id)
            results.append({
                "prospect_id": result.prospect_id,
                "total_score": result.total_score,
                "dimensions": {
                    "icp_fit": result.icp_fit.score,
                    "contactability": result.contactability.score,
                    "purchase_intent": result.purchase_intent.score,
                    "operational_fit": result.operational_fit.score,
                },
            })
        elif company_id:
            prospects = await self.scorer.state.get_prospects_by_company(company_id)
            for prospect in prospects[:batch_size]:
                try:
                    result = await self.scorer.score_prospect(prospect["id"])
                    results.append({
                        "prospect_id": result.prospect_id,
                        "total_score": result.total_score,
                        "dimensions": {
                            "icp_fit": result.icp_fit.score,
                            "contactability": result.contactability.score,
                            "purchase_intent": result.purchase_intent.score,
                            "operational_fit": result.operational_fit.score,
                        },
                    })
                except Exception as e:
                    logger.warning(f"Failed to score prospect {prospect['id']}: {e}")
        else:
            prospects = await self.scorer.state.get_prospects_by_status("new")
            prospect_ids = [p.id for p in prospects[:batch_size]]
            scored = await self.scorer.score_batch(prospect_ids)
            for result in scored:
                results.append({
                    "prospect_id": result.prospect_id,
                    "total_score": result.total_score,
                    "dimensions": {
                        "icp_fit": result.icp_fit.score,
                        "contactability": result.contactability.score,
                        "purchase_intent": result.purchase_intent.score,
                        "operational_fit": result.operational_fit.score,
                    },
                })

        return {
            "scored": len(results),
            "results": results,
            "mock": False,
        }


class RealDecisionMakerHandler(JobHandler):
    """Real handler for decision-maker selection jobs."""

    @property
    def job_type(self) -> str:
        return "decision_maker_select"

    def __init__(self, state: StateManager, config: rFlowConfig):
        from rflow.decision_maker_selector import DecisionMakerSelector
        self.selector = DecisionMakerSelector(state, config)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        company_id = job.payload.get("company_id")
        batch_size = job.payload.get("batch_size", 50)
        force_recalculate = job.payload.get("force_recalculate", False)

        if company_id:
            result = await self.selector.select_for_company(company_id)
            return {
                "company_id": company_id,
                "selected": result.primary_dm_id,
                "verification_tier": result.primary_dm_verification_state,
                "mock": False,
            }
        else:
            prospects = await self.selector.state.get_prospects_by_status("new")
            seen = set()
            company_ids = []
            for p in prospects:
                cid = p.company_id
                if cid and cid not in seen:
                    seen.add(cid)
                    company_ids.append(cid)
            results = await self.selector.select_batch(company_ids[:batch_size])
            return {
                "processed": len(results),
                "results": [
                    {
                        "company_id": r.company_id,
                        "selected": r.primary_dm_id,
                        "verification_tier": r.primary_dm_verification_state,
                    }
                    for r in results
                ],
                "mock": False,
            }


def create_real_runtime(
    brain: Brain,
    state: StateManager,
    config: rFlowConfig,
    env: EnvConfig,
) -> "AutonomousRuntime":
    """Create an autonomous runtime with real handlers using actual agents."""
    from rflow.autonomous_runtime import AutonomousRuntime

    runtime = AutonomousRuntime(state, config, mock_mode=False)

    # Register real handlers
    runtime.register_handler(RealDiscoveryHandler(brain, state, config, env))
    runtime.register_handler(RealProfilingHandler(brain, state, config, env))
    runtime.register_handler(RealEmailVerificationHandler(brain, state, config, env))
    runtime.register_handler(RealDraftGenerationHandler(brain, state, config, env))
    runtime.register_handler(RealInboxPollingHandler(brain, state, config, env))
    runtime.register_handler(RealImapListenerHandler(brain, state, config, env))
    runtime.register_handler(RealReplyClassificationHandler(brain, state, config, env))
    runtime.register_handler(RealFollowupHandler(brain, state, config, env))
    runtime.register_handler(RealSenderHandler(brain, state, config, env))
    runtime.register_handler(RealIcfScoreHandler(state, config))
    runtime.register_handler(RealDecisionMakerHandler(state, config))
    runtime.register_handler(RealWarmupHandler(state, config, env))
    runtime.register_handler(RealDeliverabilityCheckHandler(state, config, env))

    return runtime


async def setup_default_schedules(runtime: AutonomousRuntime) -> None:
    """Set up default job schedules for the autonomous pipeline."""
    schedules = [
        # Discovery: every 30 minutes during business hours
        {
            "name": "discovery_cycle",
            "job_type": "discovery",
            "payload_json": json.dumps({"limit": 10}),
            "cron_expression": "*/30 9-18 * * 1-5",  # Every 30 min, 9am-6pm, Mon-Fri
            "enabled": True,
        },
        # Profiling: every 15 minutes
        {
            "name": "profiling_cycle",
            "job_type": "profiling",
            "payload_json": json.dumps({}),
            "cron_expression": "*/15 * * * *",
            "enabled": True,
        },
        # Email verification: every 10 minutes
        {
            "name": "email_verification_cycle",
            "job_type": "email_verification",
            "payload_json": json.dumps({}),
            "cron_expression": "*/10 * * * *",
            "enabled": True,
        },
        # Draft generation: every 20 minutes
        {
            "name": "draft_generation_cycle",
            "job_type": "draft_generation",
            "payload_json": json.dumps({"max_prospects": 5}),
            "cron_expression": "*/20 9-18 * * 1-5",
            "enabled": True,
        },
        # Inbox polling: every 5 minutes
        {
            "name": "inbox_polling_cycle",
            "job_type": "inbox_polling",
            "payload_json": json.dumps({"safety_only": False}),
            "cron_expression": "*/5 * * * *",
            "enabled": True,
        },
        # Reply classification: every 10 minutes
        {
            "name": "reply_classification_cycle",
            "job_type": "reply_classification",
            "payload_json": json.dumps({}),
            "cron_expression": "*/10 * * * *",
            "enabled": True,
        },
        # Follow-up scheduling: every hour
        {
            "name": "followup_scheduling_cycle",
            "job_type": "followup_scheduling",
            "payload_json": json.dumps({}),
            "cron_expression": "0 * * * *",
            "enabled": True,
        },
        # Send campaign: every 10 minutes within the 09:00-20:00 send
        # window, every day. Weekends are allowed — the atomic
        # DailySendingGuard (rflow/daily_guard.py) enforces the hard
        # Europe/Prague daily maximum (15/15/20/25, then 30) for all sends.
        {
            "name": "send_campaign",
            "job_type": "send_campaign",
            "payload_json": json.dumps({}),
            "cron_expression": "*/10 9-20 * * *",
            "enabled": True,
        },
        # ICF scoring: every 30 minutes
        {
            "name": "icf_scoring_cycle",
            "job_type": "icf_score",
            "payload_json": json.dumps({"batch_size": 50}),
            "cron_expression": "*/30 * * * *",
            "enabled": True,
        },
        # Decision maker selection: every hour
        {
            "name": "decision_maker_cycle",
            "job_type": "decision_maker_select",
            "payload_json": json.dumps({"batch_size": 50}),
            "cron_expression": "0 * * * *",
            "enabled": True,
        },
        # Warmup: every hour
        {
            "name": "warmup_cycle",
            "job_type": "warmup",
            "payload_json": json.dumps({}),
            "cron_expression": "0 * * * *",
            "enabled": True,
        },
        # Deliverability check: every 6 hours
        {
            "name": "deliverability_check_cycle",
            "job_type": "deliverability_check",
            "payload_json": json.dumps({}),
            "cron_expression": "0 */6 * * *",
            "enabled": True,
        },
        # IMAP listener: every 15 minutes (runs for 5 minutes each time)
        {
            "name": "imap_listener_cycle",
            "job_type": "imap_listener",
            "payload_json": json.dumps({"duration_seconds": 300, "safety_only": False}),
            "cron_expression": "*/15 * * * *",
            "enabled": True,
        },
    ]

    for sched in schedules:
        try:
            await runtime.add_schedule(
                name=sched["name"],
                job_type=sched["job_type"],
                payload=json.loads(sched["payload_json"]),
                cron_expression=sched["cron_expression"],
                enabled=sched["enabled"],
            )
            logger.info(f"Added schedule: {sched['name']}")
        except Exception as e:
            logger.warning(f"Failed to add schedule {sched['name']}: {e}")


async def setup_default_schedules_for_env(runtime: AutonomousRuntime, environment: str = "production") -> None:
    """Set up default job schedules for a specific environment."""
    # The runtime's add_schedule method will handle environment
    await setup_default_schedules(runtime)


class RealWarmupHandler(JobHandler):
    """Real handler for warmup jobs."""

    @property
    def job_type(self) -> str:
        return "warmup"

    def __init__(self, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.warmup_scheduler = WarmupScheduler(state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        logger.info("Running warmup cycle")
        await self.warmup_scheduler.initialize()
        report = await self.warmup_scheduler.run_once()

        return {
            "sent": report.sent,
            "received": report.received,
            "members": len(report.members),
            "detail": report.detail,
            "mock": False,
        }


class RealImapListenerHandler(JobHandler):
    """Real handler for IMAP listener - runs continuous inbox polling."""

    @property
    def job_type(self) -> str:
        return "imap_listener"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.brain = brain
        self.state = state
        self.config = config
        self.env = env
        self.provider = None
        self._running = False

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        duration_seconds = job.payload.get("duration_seconds", 300)  # Default 5 minutes
        safety_only = job.payload.get("safety_only", False)

        logger.info(f"Starting IMAP listener for {duration_seconds}s (safety_only={safety_only})")

        # Check if native provider is configured
        from rflow.integrations.mail_provider import get_mail_provider
        self.provider = get_mail_provider(self.config, self.env)
        if not self.provider.is_configured():
            logger.warning("No native mail provider configured, skipping IMAP listener")
            return {"listened": False, "reason": "no_provider", "mock": False}

        # Load inboxes
        inboxes = await load_inboxes(self.state, self.config, self.env, self.provider)
        if not inboxes.several and not self.provider.is_configured():
            return {"listened": False, "reason": "no_inboxes", "mock": False}

        self._running = True
        start_time = asyncio.get_event_loop().time()
        total_processed = 0
        complete = True

        try:
            while self._running and (asyncio.get_event_loop().time() - start_time) < duration_seconds:
                # Check for global pause
                if context.is_paused():
                    logger.info("Global pause detected, stopping IMAP listener")
                    break

                # Process each inbox
                for inbox in inboxes.readers():
                    if not self._running:
                        break
                    if not await self._process_inbox(inbox, safety_only):
                        complete = False
                    total_processed += 1

                # Short sleep between cycles
                await asyncio.sleep(30)

        except asyncio.CancelledError:
            logger.info("IMAP listener cancelled")
        except Exception as e:
            logger.error(f"IMAP listener error: {e}")
            complete = False
        finally:
            self._running = False

        return {
            "listened": True,
            "duration_seconds": duration_seconds,
            "inboxes_processed": total_processed,
            "complete": complete,
            "mock": False,
        }

    async def _process_inbox(self, inbox, safety_only: bool) -> bool:
        """Process a single inbox."""
        label = f"{inbox.address} ({inbox.provider.name})"
        try:
            from rflow.operator_center import controls, reply_mode_status, automation_allowed
            await sync_sending_mode(self.config, self.state)

            options = await controls(self.state)
            reply_mode = await reply_mode_status(self.state)

            if (not safety_only and not await automation_allowed(
                    self.state, "inbox_synchronization")):
                logger.warning(f"{label}: inbox sync is paused")
                return False

            async def persist_safety(message, message_id):
                await self._process_inbox_safety(message, message_id, inbox.id)

            report = await sync_provider(
                self.state, inbox.provider, inbox.id or "", on_message=persist_safety)

            # Update IMAP health state for the send gateway.
            if report["status"] == "completed":
                await self.state.set_imap_health("HEALTHY")
            else:
                await self.state.set_imap_health("ERROR")
                logger.error(f"{label}: {report.get('error', 'inbox sync failed')}")
                return False

            if (not safety_only
                    and await automation_allowed(self.state, "claude_email_analysis")):
                analysis_failed = False
                for candidate in await self.state.list_inbox_analysis_candidates():
                    message_id = candidate["id"]
                    if await self.state.is_suppressed(candidate["from_email"]):
                        await self.state.update_inbox_message(
                            message_id, folder="needs_attention", category="spam",
                            analysis_error="Suppressed contact; automatic analysis skipped.",
                        )
                        continue
                    attempt = await self.state.begin_inbox_analysis(
                        message_id, 3)
                    if not attempt:
                        continue
                    try:
                        analysis = await analyze_inbox_message(
                            self.state, message_id, self.brain, self.config, automatic=True)
                        if not analysis.get("draft_reply"):
                            continue
                        send_automatically = (
                            reply_mode["mode"] == "guarded_automation"
                            and analysis.get("review", {}).get("decision") == "PASS"
                            and await automatic_reply_allowed(
                                self.state, analysis["category"])
                            and await automation_allowed(
                                self.state, "claude_automatic_replies")
                            and await automation_allowed(self.state, "outbound_email_sending")
                            and self.config.channels.email.provider != "instantly"
                            and sending_mode_of(self.config.channels.email) == "automatic"
                            and analysis["category"] not in options["approval_categories"]
                        )
                        if send_automatically:
                            await stage_inbox_reply(
                                self.state, message_id, analysis["draft_reply"],
                                automatic=True, from_automation=True)
                    except Exception as e:
                        logger.error(f"Analysis failed for {message_id}: {e}")
                        analysis_failed = True
                    finally:
                        await self.state.complete_inbox_analysis(message_id)

                if analysis_failed:
                    return False

            return True

        except Exception as e:
            logger.error(f"Failed to process inbox {label}: {e}")
            return False

    async def _process_inbox_safety(self, message, message_id: str, mailbox_id: str | None):
        """Process inbox message for safety (opt-outs, bounces, replies).

        On a genuine reply: record the reply in ContactSuppression (irreversible
        REPLIED state), cancel all pending follow-ups, and record in the
        OutreachLedger. Idempotent across repeated IMAP syncs.
        """
        from rflow.operator_center import strip_quoted_reply, _opt_out_reason
        from rflow.outreach_ledger import OutreachLedger as Ledger
        from rflow.imap_reply import (
            ReplyProcessor, normalize_email_address, extract_email_from_header,
            extract_message_ids, normalize_message_id,
        )

        def _field(name, default=""):
            if isinstance(message, dict):
                return message.get(name, default)
            return getattr(message, name, default) or default

        address = str(_field("from_email") or "").strip().lower()
        text = str(_field("body") or _field("text") or "").strip()
        reply_id = str(_field("provider_id") or _field("provider_uid")
                       or _field("message_id") or message_id or "")
        imap_msg_id = str(_field("message_id") or "")
        in_reply_to = str(_field("in_reply_to") or "")
        references = str(_field("references_header") or _field("references") or "")
        thread_ref = str(_field("thread_ref") or "")
        subject = str(_field("subject") or "")
        conversation_id = str(_field("conversation_id") or "")
        headers = _field("headers", {}) or {}
        is_bounce = bool(_field("is_bounce", False))

        if not address or not text or not reply_id or await self.state.is_reply_processed(reply_id):
            return

        async def _record_event(email, classification):
            fn = getattr(self.state, "record_reply_event", None)
            if fn is None:
                return
            try:
                import inspect
                res = fn(email, classification, message_id=imap_msg_id or reply_id,
                         thread_ref=thread_ref, conversation_id=conversation_id)
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.warning(f"comm-state sync failed for {email}: {exc}")

        # ── Bounce handling: the sender is the mail system, not the
        # recipient. Suppress only addresses that look like the failed
        # recipient and are known contacts/prospects. This path must
        # converge with Handler._handle_bounce: same classification,
        # same rate accounting, same kill switch — otherwise a bounce
        # consumed here would never trip the bounce guard. ──
        if is_bounce:
            from types import SimpleNamespace as _NS
            from rflow.agents.handler import (
                BOUNCE_COUNT_KEY as _BCK, KILL_SWITCH_KEY as _KSK,
                _bounce_class, _bounce_recipient, _is_delay_dsn,
            )
            _msg = _NS(subject=subject, body=text,
                       headers=headers if isinstance(headers, dict) else {},
                       in_reply_to=in_reply_to, message_id=imap_msg_id or reply_id)
            if _is_delay_dsn(_msg):
                await self.state.log_action(
                    action_type="bounce_delay", agent="autonomous_handler",
                    details={"prospect": _bounce_recipient(_msg) or "unknown",
                             "original_message_id": in_reply_to or "",
                             "bounce_message_id": imap_msg_id or reply_id})
                await self.state.mark_reply_processed(reply_id)
                return
            bounce_class = _bounce_class(_msg)
            import re as _re
            candidates = {
                m.strip().lower() for m in
                _re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
                            text + " " + " ".join(str(v) for v in headers.values()))
            } - {address}
            primary = _bounce_recipient(_msg)
            if primary:
                candidates.add(primary)
            matched = []
            for cand in sorted(candidates):
                try:
                    known = await self.state.get_contact_suppression(cand)
                    prospect = await self.state.get_prospect_by_email(cand)
                    if known is None and prospect is None:
                        continue
                    matched.append(cand)
                    if prospect is not None and bounce_class != "soft":
                        await self.state.update_prospect_email(
                            prospect.id, prospect.email, "invalid")
                        await self.state.add_suppression(
                            "address", prospect.email, "bounced", "bounce")
                        await self.state.cancel_pending_outbox_for_prospect(
                            prospect.id, reason="bounced")
                    await _record_event(
                        cand, "uncertain" if bounce_class == "soft" else "bounce")
                except Exception as exc:
                    logger.warning(f"bounce comm-state sync failed for {cand}: {exc}")
            bounces = await self.state.increment_setting(_BCK)
            total_sent = await self.state.count_outbox_sent()
            await self.state.log_action(
                action_type="bounce", agent="autonomous_handler",
                details={"prospect": primary or (matched[0] if matched else "unknown"),
                         "bounces": bounces, "total_sent": total_sent,
                         "bounce_class": bounce_class,
                         "original_message_id": in_reply_to or "",
                         "bounce_message_id": imap_msg_id or reply_id,
                         "classification_source": "dsn_status"
                         if bounce_class != "unknown" else "unavailable"})
            _cfg = getattr(getattr(self, "sender", None), "config", None)
            _email_cfg = getattr(getattr(_cfg, "channels", None), "email", None)
            max_rate = getattr(_email_cfg, "max_bounce_rate", 0.05) or 0.05
            try:
                recent = await self.state.recent_delivery_feedback(window_days=30)
            except Exception as exc:
                reason = (f"bounce statistics unavailable ({type(exc).__name__}) "
                          "— failing closed, check before resuming")
                await self.state.set_setting(_KSK, reason)
                await self.state.set_setting("sending_paused_source", "SECURITY")
                logger.error(f"bounce guard: KILL SWITCH ENGAGED (fail closed) — {reason}")
                await self.state.mark_reply_processed(reply_id)
                return
            if (recent["sent"] >= 10 and recent["bounce_rate"] is not None
                    and recent["bounce_rate"] > max_rate):
                reason = (f"30-day bounce rate {recent['bounces']}/{recent['sent']} "
                          f"exceeded {max_rate:.0%} — check list quality before resuming")
                await self.state.set_setting(_KSK, reason)
                await self.state.set_setting("sending_paused_source", "BOUNCE_GUARD")
                logger.error(f"bounce guard: KILL SWITCH ENGAGED — {reason}")
            await self.state.mark_reply_processed(reply_id)
            return

        # ── Automated / OOO: record visibility only, never suppress. ──
        own_text = strip_quoted_reply(text) or text
        try:
            from rflow.agents.handler import _is_automated_message
            automated = _is_automated_message(
                headers if isinstance(headers, dict) else {}, address, text)
        except Exception:
            automated = False
        if automated:
            await _record_event(address, "auto_reply")
            await self.state.mark_reply_processed(reply_id)
            return

        # ── Opt-out handling ──
        reason = _opt_out_reason(own_text, own_text)
        if reason:
            await self.state.record_suppression(address, reason, f"inbox:{reply_id}")
            await _record_event(address, "unsubscribe")
            logger.info(f"Suppressed {address}: {reason}")
            await self.state.mark_reply_processed(reply_id)
            return

        # ── Genuine reply detection ──
        # Build known_message_ids from outbox messages we've sent
        known_message_ids: dict[str, str] = {}
        known_contact_emails: dict[str, str] = {}
        known_subjects: dict[str, str] = {}

        # Load message IDs from outbox for this mailbox/environment
        try:
            from rflow.database_config import validate_sqlite_path
            db_path = self.state.db_path if hasattr(self.state, "db_path") else "/opt/rflow/data/rflow.db"
            db_path = validate_sqlite_path(db_path)
            import sqlite3
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    """SELECT id, message_id, to_email, subject, conversation_id
                       FROM outbox
                       WHERE message_id IS NOT NULL AND message_id != ''
                     UNION
                    SELECT id, message_id, to_email, subject, conversation_id
                       FROM messages
                       WHERE message_id IS NOT NULL AND message_id != ''
                       AND direction = 'outbound'"""
                ).fetchall()
                for row in rows:
                    mid = normalize_message_id(row["message_id"])
                    if mid:
                        known_message_ids[mid] = row["id"]
                        if row["to_email"]:
                            known_contact_emails[normalize_email_address(row["to_email"])] = row["id"]
                        if row["subject"]:
                            known_subjects[mid] = row["subject"]
                        if row["conversation_id"] and not conversation_id:
                            conversation_id = row["conversation_id"]
            finally:
                conn.close()
        except Exception as e:
            logger.warning(f"Could not load outbox message IDs: {e}")

        # Also try outreach_messages table via OutreachLedger
        ledger = None
        try:
            db_path2 = self.state.db_path if hasattr(self.state, "db_path") else "/opt/rflow/data/rflow.db"
            from rflow.database_config import validate_sqlite_path
            db_path2 = validate_sqlite_path(db_path2)
            ledger = Ledger(db_path2)
            if known_message_ids is None or not known_message_ids:
                ids_to_lookup = extract_message_ids(in_reply_to) + extract_message_ids(references)
                if ids_to_lookup:
                    known_message_ids.update(ledger.find_contacts_by_message_ids(ids_to_lookup))
            if not known_contact_emails:
                contact = ledger.find_contact_by_email(address)
                if contact:
                    known_contact_emails[address] = contact.id
        except Exception as e:
            logger.warning(f"Could not query OutreachLedger: {e}")

        processor = ReplyProcessor(ledger=ledger)
        result = processor.process_reply(
            imap_message_id=reply_id,
            in_reply_to=in_reply_to,
            references=references,
            sender_header=str(_field("from_header") or address),
            subject=subject,
            body=text,
            known_message_ids=known_message_ids,
            known_contact_emails=known_contact_emails,
            known_subjects=known_subjects,
            headers=headers if isinstance(headers, dict) else {},
        )

        if result is None:
            # No matching contact found; mark as processed to avoid reprocessing
            await self.state.mark_reply_processed(reply_id)
            return

        contact_id = result["contact_id"]
        contact_email = result["sender_email"]

        if result.get("classification") == "auto_reply":
            # Matched an automated message: visibility only, no suppression.
            await _record_event(contact_email, "auto_reply")
            await self.state.mark_reply_processed(reply_id)
            return

        # ── Record reply in ContactSuppression (irreversible REPLIED state) ──
        already_replied = await self.state.is_contact_replied(contact_email)
        if not already_replied:
            await self.state.record_contact_reply(
                email=contact_email,
                message_id=imap_msg_id or reply_id,
                thread_ref=thread_ref,
                conversation_id=conversation_id,
            )
            logger.info(
                f"Contact {contact_email} marked REPLIED (irreversible), "
                f"follow-ups cancelled. IMAP msg: {reply_id}"
            )

        # ── Also record in OutreachLedger (existing path) ──
        try:
            if ledger:
                ledger.record_reply(contact_id=contact_id, message_id=reply_id, in_reply_to=in_reply_to)
        except Exception as e:
            logger.warning(f"OutreachLedger.record_reply failed: {e}")

        await self.state.mark_reply_processed(reply_id)


class RealReplyClassificationHandler(JobHandler):
    """Real handler for reply classification using the brain."""

    @property
    def job_type(self) -> str:
        return "reply_classification"

    def __init__(self, brain: Brain, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.brain = brain
        self.state = state
        self.config = config
        self.env = env

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        logger.info("Running reply classification")

        from rflow.operator_center import analyze_inbox_message, automation_allowed

        if not await automation_allowed(self.state, "claude_email_analysis"):
            return {"classified": 0, "reason": "claude_email_analysis not allowed", "mock": False}

        classified = 0
        for candidate in await self.state.list_inbox_analysis_candidates():
            message_id = candidate["id"]
            if await self.state.is_suppressed(candidate["from_email"]):
                continue
            attempt = await self.state.begin_inbox_analysis(message_id, 3)
            if not attempt:
                continue
            try:
                analysis = await analyze_inbox_message(
                    self.state, message_id, self.brain, self.config, automatic=True)
                classified += 1
                logger.info(f"Classified message {message_id}: {analysis.get('category', 'unknown')}")
            except Exception as e:
                logger.error(f"Classification failed for {message_id}: {e}")
            finally:
                await self.state.complete_inbox_analysis(message_id)

        return {
            "classified": classified,
            "mock": False,
        }


class RealDeliverabilityCheckHandler(JobHandler):
    """Real handler for deliverability check jobs."""

    @property
    def job_type(self) -> str:
        return "deliverability_check"

    def __init__(self, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.guardian = DeliverabilityGuardian(state, config, env)

    async def execute(self, job: Job, context: RuntimeContext) -> dict:
        if context.is_paused():
            raise RuntimeError("Global pause active")

        sender_address = job.payload.get("sender_address")
        logger.info(f"Running deliverability check for {sender_address or 'all senders'}")

        await self.guardian.initialize()
        results = await self.guardian.check_all_senders()

        return {
            "checked": len(results),
            "results": {
                addr: [
                    {"name": c.name, "status": c.status, "detail": c.detail}
                    for c in checks
                ]
                for addr, checks in results.items()
            },
            "mock": False,
        }