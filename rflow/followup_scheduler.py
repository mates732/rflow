"""Follow-up scheduler for R FLOW.

Runs as a background task in the FastAPI application lifecycle.
Selects due follow-ups from OutreachLedger and generates drafts via Claude.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

LEASE_SECONDS = 300
LEASE_RENEW_INTERVAL_SECONDS = 60

logger = logging.getLogger("rflow.followup_scheduler")


async def reconcile_replied_followup_drafts(ledger, state, contact_id: str | None = None) -> int:
    return await state.cancel_replied_followup_drafts(
        ledger.replied_followup_draft_ids(contact_id),
    )


class FollowupScheduler:
    """Background scheduler for due follow-ups."""

    def __init__(self, db_path: str, interval_seconds: int = 300, brain=None, ledger_db_path: str | None = None):
        self.db_path = db_path
        self.ledger_db_path = ledger_db_path if ledger_db_path is not None else db_path
        self.interval = interval_seconds
        self.brain = brain
        self.worker_id = uuid.uuid4().hex
        self._task: asyncio.Task | None = None
        self._running = False
        self._processing = False

    async def start(self):
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("Follow-up scheduler started")

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Follow-up scheduler stopped")

    async def _run_loop(self):
        while self._running:
            try:
                await self.process_due_followups()
            except Exception as e:
                logger.error(f"Follow-up scheduler error: {e}")
            await asyncio.sleep(self.interval)

    async def process_due_followups(self) -> dict:
        """Process all due follow-ups. Returns stats."""
        if self._processing:
            return {"status": "already_processing", "processed": 0}
        self._processing = True
        processed = 0
        errors = 0
        try:
            from rflow.outreach_ledger import OutreachLedger
            ledger = OutreachLedger(self.ledger_db_path)
            await self._publish_pending_drafts(ledger)
            due = ledger.get_due_followups()
            for followup in due:
                try:
                    contact_id = followup.get("contact_id", "")
                    followup_id = followup.get("id", "")
                    logger.info(f"Processing due follow-up {followup_id} for contact {contact_id}")

                    claim = (
                        ledger.reclaim_expired_claim(
                            followup_id, self.worker_id, LEASE_SECONDS,
                        )
                        if followup.get("status") == "claimed"
                        else ledger.claim_followup(
                            followup_id, self.worker_id, LEASE_SECONDS,
                        )
                    )
                    if not claim:
                        continue

                    if self.brain is None:
                        logger.warning("No brain instance available, skipping generation")
                        finalized = ledger.mark_followup_rejected(
                            followup_id, "no_brain", self.worker_id,
                        )
                        errors += int(not finalized)
                        continue

                    result = await self._while_claim_is_live(
                        ledger, followup_id,
                        self._generate(followup),
                    )
                    if result:
                        draft_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rflow-followup:{followup_id}"))
                        finalized = ledger.mark_followup_processed(
                            followup_id, draft_id, self.worker_id,
                            pending_draft=(result["subject"], result["body"]),
                        )
                        if finalized:
                            await self._publish_pending_drafts(ledger)
                            logger.info("Follow-up draft generated for contact %s", contact_id)
                            processed += 1
                        else:
                            errors += 1
                    else:
                        finalized = ledger.mark_followup_rejected(
                            followup_id, "quality_gate_or_generation_failed",
                            self.worker_id,
                        )
                        errors += int(not finalized)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error("Failed to process follow-up: %s", e)
                    errors += 1
            return {"status": "completed", "processed": processed, "errors": errors}
        finally:
            self._processing = False

    async def _generate(self, followup: dict) -> dict | None:
        from rflow.state import StateManager
        from rflow.quality_gate import EmailQualityGate
        from rflow.config import load_config
        from rflow.followup_generation import generate_followup_with_claude

        state = StateManager(self.db_path)
        await state.init_db()
        quality_gate = EmailQualityGate(self.brain, state, load_config())
        return await generate_followup_with_claude(
            brain=self.brain,
            original_subject=followup.get("subject") or "Follow-up",
            original_body=followup.get("body") or "",
            company_name=followup.get("company_name") or "",
            quality_gate=quality_gate,
        )

    async def _while_claim_is_live(self, ledger, followup_id: str, operation):
        operation_task = asyncio.create_task(operation)

        async def renew():
            while True:
                await asyncio.sleep(LEASE_RENEW_INTERVAL_SECONDS)
                if not ledger.renew_followup_claim(
                    followup_id, self.worker_id, LEASE_SECONDS,
                ):
                    return False

        renewal_task = asyncio.create_task(renew())
        try:
            done, _ = await asyncio.wait(
                (operation_task, renewal_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if renewal_task in done:
                operation_task.cancel()
                await asyncio.gather(operation_task, return_exceptions=True)
                raise RuntimeError("Follow-up lease was lost or reached its lifetime limit")
            return await operation_task
        finally:
            for task in (operation_task, renewal_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(operation_task, renewal_task, return_exceptions=True)

    async def _publish_pending_drafts(self, ledger) -> None:
        from rflow import storage
        from rflow.state import StateManager

        state = StateManager(self.db_path)
        await state.init_db()
        if storage.manages_schema(self.db_path):
            ledger.reconcile_postgres_followup_sends(self.db_path, state.environment)
        await reconcile_replied_followup_drafts(ledger, state)
        for item in await state.orphaned_followup_drafts():
            prospect = await state.get_prospect_by_email(item["to_email"])
            if prospect and ledger.matches_active_followup_draft(
                item["id"], item["prospect_id"], item["to_email"],
            ):
                await state.link_orphaned_followup_draft(
                    item["id"], item["prospect_id"], prospect.id, item["to_email"],
                )
        for item in ledger.pending_followup_drafts():
            prospect = await state.get_prospect_by_email(item["normalized_email"])
            existing = await state.get_outbox_item(item["draft_id"])
            allowed_ids = {item["contact_id"]}
            if prospect:
                allowed_ids.add(prospect.id)
            if existing and existing["prospect_id"] not in allowed_ids:
                raise RuntimeError("Follow-up draft has a conflicting prospect identity")
            prospect_id = (
                existing["prospect_id"] if existing
                else prospect.id if prospect
                else item["contact_id"]
            )
            origin = await state.find_followup_origin(
                item["provider_message_id"] or "", prospect_id, item["normalized_email"],
            )
            if origin is None:
                logger.warning(
                    "Follow-up draft %s has no uniquely matched sent origin; delivery remains held",
                    item["draft_id"],
                )
            draft_id = await state.add_outbox_item(
                item_id=item["draft_id"],
                prospect_id=prospect_id,
                to_email=item["normalized_email"],
                subject=item["subject"],
                body=item["body"],
                send_at="",
                status="pending_review",
                kind="followup",
                mailbox_id=(origin["mailbox_id"] or "") if origin else "",
                provider=(origin["provider"] or "") if origin else "",
                thread_ref=(origin["thread_ref"] or "") if origin else "",
                in_reply_to=(origin["message_id"] or "") if origin else "",
            )
            if draft_id != item["draft_id"]:
                raise RuntimeError("Could not publish the persisted follow-up draft")
            await reconcile_replied_followup_drafts(ledger, state, item["contact_id"])
            ledger.mark_followup_draft_published(item["followup_id"], draft_id)

    def get_status(self) -> dict:
        return {
            "running": self._running,
            "processing": self._processing,
            "interval_seconds": self.interval,
        }

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()