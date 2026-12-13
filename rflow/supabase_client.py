"""Supabase client for R FLOW outreach ledger.

Uses the Supabase REST API (PostgREST) via httpx for all operations.
Service-role credentials are read from environment variables only.

Environment variables:
  SUPABASE_URL              - Supabase project URL (e.g. https://your-project.supabase.co)
  SUPABASE_SERVICE_ROLE_KEY - Service role key (server-side only, never exposed to browser)
  SUPABASE_DB_PASSWORD      - Optional: direct PostgreSQL password for RPC functions

If credentials are not configured, the client reports unavailable and the
system blocks new initial sends (fail-closed).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import httpx

logger = logging.getLogger("rflow.supabase_client")

SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
SUPABASE_DB_PASSWORD = os.getenv("SUPABASE_DB_PASSWORD", "")


def is_configured() -> bool:
    """Check if Supabase credentials are available."""
    return bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)


def get_headers() -> dict[str, str]:
    """Get authentication headers for Supabase REST API."""
    return {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


class SupabaseClient:
    """HTTP client for Supabase REST API (PostgREST)."""

    def __init__(self, url: str = "", key: str = ""):
        self.url = (url or SUPABASE_URL).rstrip("/")
        self.key = key or SUPABASE_SERVICE_ROLE_KEY
        self._client: Optional[httpx.AsyncClient] = None

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.key)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=f"{self.url}/rest/v1",
                headers=get_headers() if not self.key else {
                    "apikey": self.key,
                    "Authorization": f"Bearer {self.key}",
                    "Content-Type": "application/json",
                    "Prefer": "return=representation",
                },
                timeout=30.0,
            )
        return self._client

    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None

    async def health_check(self) -> tuple[bool, str]:
        """Check Supabase connectivity. Returns (ok, message)."""
        if not self.is_configured:
            return False, "Supabase not configured (missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY)"
        try:
            client = await self._get_client()
            resp = await client.get("/outreach_contacts?limit=1")
            if resp.status_code == 200:
                return True, "Supabase connected"
            elif resp.status_code == 404:
                return False, "Table outreach_contacts not found — schema not deployed"
            else:
                return False, f"Supabase health check failed: HTTP {resp.status_code}"
        except Exception as e:
            return False, f"Supabase connection error: {type(e).__name__}"

    async def rpc(self, function_name: str, params: dict[str, Any]) -> tuple[bool, Any]:
        """Call a Supabase RPC function."""
        if not self.is_configured:
            return False, "Supabase not configured"
        try:
            client = await self._get_client()
            resp = await client.post(f"/rpc/{function_name}", json=params)
            if resp.status_code == 200:
                return True, resp.json()
            return False, f"RPC {function_name} failed: HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            return False, f"RPC error: {type(e).__name__}: {e}"

    async def select(self, table: str, filters: dict[str, str] | None = None, limit: int = 100) -> tuple[bool, list[dict]]:
        """Select rows from a table."""
        if not self.is_configured:
            return False, []
        try:
            client = await self._get_client()
            params = {"limit": str(limit)}
            if filters:
                for k, v in filters.items():
                    params[k] = f"eq.{v}"
            resp = await client.get(f"/{table}", params=params)
            if resp.status_code == 200:
                return True, resp.json()
            return False, []
        except Exception as e:
            logger.error(f"Select from {table} failed: {e}")
            return False, []

    async def insert(self, table: str, data: dict[str, Any]) -> tuple[bool, dict | None]:
        """Insert a row into a table."""
        if not self.is_configured:
            return False, None
        try:
            client = await self._get_client()
            resp = await client.post(f"/{table}", json=data)
            if resp.status_code in (200, 201):
                result = resp.json()
                return True, result[0] if isinstance(result, list) and result else result
            return False, None
        except Exception as e:
            logger.error(f"Insert into {table} failed: {e}")
            return False, None

    async def update(self, table: str, filters: dict[str, str], data: dict[str, Any]) -> tuple[bool, int]:
        """Update rows in a table. Returns (ok, affected_count)."""
        if not self.is_configured:
            return False, 0
        try:
            client = await self._get_client()
            params = {}
            for k, v in filters.items():
                params[k] = f"eq.{v}"
            resp = await client.patch(f"/{table}", params=params, json=data)
            if resp.status_code in (200, 204):
                return True, len(resp.json()) if resp.text else 0
            return False, 0
        except Exception as e:
            logger.error(f"Update {table} failed: {e}")
            return False, 0

    async def upsert(self, table: str, data: dict[str, Any], on_conflict: str = "") -> tuple[bool, dict | None]:
        """Upsert a row. Returns (ok, row)."""
        if not self.is_configured:
            return False, None
        try:
            client = await self._get_client()
            headers = {"Prefer": "resolution=merge-duplicates,return=representation"}
            if on_conflict:
                headers["Prefer"] += f",on_conflict={on_conflict}"
            resp = await client.post(f"/{table}", json=data, headers=headers)
            if resp.status_code in (200, 201):
                result = resp.json()
                return True, result[0] if isinstance(result, list) and result else result
            return False, None
        except Exception as e:
            logger.error(f"Upsert into {table} failed: {e}")
            return False, None


# ── PostgreSQL RPC function for atomic reservation ────────────────────────

RESERVE_FIRST_EMAIL_RPC_SQL = """
-- Atomic first-email reservation function for Supabase.
-- Called via: SELECT * FROM reserve_first_email('email@example.com', 'Company', 'Name', 'campaign_id', 'source')
CREATE OR REPLACE FUNCTION reserve_first_email(
    p_email TEXT,
    p_company_name TEXT DEFAULT '',
    p_contact_name TEXT DEFAULT '',
    p_campaign_id TEXT DEFAULT '',
    p_source TEXT DEFAULT ''
) RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_normalized TEXT;
    v_contact_id TEXT;
    v_message_id TEXT;
    v_existing_msg_id TEXT;
    v_existing_status TEXT;
    v_is_suppressed BOOLEAN;
