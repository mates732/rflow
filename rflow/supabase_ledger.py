"""Supabase-backed outreach ledger.

Wraps the SQLite OutreachLedger and adds Supabase as the authoritative
global deduplication backend. Falls back to SQLite-only mode when Supabase
is not configured or unavailable (fail-closed: blocks new sends).
"""

from __future__ import annotations

import json
import logging
from typing import Optional

from rflow.outreach_ledger import (
    OutreachLedger as SQLiteLedger,
    normalize_email,
    ReservationResult,
    ContactRecord,
    calculate_followup_due,
)
from rflow.supabase_client import SupabaseClient, is_configured

logger = logging.getLogger("rflow.supabase_ledger")


class SupabaseOutreachLedger:
    """Hybrid SQLite + Supabase outreach ledger.

    Supabase is authoritative for global deduplication. SQLite provides
    local caching and fallback. If Supabase is unavailable, new initial
    sends are blocked (fail-closed).
    """

    def __init__(self, db_path: str, supabase_url: str = "", supabase_key: str = ""):
        self.sqlite = SQLiteLedger(db_path)
        self.supabase = SupabaseClient(supabase_url, supabase_key)
        self._supabase_available = False

    async def health_check(self) -> tuple[bool, str]:
        """Check Supabase connectivity."""
        ok, msg = await self.supabase.health_check()
        self._supabase_available = ok
        return ok, msg

    async def reserve_first_email(
        self,
        email: str,
        company_name: str = "",
        contact_name: str = "",
        campaign_id: str = "",
        source: str = "",
    ) -> ReservationResult:
        """Reserve first email. Supabase is authoritative when available.

        Falls back to SQLite-only if Supabase is unavailable, but logs
        a warning and marks the reservation as unconfirmed.
        """
        norm = normalize_email(email)
        if not norm:
            return ReservationResult(success=False, reason="empty_email")

        # Check suppression first (local)
        if self.sqlite.is_suppressed(norm):
            return ReservationResult(success=False, reason="suppressed")

        if self.supabase.is_configured:
            ok, result = await self.supabase.rpc("reserve_first_email", {
                "p_email": email,
                "p_company_name": company_name,
                "p_contact_name": contact_name,
                "p_campaign_id": campaign_id,
                "p_source": source,
            })
            if ok and isinstance(result, dict):
                status = result.get("result", "error")
                if status == "reserved":
                    # Also record in SQLite for local consistency
                    self.sqlite.reserve_first_email(email, company_name, contact_name, campaign_id, source)
                    return ReservationResult(
                        success=True,
                        contact_id=result.get("contact_id", ""),
                        message_id=result.get("message_id", ""),
                    )
                elif status == "already_sent":
                    return ReservationResult(
                        success=False,
                        contact_id=result.get("contact_id", ""),
                        existing_message_id=result.get("message_id", ""),
                        reason="already_sent",
                    )
                elif status == "already_reserved":
                    return ReservationResult(
                        success=False,
                        contact_id=result.get("contact_id", ""),
                        existing_message_id=result.get("message_id", ""),
                        reason="already_reserved",
                    )
                elif status == "suppressed":
                    return ReservationResult(success=False, reason="suppressed")
                else:
                    return ReservationResult(success=False, reason=f"supabase_error: {status}")
            else:
                # Supabase error — block sending (fail-closed)
                logger.error(f"Supabase reservation failed: {result}")
                return ReservationResult(success=False, reason=f"supabase_unavailable: {result}")

        # Supabase not configured — use SQLite only (local dev mode)
        logger.warning("Supabase not configured — using SQLite-only reservation (not production-safe)")
        return self.sqlite.reserve_first_email(email, company_name, contact_name, campaign_id, source)

    def is_suppressed(self, email: str) -> bool:
        return self.sqlite.is_suppressed(email)

    def suppress(self, email: str, reason: str = "manual", source: str = "") -> bool:
        return self.sqlite.suppress(email, reason, source)

    def find_contact_by_email(self, email: str) -> Optional[ContactRecord]:
        return self.sqlite.find_contact_by_email(email)

    def get_stats(self) -> dict:
        return self.sqlite.get_stats()

    def get_contact_timeline(self, contact_id: str) -> list[dict]:
        return self.sqlite.get_contact_timeline(contact_id)
