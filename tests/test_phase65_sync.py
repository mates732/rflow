"""Tests for SQLite-to-Supabase sync queue."""

import pytest
import tempfile
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from rflow.outreach_sync import OutreachSyncQueue


@pytest.fixture
def sync_queue(tmp_path):
    db_path = str(tmp_path / "sync_test.db")
    return OutreachSyncQueue(db_path)


def test_postgres_queue_startup_does_not_open_sqlite(monkeypatch):
    def unexpected_sqlite(*args, **kwargs):
        pytest.fail("PostgreSQL locators must never open SQLite")

    monkeypatch.setattr("rflow.outreach_sync.sqlite3.connect", unexpected_sqlite)
    OutreachSyncQueue("pg:postgresql://localhost/example")


def test_enqueue_and_get_pending(sync_queue):
    event_id = sync_queue.enqueue("contact_discovered", "contact", "c1", {"email": "test@example.com"})
    assert event_id != ""
    pending = sync_queue.get_pending()
    assert len(pending) == 1
    assert pending[0]["event_type"] == "contact_discovered"


def test_enqueue_idempotent(sync_queue):
    id1 = sync_queue.enqueue("contact_discovered", "contact", "c1", {"email": "test@example.com"})
    id2 = sync_queue.enqueue("contact_discovered", "contact", "c1", {"email": "test@example.com"})
    assert id1 == id2
    pending = sync_queue.get_pending()
    assert len(pending) == 1


def test_transactional_enqueue_rolls_back_and_rejects_conflicting_payload(sync_queue):
    conn = sync_queue._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        OutreachSyncQueue.enqueue_in_transaction(conn, "event", "contact", "fixture", {"v": 1}, postgres=False)
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM outreach_sync_queue").fetchone()[0] == 0
        conn.execute("BEGIN IMMEDIATE")
        event_id = OutreachSyncQueue.enqueue_in_transaction(
            conn, "event", "contact", "fixture", {"v": 1}, postgres=False,
        )
        conn.commit()
        assert sync_queue.enqueue("event", "contact", "fixture", {"v": 1}) == event_id
        with pytest.raises(ValueError, match="conflicts"):
            OutreachSyncQueue.enqueue_in_transaction(
                conn, "event", "contact", "fixture", {"v": 2}, postgres=False,
            )
        conn.rollback()
        with pytest.raises(ValueError, match="conflicts"):
            OutreachSyncQueue.enqueue_in_transaction(
                conn, "event", "contact", "fixture", {"v": True}, postgres=False,
            )
        conn.rollback()
        assert len(sync_queue.get_pending()) == 1
    finally:
        conn.close()


def test_mark_synced(sync_queue):
    event_id = sync_queue.enqueue("contact_discovered", "contact", "c1", {})
    sync_queue.mark_synced(event_id)
    pending = sync_queue.get_pending()
    assert len(pending) == 0
    backlog = sync_queue.get_backlog_count()
    assert backlog["synced"] == 1


def test_mark_failed_with_retry(sync_queue):
    event_id = sync_queue.enqueue("contact_discovered", "contact", "c1", {})
    sync_queue.mark_failed(event_id, "connection timeout", max_attempts=5)
    backlog = sync_queue.get_backlog_count()
    assert backlog["pending"] == 1
    # Event is pending but scheduled for retry in the future
    # (not immediately available via get_pending which filters by next_retry_at)


def test_mark_failed_dead_letter(sync_queue):
    event_id = sync_queue.enqueue("contact_discovered", "contact", "c1", {})
    for i in range(5):
        sync_queue.mark_failed(event_id, f"error {i}", max_attempts=5)
    backlog = sync_queue.get_backlog_count()
    assert backlog["dead_letter"] == 1
    pending = sync_queue.get_pending()
    assert len(pending) == 0


def test_backlog_count(sync_queue):
    sync_queue.enqueue("e1", "contact", "c1", {})
    sync_queue.enqueue("e2", "contact", "c2", {})
    backlog = sync_queue.get_backlog_count()
    assert backlog["pending"] == 2
    assert backlog["synced"] == 0


def test_claim_fences_other_workers_and_reclaims_expired(sync_queue):
    event_id = sync_queue.enqueue("event", "contact", "fixture", {})
    first = sync_queue.claim_one()
    assert first["id"] == event_id
    assert sync_queue.claim_one() is None
    assert not sync_queue.mark_synced(event_id, "wrong-token")
    assert not sync_queue.mark_failed(event_id, "wrong owner", claim_token="wrong-token")
    assert not sync_queue.mark_synced(event_id)
    with sqlite3.connect(sync_queue.db_path) as connection:
        connection.execute(
            "UPDATE outreach_sync_queue SET claim_expires_at='2000-01-01' WHERE id=?",
            (event_id,),
        )
    second = OutreachSyncQueue(sync_queue.db_path).claim_one()
    assert second["id"] == event_id
    assert second["claim_token"] != first["claim_token"]
    assert not sync_queue.mark_synced(event_id, first["claim_token"])
    assert sync_queue.mark_synced(event_id, second["claim_token"])
    assert sync_queue.get_backlog_count()["synced"] == 1


def test_concurrent_claims_do_not_share_an_event(sync_queue):
    sync_queue.enqueue("event", "contact", "fixture", {})
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: sync_queue.claim_one(), range(8)))
    assert sum(result is not None for result in results) == 1


def test_ordered_claim_requires_postgres(sync_queue):
    with pytest.raises(ValueError, match="require PostgreSQL"):
        sync_queue.claim_one(ordered=True)


def test_ambiguous_delivery_cannot_be_reclaimed_after_lease_expiry(sync_queue):
    event_id = sync_queue.enqueue("contact_discovered", "contact", "fixture", {})
    claim = sync_queue.claim_one()
    assert not sync_queue.mark_delivery_started(event_id, "wrong-token")
    assert sync_queue.mark_delivery_started(event_id, claim["claim_token"])
    assert not sync_queue.mark_delivery_synced(event_id, "wrong-token")
    with sqlite3.connect(sync_queue.db_path) as connection:
        connection.execute(
            "UPDATE outreach_sync_queue SET claim_expires_at='2000-01-01' WHERE id=?",
            (event_id,),
        )
    assert not sync_queue.mark_delivery_synced(event_id, claim["claim_token"])
    assert sync_queue.claim_one() is None
    assert sync_queue.get_backlog_count()["failed"] == 1


def test_existing_sqlite_queue_is_upgraded_without_losing_events(tmp_path):
    path = str(tmp_path / "old-queue.sqlite")
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE outreach_sync_queue (
                id TEXT PRIMARY KEY, event_type TEXT NOT NULL, entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}',
                status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
                last_attempt_at TIMESTAMP, next_retry_at TIMESTAMP,
                error_message TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                synced_at TIMESTAMP
            );
            INSERT INTO outreach_sync_queue(id,event_type,entity_type,entity_id)
            VALUES ('fixture','event','contact','fixture');
        """)
    queue = OutreachSyncQueue(path)
    assert queue.claim_one()["id"] == "fixture"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