BEGIN
    v_normalized := LOWER(TRIM(p_email));

    -- Check suppression
    SELECT EXISTS(
        SELECT 1 FROM outreach_suppressions
        WHERE normalized_email = v_normalized AND active = 1
    ) INTO v_is_suppressed;

    IF v_is_suppressed THEN
        RETURN jsonb_build_object('result', 'suppressed', 'contact_id', NULL, 'message_id', NULL);
    END IF;

    -- Try to find existing contact
    SELECT id INTO v_contact_id
    FROM outreach_contacts
    WHERE normalized_email = v_normalized;

    IF v_contact_id IS NOT NULL THEN
        -- Contact exists; check for existing first_email message
        SELECT id, status INTO v_existing_msg_id, v_existing_status
        FROM outreach_messages
        WHERE contact_id = v_contact_id AND message_type = 'first_email'
        LIMIT 1;

        IF v_existing_msg_id IS NOT NULL THEN
            -- Already reserved or sent
            IF v_existing_status = 'sent' THEN
                RETURN jsonb_build_object('result', 'already_sent', 'contact_id', v_contact_id, 'message_id', v_existing_msg_id);
            ELSE
                RETURN jsonb_build_object('result', 'already_reserved', 'contact_id', v_contact_id, 'message_id', v_existing_msg_id);
            END IF;
        END IF;

        -- Contact exists but no first_email message — create one
        v_message_id := gen_random_uuid()::TEXT;
        INSERT INTO outreach_messages (id, contact_id, campaign_id, message_type, status)
        VALUES (v_message_id, v_contact_id, p_campaign_id, 'first_email', 'reserved');

        INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
        VALUES (gen_random_uuid(), v_contact_id, v_message_id, 'first_email_reserved',
                jsonb_build_object('campaign_id', p_campaign_id, 'source', p_source));

        RETURN jsonb_build_object('result', 'reserved', 'contact_id', v_contact_id, 'message_id', v_message_id);
    ELSE
        -- New contact
        v_contact_id := gen_random_uuid()::TEXT;
        v_message_id := gen_random_uuid()::TEXT;

        INSERT INTO outreach_contacts (id, normalized_email, original_email, company_name, contact_name, source, current_status)
        VALUES (v_contact_id, v_normalized, p_email, p_company_name, p_contact_name, p_source, 'reserved');

        INSERT INTO outreach_messages (id, contact_id, campaign_id, message_type, status)
        VALUES (v_message_id, v_contact_id, p_campaign_id, 'first_email', 'reserved');

        INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
        VALUES (gen_random_uuid(), v_contact_id, NULL, 'contact_discovered',
                jsonb_build_object('source', p_source, 'campaign_id', p_campaign_id));

        INSERT INTO outreach_events (id, contact_id, message_id, event_type, event_data)
        VALUES (gen_random_uuid(), v_contact_id, v_message_id, 'first_email_reserved',
                jsonb_build_object('campaign_id', p_campaign_id));

        RETURN jsonb_build_object('result', 'reserved', 'contact_id', v_contact_id, 'message_id', v_message_id);
    END IF;
EXCEPTION WHEN unique_violation THEN
    -- Race condition: another worker inserted first
    SELECT id INTO v_contact_id FROM outreach_contacts WHERE normalized_email = v_normalized;
    SELECT id, status INTO v_existing_msg_id, v_existing_status
    FROM outreach_messages WHERE contact_id = v_contact_id AND message_type = 'first_email' LIMIT 1;
    IF v_existing_status = 'sent' THEN
        RETURN jsonb_build_object('result', 'already_sent', 'contact_id', v_contact_id, 'message_id', v_existing_msg_id);
    ELSE
        RETURN jsonb_build_object('result', 'already_reserved', 'contact_id', v_contact_id, 'message_id', v_existing_msg_id);
    END IF;
END;
$$;
"""
