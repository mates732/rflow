"""Dashboard API endpoints for outreach lifecycle.

Provides authenticated API endpoints for outreach statistics, contacts,
timelines, follow-ups, suppressions, and sync health.
"""

from __future__ import annotations

import logging
import sqlite3
from rflow import storage
from typing import Optional, Any

logger = logging.getLogger("rflow.outreach_dashboard_api")


class OutreachDashboardAPI:
    """Outreach dashboard API backed by the outreach ledger."""

    def __init__(self, ledger=None, sync_heartbeat=None, db_path=None):
        self.ledger = ledger
        self.sync_heartbeat = sync_heartbeat
        self.db_path = db_path

    def overview(self) -> dict:
        """Outreach overview statistics."""
        stats = self.ledger.get_stats() if self.ledger else {}
        sync_status = self.sync_heartbeat.get_status() if self.sync_heartbeat else {}
        return {
            "stats": stats,
            "sync": sync_status,
        }

    def contacts(self, page: int = 1, per_page: int = 20, status: Optional[str] = None) -> dict:
        """Contact list with pagination and filtering."""
        # Placeholder — would query from ledger
        return {
            "contacts": [],
            "page": page,
            "per_page": per_page,
            "total": 0,
            "status_filter": status,
        }

    def contact_detail(self, contact_id: str) -> Optional[dict]:
        """Individual contact detail."""
        if not self.ledger:
            return None
        timeline = self.ledger.get_contact_timeline(contact_id)
        return {
            "contact_id": contact_id,
            "timeline": timeline,
        }

    def timeline(self, contact_id: str) -> list[dict]:
        """Communication timeline for a contact."""
        if not self.ledger:
            return []
        return self.ledger.get_contact_timeline(contact_id)

    def followups(self, status: Optional[str] = None) -> list[dict]:
        """Follow-up queue from outbox drafts."""
        if not self.db_path:
            raise RuntimeError("Database path not configured")
        errors = (sqlite3.Error, OSError, TypeError, LookupError, ImportError)
        if str(self.db_path).startswith("pg:"):
            try:
                import psycopg
            except ImportError as e:
                raise RuntimeError("Database unavailable") from e
            errors += (psycopg.Error,)
        try:
            with storage.connect_sync(self.db_path) as conn:
                if not storage.manages_schema(self.db_path):
                    conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """SELECT id, prospect_id, subject, body, status, created_at
                       FROM outbox WHERE kind='followup'
                       ORDER BY created_at DESC"""
                ).fetchall()
            visible_ids = (
                self.ledger.processed_followup_draft_ids()
                if self.ledger is not None and hasattr(self.ledger, "processed_followup_draft_ids")
                else None
            )
        except errors as e:
            logger.error("Dashboard followups database error: %s", type(e).__name__)
            raise RuntimeError("Database unavailable") from e
        result = []
        for r in rows:
            if visible_ids is not None and r["id"] not in visible_ids:
                continue
            if status and r["status"] != status:
                continue
            result.append({
                "draft_id": r["id"],
                "prospect_id": r["prospect_id"],
                "subject": r["subject"],
                "body": r["body"],
                "status": r["status"],
                "created_at": r["created_at"],
            })
        return result

    def suppressions(self) -> list[dict]:
        """Suppression list."""
        return []

    def duplicate_blocks(self) -> list[dict]:
        """Duplicate-block history."""
        return []

    def sync_health(self) -> dict:
        """Synchronization health."""
        if self.sync_heartbeat:
            return self.sync_heartbeat.get_status()
        return {"status": "not_configured"}

    def sync_errors(self) -> list[dict]:
        """Synchronization errors."""
        return []
