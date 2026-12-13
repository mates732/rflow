"""Tests for Supabase client and outreach ledger integration."""

import pytest
from unittest.mock import AsyncMock, patch, MagicMock
import httpx

from rflow.supabase_client import SupabaseClient, is_configured


@pytest.fixture
def configured_client():
    return SupabaseClient(url="https://test.supabase.co", key="test-key-123")


@pytest.fixture
def unconfigured_client():
    return SupabaseClient(url="", key="")


# ── Configuration tests ──────────────────────────────────────────────────────

def test_unconfigured_client_reports_not_configured(unconfigured_client):
    assert not unconfigured_client.is_configured


def test_configured_client_reports_configured(configured_client):
    assert configured_client.is_configured


@pytest.mark.asyncio
async def test_health_check_unconfigured(unconfigured_client):
    ok, msg = await unconfigured_client.health_check()
    assert not ok
    assert "not configured" in msg.lower()


@pytest.mark.asyncio
async def test_health_check_table_not_found(configured_client):
    mock_resp = MagicMock()
    mock_resp.status_code = 404
    mock_resp.text = "not found"
    with patch.object(configured_client, "_get_client") as mock_get:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get.return_value = mock_client
        ok, msg = await configured_client.health_check()
        assert not ok
        assert "not found" in msg.lower() or "schema" in msg.lower()


@pytest.mark.asyncio
async def test_health_check_success(configured_client):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = []
    with patch.object(configured_client, "_get_client") as mock_get:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get.return_value = mock_client
        ok, msg = await configured_client.health_check()
        assert ok
        assert "connected" in msg.lower()


# ── RPC tests ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rpc_success(configured_client):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"result": "reserved", "contact_id": "abc", "message_id": "def"}
    with patch.object(configured_client, "_get_client") as mock_get:
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_resp)
        mock_get.return_value = mock_client
        ok, result = await configured_client.rpc("reserve_first_email", {"p_email": "test@example.com"})
        assert ok
        assert result["result"] == "reserved"


@pytest.mark.asyncio
async def test_rpc_failure(configured_client):
    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_resp.text = "Internal Server Error"
    with patch.object(configured_client, "_get_client") as mock_get:
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_resp)
        mock_get.return_value = mock_client
        ok, result = await configured_client.rpc("reserve_first_email", {"p_email": "test@example.com"})
        assert not ok


@pytest.mark.asyncio
async def test_rpc_unconfigured(unconfigured_client):
    ok, result = await unconfigured_client.rpc("reserve_first_email", {"p_email": "test@example.com"})
    assert not ok
    assert "not configured" in str(result).lower()


# ── Select/Insert/Update tests ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_select_success(configured_client):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = [{"id": "1", "normalized_email": "test@example.com"}]
    with patch.object(configured_client, "_get_client") as mock_get:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_get.return_value = mock_client
        ok, rows = await configured_client.select("outreach_contacts", {"normalized_email": "test@example.com"})
        assert ok
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_insert_success(configured_client):
    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = [{"id": "new-id", "normalized_email": "test@example.com"}]
    with patch.object(configured_client, "_get_client") as mock_get:
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_resp)
        mock_get.return_value = mock_client
        ok, row = await configured_client.insert("outreach_contacts", {"normalized_email": "test@example.com"})
        assert ok
        assert row["id"] == "new-id"


@pytest.mark.asyncio
async def test_insert_unconfigured(unconfigured_client):
    ok, row = await unconfigured_client.insert("outreach_contacts", {"normalized_email": "test@example.com"})
    assert not ok
    assert row is None


# ── is_configured function test ───────────────────────────────────────────────

def test_is_configured_function():
    import os
    # Without env vars, should be False
    orig_url = os.environ.get("SUPABASE_URL", "")
    orig_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    os.environ.pop("SUPABASE_URL", None)
    os.environ.pop("SUPABASE_SERVICE_ROLE_KEY", None)
    assert not is_configured()
    # Restore
    if orig_url:
        os.environ["SUPABASE_URL"] = orig_url
    if orig_key:
        os.environ["SUPABASE_SERVICE_ROLE_KEY"] = orig_key


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
