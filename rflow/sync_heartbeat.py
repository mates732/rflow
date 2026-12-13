"""Outreach synchronization heartbeat.

Integrates the OutreachSyncQueue with the application's periodic sync loop.
Provides:
- Periodic sync of pending outreach events to Supabase
- Exponential backoff for transient failures
- Backlog monitoring
- Last successful sync timestamp
- Fail-closed behavior (blocks sending if Supabase unavailable)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Optional, Any

from rflow.outreach_sync import OutreachSyncQueue
from rflow.supabase_client import SupabaseClient, is_configured

logger = logging.getLogger("rflow.sync_heartbeat")


class OutreachSyncHeartbeat:
    """Periodic synchronization of outreach events to Supabase."""

    def __init__(
        self,
        db_path: str,
        supabase_url: str = "",
        supabase_key: str = "",
        sync_interval_seconds: int = 30,
    ):
        if str(db_path).startswith("pg:"):
            raise RuntimeError(
                "PostgreSQL sync worker is unavailable until remote event delivery "
                "is idempotent"
            )
        self.queue = OutreachSyncQueue(db_path)
        self.supabase = SupabaseClient(supabase_url, supabase_key)
        self.sync_interval = sync_interval_seconds
        self._last_sync_time: Optional[datetime] = None
        self._last_sync_success: bool = False
        self._syncing: bool = False
        self._supabase_available: bool = False
        self._task: Optional[asyncio.Task] = None

    async def start(self):
        """Start the sync heartbeat loop."""
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self):
        """Stop the sync heartbeat loop."""
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self.supabase.close()

    async def _run_loop(self):
        """Main sync loop."""
        while True:
            try:
                await self.sync_once()
            except Exception as e:
                logger.error(f"Sync loop error: {e}")
            await asyncio.sleep(self.sync_interval)

    async def sync_once(self) -> dict[str, Any]:
        """Perform one sync cycle. Returns status dict."""
        if self._syncing:
            return {"status": "already_syncing", "synced": 0, "failed": 0}

        self._syncing = True
        synced = 0
        failed = 0
        try:
            # Check Supabase connectivity
            ok, msg = await self.supabase.health_check()
            self._supabase_available = ok
            if not ok:
                self._last_sync_success = False
                logger.warning(f"Supabase unavailable: {msg}")
                return {"status": "supabase_unavailable", "synced": 0, "failed": 0, "message": msg}

            for _ in range(50):
                event = self.queue.claim_one()
                if event is None:
                    break
                event_id = event["id"]
                claim_token = event["claim_token"]
                entity_type = event["entity_type"]
                entity_id = event["entity_id"]
                event_type = event["event_type"]
                remote_write = (
                    (entity_type == "contact" and event_type == "contact_discovered")
                    or entity_type == "suppression"
                )
                delivery_started = False

                try:
                    payload = json.loads(event.get("payload", "{}"))
                    if remote_write and not self.queue.mark_delivery_started(event_id, claim_token):
                        failed += 1
                        logger.error("Could not hold sync delivery: %s", event_id)
                        continue
                    delivery_started = remote_write
                    # Sync based on entity type
                    success = await self._sync_event(entity_type, entity_id, event_type, payload)
                    if success:
                        acknowledged = (
                            self.queue.mark_delivery_synced(event_id, claim_token)
                            if remote_write else self.queue.mark_synced(event_id, claim_token)
                        )
                        if acknowledged:
                            synced += 1
                        else:
                            failed += 1
                            logger.error("Sync acknowledgment lost its claim: %s", event_id)
                    else:
                        if not remote_write and not self.queue.mark_failed(event_id, "sync returned false", claim_token=claim_token):
                            logger.error("Could not record sync failure: %s", event_id)
                        failed += 1
                except Exception as e:
                    if not delivery_started and not self.queue.mark_failed(event_id, str(e), claim_token=claim_token):
                        logger.error("Could not record sync failure: %s", event_id)
                    failed += 1
                    logger.error(f"Failed to sync event {event_id}: {e}")

            self._last_sync_time = datetime.now(timezone.utc)
            backlog = self.queue.get_backlog_count()
            self._last_sync_success = failed == 0 and not backlog["failed"] and not backlog["dead_letter"]
            return {
                "status": "completed" if self._last_sync_success else "degraded",
                "synced": synced,
                "failed": failed,
                "backlog": backlog,
                "last_sync_time": self._last_sync_time.isoformat(),
            }
        finally:
            self._syncing = False

    async def _sync_event(self, entity_type: str, entity_id: str, event_type: str, payload: dict) -> bool:
        """Sync a single event to Supabase. Returns True on success."""
        if entity_type == "contact":
            return await self._sync_contact(entity_id, event_type, payload)
        elif entity_type == "message":
            return await self._sync_message(entity_id, event_type, payload)
        elif entity_type == "suppression":
            return await self._sync_suppression(entity_id, event_type, payload)
        elif entity_type == "followup":
            return await self._sync_followup(entity_id, event_type, payload)
        logger.error("Unsupported sync entity type: %s", entity_type)
        return False

    async def _sync_contact(self, entity_id: str, event_type: str, payload: dict) -> bool:
        """Sync contact to Supabase."""
        if event_type == "contact_discovered":
            ok, _ = await self.supabase.insert("outreach_contacts", {
                "normalized_email": payload.get("normalized_email", ""),
                "company_name": payload.get("company_name", ""),
                "contact_name": payload.get("contact_name", ""),
                "source": payload.get("source", ""),
            })
            return ok
        logger.error("Unsupported contact sync event: %s", event_type)
        return False

    async def _sync_message(self, entity_id: str, event_type: str, payload: dict) -> bool:
        """Sync message to Supabase."""
        logger.error("Message sync is not implemented: %s", event_type)
        return False

    async def _sync_suppression(self, entity_id: str, event_type: str, payload: dict) -> bool:
        """Sync suppression to Supabase."""
        ok, _ = await self.supabase.insert("outreach_suppressions", {
            "normalized_email": payload.get("normalized_email", ""),
            "reason": payload.get("reason", ""),
            "source": payload.get("source", ""),
        })
        return ok

    async def _sync_followup(self, entity_id: str, event_type: str, payload: dict) -> bool:
        """Sync followup to Supabase."""
        logger.error("Follow-up sync is not implemented: %s", event_type)
        return False

    def get_status(self) -> dict:
        """Get sync status for dashboard."""
        return {
            "supabase_available": self._supabase_available,
            "last_sync_time": self._last_sync_time.isoformat() if self._last_sync_time else None,
            "last_sync_success": self._last_sync_success,
            "syncing": self._syncing,
            "backlog": self.queue.get_backlog_count(),
        }

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def is_supabase_available(self) -> bool:
        return self._supabase_available
