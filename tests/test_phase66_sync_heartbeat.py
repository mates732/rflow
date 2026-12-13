"""Tests for outreach sync heartbeat."""

import pytest
import asyncio
from unittest.mock import AsyncMock, patch, MagicMock

from rflow.sync_heartbeat import OutreachSyncHeartbeat


@pytest.fixture
def sync_heartbeat(tmp_path):
    db_path = str(tmp_path / "sync_hb_test.db")
    return OutreachSyncHeartbeat(db_path=db_path, supabase_url="https://test.supabase.co", supabase_key="test-key", sync_interval_seconds=1)


@pytest.mark.asyncio
async def test_sync_once_supabase_unavailable(sync_heartbeat):
    with patch.object(sync_heartbeat.supabase, "health_check", new_callable=AsyncMock) as mock_hc:
        mock_hc.return_value = (False, "connection refused")
        result = await sync_heartbeat.sync_once()
        assert result["status"] == "supabase_unavailable"
        assert not sync_heartbeat.is_supabase_available


@pytest.mark.asyncio
async def test_sync_once_success(sync_heartbeat):
    with patch.object(sync_heartbeat.supabase, "health_check", new_callable=AsyncMock) as mock_hc:
        mock_hc.return_value = (True, "connected")
        result = await sync_heartbeat.sync_once()
        assert result["status"] == "completed"
        assert sync_heartbeat.is_supabase_available
        assert sync_heartbeat._last_sync_time is not None


@pytest.mark.asyncio
async def test_sync_once_already_syncing(sync_heartbeat):
    sync_heartbeat._syncing = True
    result = await sync_heartbeat.sync_once()
    assert result["status"] == "already_syncing"
    sync_heartbeat._syncing = False


@pytest.mark.asyncio
async def test_get_status(sync_heartbeat):
    status = sync_heartbeat.get_status()
    assert "supabase_available" in status
    assert "backlog" in status
    assert "syncing" in status


@pytest.mark.asyncio
async def test_sync_event_contact(sync_heartbeat):
    with patch.object(sync_heartbeat.supabase, "insert", new_callable=AsyncMock) as mock_insert:
        mock_insert.return_value = (True, {"id": "1"})
        result = await sync_heartbeat._sync_event("contact", "c1", "contact_discovered", {"normalized_email": "test@example.com"})
        assert result is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entity_type", "event_type"),
    [
        ("contact", "contact_discovered"),
        ("suppression", "suppressed"),
        ("message", "message_sent"),
        ("followup", "followup_scheduled"),
        ("unknown", "unknown"),
    ],
)
async def test_failed_or_unimplemented_sync_is_retried(
    sync_heartbeat, entity_type, event_type,
):
    sync_heartbeat.queue.enqueue(event_type, entity_type, "fixture", {})
    sync_heartbeat.supabase.health_check = AsyncMock(return_value=(True, "connected"))
    sync_heartbeat.supabase.insert = AsyncMock(return_value=(False, None))

    result = await sync_heartbeat.sync_once()

    assert result["synced"] == 0
    assert result["failed"] == 1
    ambiguous = entity_type in ("contact", "suppression")
    assert result["backlog"]["failed" if ambiguous else "pending"] == 1
    assert result["backlog"]["synced"] == 0
    assert sync_heartbeat.queue.get_pending() == []


@pytest.mark.asyncio
async def test_cancelled_remote_delivery_remains_held_for_reconciliation(sync_heartbeat):
    sync_heartbeat.queue.enqueue("contact_discovered", "contact", "fixture", {})
    sync_heartbeat.supabase.health_check = AsyncMock(return_value=(True, "connected"))
    started = asyncio.Event()

    async def delivery(*args):
        started.set()
        await asyncio.Event().wait()

    sync_heartbeat.supabase.insert = AsyncMock(side_effect=delivery)
    task = asyncio.create_task(sync_heartbeat.sync_once())
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sync_heartbeat.queue.get_backlog_count()["failed"] == 1
    assert sync_heartbeat.queue.claim_one() is None


@pytest.mark.asyncio
async def test_worker_shutdown_holds_inflight_delivery_and_closes_client(sync_heartbeat):
    sync_heartbeat.queue.enqueue("contact_discovered", "contact", "fixture", {})
    sync_heartbeat.supabase.health_check = AsyncMock(return_value=(True, "connected"))
    sync_heartbeat.supabase.close = AsyncMock()
    started = asyncio.Event()

    async def delivery(*args):
        started.set()
        await asyncio.Event().wait()

    sync_heartbeat.supabase.insert = AsyncMock(side_effect=delivery)
    await sync_heartbeat.start()
    await asyncio.wait_for(started.wait(), timeout=5)
    await sync_heartbeat.stop()
    sync_heartbeat.supabase.close.assert_awaited_once()
    assert not sync_heartbeat.is_running
    assert sync_heartbeat.queue.get_backlog_count()["failed"] == 1
    assert sync_heartbeat.queue.claim_one() is None


@pytest.mark.asyncio
async def test_accepted_delivery_without_ack_is_not_retried(sync_heartbeat):
    sync_heartbeat.queue.enqueue("contact_discovered", "contact", "fixture", {})
    sync_heartbeat.supabase.health_check = AsyncMock(return_value=(True, "connected"))
    sync_heartbeat.supabase.insert = AsyncMock(return_value=(True, {"id": "fixture"}))
    with patch.object(sync_heartbeat.queue, "mark_delivery_synced", return_value=False):
        result = await sync_heartbeat.sync_once()
    assert result["status"] == "degraded"
    assert result["backlog"]["failed"] == 1
    assert sync_heartbeat.queue.claim_one() is None


@pytest.mark.asyncio
async def test_successful_remote_delivery_is_acknowledged(sync_heartbeat):
    sync_heartbeat.queue.enqueue("contact_discovered", "contact", "fixture", {})
    sync_heartbeat.supabase.health_check = AsyncMock(return_value=(True, "connected"))
    sync_heartbeat.supabase.insert = AsyncMock(return_value=(True, {"id": "fixture"}))
    result = await sync_heartbeat.sync_once()
    assert result["status"] == "completed"
    assert result["backlog"]["synced"] == 1
    assert result["backlog"]["failed"] == 0


@pytest.mark.asyncio
async def test_two_workers_do_not_sync_the_same_event(tmp_path):
    path = str(tmp_path / "shared.sqlite")
    first = OutreachSyncHeartbeat(path)
    second = OutreachSyncHeartbeat(path)
    first.queue.enqueue("event", "contact", "fixture", {})
    first.supabase.health_check = AsyncMock(return_value=(True, "connected"))
    second.supabase.health_check = AsyncMock(return_value=(True, "connected"))
    started = asyncio.Event()
    release = asyncio.Event()

    async def deliver(*args):
        started.set()
        await release.wait()
        return True

    first._sync_event = AsyncMock(side_effect=deliver)
    second._sync_event = AsyncMock(return_value=True)
    running = asyncio.create_task(first.sync_once())
    await asyncio.wait_for(started.wait(), timeout=5)
    result = await second.sync_once()
    release.set()
    assert (await running)["synced"] == 1
    assert result["synced"] == 0
    second._sync_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_acknowledgment_is_not_reported_as_success(sync_heartbeat):
    sync_heartbeat.queue.enqueue("event", "contact", "fixture", {})
    sync_heartbeat.supabase.health_check = AsyncMock(return_value=(True, "connected"))
    sync_heartbeat._sync_event = AsyncMock(return_value=True)
    with patch.object(sync_heartbeat.queue, "mark_synced", return_value=False):
        result = await sync_heartbeat.sync_once()
    assert result["synced"] == 0
    assert result["failed"] == 1
    assert not sync_heartbeat._last_sync_success


def test_postgres_worker_remains_disabled_until_delivery_is_idempotent():
    with pytest.raises(RuntimeError, match="idempotent"):
        OutreachSyncHeartbeat("pg:postgresql://localhost/example")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
