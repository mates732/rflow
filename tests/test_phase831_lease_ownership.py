"""Lease ownership, recovery and legacy-schema tests for outreach follow-ups."""

import asyncio
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from rflow.outreach_ledger import OutreachLedger
from rflow.models.prospect import Prospect


@pytest.fixture
def due_followup(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("RFLOW_ENV", "test")
    monkeypatch.setenv("RFLOW_TEST_ROOT", str(root))
    path = root / "ledger" / f"{uuid4().hex}.db"
    ledger = OutreachLedger(str(path))
    reservation = ledger.reserve_first_email("fictional@example.com", "Example Co")
    assert reservation.success
    assert ledger.mark_sent(
        reservation.message_id,
        sent_at=datetime(2020, 1, 6, tzinfo=timezone.utc),
    )
    [followup] = ledger.get_due_followups()
    return ledger, followup


def _claim(ledger, followup, worker="worker-a"):
    assert ledger.claim_followup(followup["id"], worker)
    return followup["id"]


def test_postgres_send_reconciliation_rejects_sqlite(due_followup):
    ledger, _ = due_followup
    with pytest.raises(ValueError, match="same PostgreSQL locator"):
        ledger.reconcile_postgres_followup_sends(str(ledger.db_path), "test")


def _lease_row(ledger, followup_id):
    with ledger._connect() as conn:
        return tuple(conn.execute(
            """SELECT status, draft_id, rejection_reason, claimed_at, claimed_by,
                      claim_expires_at
               FROM outreach_followups WHERE id=?""",
            (followup_id,),
        ).fetchone())


async def _seed_matching_prospect(state, followup):
    return await state.add_prospect(Prospect(
        id="matching-prospect",
        email=followup["normalized_email"],
        company="Fictional Company",
    ))


async def _seed_followup_origin(ledger, followup, state, prospect_id):
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_messages SET provider_message_id=? WHERE id=?",
            ("<origin@example.test>", followup["message_id"]),
        )
    origin_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email=followup["normalized_email"],
        subject="Original", body="Fictional original.", send_at="",
        status="sent", kind="sequence", mailbox_id="fixture-mailbox", provider="smtp",
    )
    await state.update_outbox_item(
        origin_id, message_id="origin@example.test", thread_ref="fixture-thread",
    )
    return origin_id


def test_valid_claim_owner_finalizes_and_closes_lease(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    assert ledger.mark_followup_processed(followup_id, "draft-a", "worker-a")
    assert _lease_row(ledger, followup_id) == ("processed", "draft-a", "", None, "", None)
    assert not ledger.mark_followup_processed(followup_id, "draft-b", "worker-a")


def test_reply_cancels_active_followup_and_fences_worker(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    assert ledger.record_reply(due["contact_id"])
    assert _lease_row(ledger, followup_id) == ("cancelled", "", "", None, "", None)
    assert not ledger.renew_followup_claim(followup_id, "worker-a")
    assert not ledger.reclaim_expired_claim(followup_id, "worker-b")
    assert not ledger.mark_followup_processed(
        followup_id, "draft-a", "worker-a", ("Fixture", "Draft"),
    )
    assert not ledger.mark_followup_rejected(followup_id, "late", "worker-a")
    assert ledger.pending_followup_drafts() == []


def test_wrong_owner_fails_without_modifying_claim(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    before = _lease_row(ledger, followup_id)
    assert not ledger.mark_followup_processed(followup_id, "draft-a", "worker-b")
    assert _lease_row(ledger, followup_id) == before


def test_expired_owner_cannot_finalize(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_followups SET claim_expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), followup_id),
        )
    before = _lease_row(ledger, followup_id)
    assert not ledger.mark_followup_processed(followup_id, "draft-a", "worker-a")
    assert _lease_row(ledger, followup_id) == before


def test_reclaimed_claim_fences_stale_worker(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_followups SET claim_expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), followup_id),
        )
    assert ledger.reclaim_expired_claim(followup_id, "worker-b")
    before = _lease_row(ledger, followup_id)
    assert not ledger.mark_followup_processed(followup_id, "draft-a", "worker-a")
    assert _lease_row(ledger, followup_id) == before
    assert ledger.mark_followup_processed(followup_id, "draft-b", "worker-b")


def test_active_claim_cannot_be_reclaimed_by_another_worker(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due, "worker-a")
    before = _lease_row(ledger, followup_id)

    assert not ledger.reclaim_expired_claim(followup_id, "worker-b")
    assert _lease_row(ledger, followup_id) == before


def test_concurrent_finalization_has_one_winner(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    attempts = (("worker-a", "draft-a"), ("worker-b", "draft-b"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(
            lambda args: ledger.mark_followup_processed(followup_id, args[1], args[0]),
            attempts,
        ))
    assert sorted(outcomes) == [False, True]
    row = _lease_row(ledger, followup_id)
    assert row[0] == "processed" and row[1] in {"draft-a", "draft-b"}


def test_only_current_owner_can_reject(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    before = _lease_row(ledger, followup_id)
    assert not ledger.mark_followup_rejected(followup_id, "wrong", "worker-b")
    assert _lease_row(ledger, followup_id) == before
    assert ledger.mark_followup_rejected(followup_id, "quality", "worker-a")
    assert _lease_row(ledger, followup_id) == ("rejected", "", "quality", None, "", None)


def test_lease_renewal_is_owner_checked_and_bounded(due_followup):
    ledger, due = due_followup
    followup_id = _claim(ledger, due, "worker-a")
    before = _lease_row(ledger, followup_id)[5]
    assert not ledger.renew_followup_claim(followup_id, "worker-b")
    assert ledger.renew_followup_claim(followup_id, "worker-a")
    after = _lease_row(ledger, followup_id)[5]
    assert after >= before
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_followups SET claim_expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), followup_id),
        )
    before_expired_renewal = _lease_row(ledger, followup_id)
    assert not ledger.renew_followup_claim(followup_id, "worker-a")
    assert _lease_row(ledger, followup_id) == before_expired_renewal
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_followups SET claimed_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(seconds=1201)).isoformat(), followup_id),
        )
        conn.execute(
            "UPDATE outreach_followups SET claim_expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) + timedelta(seconds=100)).isoformat(), followup_id),
        )
    before_max_lifetime = _lease_row(ledger, followup_id)
    assert not ledger.renew_followup_claim(followup_id, "worker-a")
    assert _lease_row(ledger, followup_id) == before_max_lifetime
    with pytest.raises(ValueError):
        ledger.renew_followup_claim(followup_id, "worker-a", 1201)


def test_generation_renews_and_stops_when_ownership_is_lost(monkeypatch):
    from rflow import followup_scheduler
    from rflow.followup_scheduler import FollowupScheduler

    monkeypatch.setattr(followup_scheduler, "LEASE_RENEW_INTERVAL_SECONDS", 0.005)
    scheduler = FollowupScheduler(":memory:")

    class ActiveLedger:
        renewals = 0

        def renew_followup_claim(self, *args):
            self.renewals += 1
            return True

    active = ActiveLedger()
    result = asyncio.run(scheduler._while_claim_is_live(
        active, "followup", asyncio.sleep(0.025, result={"subject": "safe"}),
    ))
    assert result == {"subject": "safe"} and active.renewals >= 2

    class LostLedger:
        def renew_followup_claim(self, *args):
            return False

    cancelled = asyncio.Event()

    async def long_generation():
        try:
            await asyncio.sleep(1)
        finally:
            cancelled.set()

    with pytest.raises(RuntimeError, match="lease was lost"):
        asyncio.run(scheduler._while_claim_is_live(
            LostLedger(), "followup", long_generation(),
        ))
    assert cancelled.is_set()


def test_recovery_publishes_one_pending_review_draft(due_followup, monkeypatch):
    from rflow import state as state_module
    from rflow.followup_scheduler import FollowupScheduler

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a",
        pending_draft=("Follow-up subject", "Fictional follow-up body."),
    )
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    main_path = str(due_followup[0].db_path) + ".main"
    scheduler = FollowupScheduler(main_path, brain=None)
    asyncio.run(scheduler._publish_pending_drafts(ledger))
    asyncio.run(scheduler._publish_pending_drafts(ledger))
    with sqlite3.connect(main_path) as conn:
        rows = conn.execute(
            "SELECT id, status, kind FROM outbox WHERE kind='followup'"
        ).fetchall()
    assert rows == [(draft_id, "pending_review", "followup")]
    assert ledger.pending_followup_drafts() == []
    assert ledger.processed_followup_draft_ids() == {draft_id}


@pytest.mark.asyncio
async def test_publication_links_the_matching_main_prospect(due_followup, monkeypatch):
    from rflow import state as state_module
    from rflow.followup_scheduler import FollowupScheduler

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    main_path = str(ledger.db_path) + ".main"
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    state = state_module.StateManager(main_path)
    await state.init_db()
    prospect_id = await _seed_matching_prospect(state, due)
    scheduler = FollowupScheduler(main_path, ledger_db_path=str(ledger.db_path))
    await scheduler._publish_pending_drafts(ledger)
    item = await state.get_outbox_item(draft_id)
    assert prospect_id != due["contact_id"]
    assert item["prospect_id"] == prospect_id
    assert item["to_email"] == due["normalized_email"]


@pytest.mark.asyncio
@pytest.mark.parametrize("origin_count", [0, 1, 2])
async def test_publication_uses_only_an_unambiguous_sent_origin(due_followup, monkeypatch, origin_count):
    from rflow import state as state_module
    from rflow.followup_scheduler import FollowupScheduler

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_messages SET provider_message_id=? WHERE id=?",
            ("<origin@example.test>", due["message_id"]),
        )
    main_path = str(ledger.db_path) + ".main"
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    state = state_module.StateManager(main_path)
    await state.init_db()
    prospect_id = await _seed_matching_prospect(state, due)
    for _ in range(origin_count):
        origin_id = await state.add_outbox_item(
            prospect_id=prospect_id, to_email=due["normalized_email"],
            subject="Original", body="Fictional original.", send_at="",
            status="sent", kind="sequence", mailbox_id="fixture-mailbox", provider="smtp",
        )
        await state.update_outbox_item(
            origin_id, message_id="origin@example.test", thread_ref="fixture-thread",
        )
    scheduler = FollowupScheduler(main_path, ledger_db_path=str(ledger.db_path))
    await scheduler._publish_pending_drafts(ledger)
    item = await state.get_outbox_item(draft_id)
    if origin_count == 1:
        assert (item["mailbox_id"], item["provider"], item["thread_ref"], item["in_reply_to"]) == (
            "fixture-mailbox", "smtp", "fixture-thread", "origin@example.test",
        )
    else:
        assert not any(item[key] for key in ("mailbox_id", "provider", "thread_ref", "in_reply_to"))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending_review", "approved"])
async def test_recovery_links_only_unapproved_orphaned_ledger_drafts(due_followup, monkeypatch, status):
    from rflow import state as state_module
    from rflow.followup_scheduler import FollowupScheduler

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    main_path = str(ledger.db_path) + ".main"
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    scheduler = FollowupScheduler(main_path, ledger_db_path=str(ledger.db_path))
    await scheduler._publish_pending_drafts(ledger)
    assert ledger.pending_followup_drafts() == []
    state = state_module.StateManager(main_path)
    prospect_id = await _seed_matching_prospect(state, due)
    with sqlite3.connect(main_path) as conn:
        conn.execute("UPDATE outbox SET status=? WHERE id=?", (status, draft_id))
    assert await state.add_outbox_item(
        item_id="unrelated-draft", prospect_id="unknown-contact",
        to_email=due["normalized_email"], subject="Fixture", body="Other draft.",
        send_at="", kind="followup",
    ) == "unrelated-draft"

    await scheduler._publish_pending_drafts(ledger)
    item = await state.get_outbox_item(draft_id)
    assert item["prospect_id"] == (
        prospect_id if status == "pending_review" else due["contact_id"]
    )
    assert (await state.get_outbox_item("unrelated-draft"))["prospect_id"] == "unknown-contact"


def test_reply_reconciliation_cancels_published_draft_after_restart(due_followup, monkeypatch):
    from rflow import state as state_module
    from rflow.followup_scheduler import FollowupScheduler

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    main_path = str(ledger.db_path) + ".main"
    scheduler = FollowupScheduler(main_path, ledger_db_path=str(ledger.db_path))
    asyncio.run(scheduler._publish_pending_drafts(ledger))
    with sqlite3.connect(main_path) as conn:
        conn.execute("UPDATE outbox SET status='approved' WHERE id=?", (draft_id,))
    assert ledger.record_reply(due["contact_id"], "reply@example.test")
    assert ledger.replied_followup_draft_ids(due["contact_id"]) == [draft_id]
    asyncio.run(scheduler._publish_pending_drafts(ledger))
    with sqlite3.connect(main_path) as conn:
        assert conn.execute(
            "SELECT status, error FROM outbox WHERE id=?", (draft_id,),
        ).fetchone() == ("cancelled", "stop_on_reply")


def test_reply_during_publication_cancels_draft(due_followup, monkeypatch):
    from rflow import state as state_module
    from rflow.followup_scheduler import FollowupScheduler

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    original_add = state_module.StateManager.add_outbox_item

    async def publish_then_reply(self, **kwargs):
        result = await original_add(self, **kwargs)
        assert ledger.record_reply(due["contact_id"], "reply@example.test")
        return result

    monkeypatch.setattr(state_module.StateManager, "add_outbox_item", publish_then_reply)
    main_path = str(ledger.db_path) + ".main"
    scheduler = FollowupScheduler(main_path, ledger_db_path=str(ledger.db_path))
    asyncio.run(scheduler._publish_pending_drafts(ledger))
    assert ledger.pending_followup_drafts() == []
    with sqlite3.connect(main_path) as conn:
        assert conn.execute(
            "SELECT status, error FROM outbox WHERE id=?", (draft_id,),
        ).fetchone() == ("cancelled", "stop_on_reply")


def test_reply_before_publication_does_not_publish_draft(due_followup, monkeypatch):
    from rflow import state as state_module
    from rflow.followup_scheduler import FollowupScheduler

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    assert ledger.mark_followup_processed(
        followup_id, str(uuid4()), "worker-a", ("Fixture", "Fictional draft."),
    )
    assert ledger.record_reply(due["contact_id"], "reply@example.test")
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    main_path = str(ledger.db_path) + ".main"
    scheduler = FollowupScheduler(main_path, ledger_db_path=str(ledger.db_path))
    asyncio.run(scheduler._publish_pending_drafts(ledger))
    with sqlite3.connect(main_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("separate", [False, True])
async def test_sqlite_followup_claim_is_fenced_by_reply(due_followup, monkeypatch, separate):
    from rflow import state as state_module

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    main_path = str(ledger.db_path) + ".main" if separate else str(ledger.db_path)
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(ledger.db_path))
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    state = state_module.StateManager(main_path)
    await state.init_db()
    prospect_id = await _seed_matching_prospect(state, due)
    assert prospect_id != due["contact_id"]
    assert await state.add_outbox_item(
        item_id=draft_id, prospect_id=prospect_id,
        to_email=due["normalized_email"], subject="Fixture", body="Fictional draft.",
        send_at="", kind="followup", status="approved",
    ) == draft_id

    with ledger._connect() as locker:
        locker.execute("BEGIN IMMEDIATE")
        locker.execute(
            "UPDATE outreach_contacts SET current_status='replied' WHERE id=?",
            (due["contact_id"],),
        )
        pending = asyncio.create_task(state.claim_outbox_item(draft_id))
        await asyncio.sleep(0.2)
        assert not pending.done()
        locker.commit()
        assert not await pending
    assert (await state.get_outbox_item(draft_id))["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("separate", [False, True])
async def test_sqlite_followup_claim_requires_matching_active_ledger(due_followup, monkeypatch, separate):
    from rflow import state as state_module

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    main_path = str(ledger.db_path) + ".main" if separate else str(ledger.db_path)
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(ledger.db_path))
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    state = state_module.StateManager(main_path)
    await state.init_db()
    prospect_id = await _seed_matching_prospect(state, due)
    await _seed_followup_origin(ledger, due, state, prospect_id)
    assert await state.add_outbox_item(
        item_id=draft_id, prospect_id=prospect_id,
        to_email=due["normalized_email"], subject="Fixture", body="Fictional draft.",
        send_at="", kind="followup", status="approved", mailbox_id="fixture-mailbox",
        provider="smtp", thread_ref="fixture-thread", in_reply_to="origin@example.test",
    ) == draft_id
    missing = str(ledger.db_path) + ".missing"
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", missing)
    assert not await state.claim_outbox_item(draft_id)
    assert not Path(missing).exists()
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(ledger.db_path))
    with sqlite3.connect(main_path) as conn:
        conn.execute("UPDATE outbox SET to_email='other@example.test' WHERE id=?", (draft_id,))
    assert not await state.claim_outbox_item(draft_id)
    with sqlite3.connect(main_path) as conn:
        conn.execute("UPDATE outbox SET to_email=? WHERE id=?", (due["normalized_email"], draft_id))
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_contacts SET current_status=NULL WHERE id=?", (due["contact_id"],),
        )
    assert not await state.claim_outbox_item(draft_id)
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE outreach_contacts SET current_status='first_email_sent' WHERE id=?",
            (due["contact_id"],),
        )
    assert await state.claim_outbox_item(draft_id)
    assert (await state.get_outbox_item(draft_id))["status"] == "sending"


@pytest.mark.asyncio
@pytest.mark.parametrize("separate", [False, True])
async def test_sqlite_claim_locks_ledger_until_claim_commit(due_followup, monkeypatch, separate):
    from rflow import state as state_module

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    main_path = str(ledger.db_path) + ".main" if separate else str(ledger.db_path)
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(ledger.db_path))
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    state = state_module.StateManager(main_path)
    await state.init_db()
    prospect_id = await _seed_matching_prospect(state, due)
    await _seed_followup_origin(ledger, due, state, prospect_id)
    assert await state.add_outbox_item(
        item_id=draft_id, prospect_id=prospect_id,
        to_email=due["normalized_email"], subject="Fixture", body="Fictional draft.",
        send_at="", kind="followup", status="approved", mailbox_id="fixture-mailbox",
        provider="smtp", thread_ref="fixture-thread", in_reply_to="origin@example.test",
    ) == draft_id
    entered, release = threading.Event(), threading.Event()
    original_connect = state._connect

    def pause_claim():
        entered.set()
        if not release.wait(5):
            raise RuntimeError("claim test timed out")
        return 0

    @asynccontextmanager
    async def paused_connection():
        async with original_connect() as db:
            await db.create_function("pause_test_claim", 0, pause_claim)
            await db.execute(
                """CREATE TEMP TRIGGER pause_claim BEFORE UPDATE OF status ON outbox
                   WHEN NEW.status='sending' BEGIN SELECT pause_test_claim(); END"""
            )
            yield db

    monkeypatch.setattr(state, "_connect", paused_connection)
    claim = asyncio.create_task(state.claim_outbox_item(draft_id))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        reply = asyncio.create_task(asyncio.to_thread(
            ledger.record_reply, due["contact_id"], "reply@example.test",
        ))
        await asyncio.sleep(0.2)
        assert not reply.done()
    finally:
        release.set()
    assert await claim
    assert await reply


@pytest.mark.asyncio
@pytest.mark.parametrize("separate", [False, True])
@pytest.mark.parametrize("change", [
    "none", "missing", "ambiguous", "mailbox", "provider", "thread", "reference",
    "ledger_status", "ledger_contact", "ledger_reference", "missing_provider",
    "origin_recipient", "origin_prospect", "origin_environment",
])
async def test_followup_claim_requires_unchanged_unique_sent_origin(
    due_followup, monkeypatch, separate, change,
):
    from rflow import state as state_module

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    main_path = str(ledger.db_path) + ".main" if separate else str(ledger.db_path)
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(ledger.db_path))
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    state = state_module.StateManager(main_path)
    await state.init_db()
    prospect_id = await _seed_matching_prospect(state, due)
    origin_id = await _seed_followup_origin(ledger, due, state, prospect_id)
    assert await state.add_outbox_item(
        item_id=draft_id, prospect_id=prospect_id, to_email=due["normalized_email"],
        subject="Fixture", body="Fictional draft.", send_at="", kind="followup",
        status="approved", mailbox_id="fixture-mailbox", provider="smtp",
        thread_ref="fixture-thread", in_reply_to="origin@example.test",
    ) == draft_id

    if change == "ambiguous":
        await _seed_followup_origin(ledger, due, state, prospect_id)
    elif change == "ledger_status":
        with ledger._connect() as conn:
            conn.execute("UPDATE outreach_messages SET status='failed' WHERE id=?",
                         (due["message_id"],))
    elif change == "ledger_contact":
        other = ledger.reserve_first_email("other@fixture.example", "Fictional Company")
        assert other.success
        with ledger._connect() as conn:
            conn.execute("UPDATE outreach_messages SET contact_id=? WHERE id=?",
                         (other.contact_id, due["message_id"]))
    elif change == "ledger_reference":
        with ledger._connect() as conn:
            conn.execute("UPDATE outreach_messages SET provider_message_id=? WHERE id=?",
                         ("other@fixture.example", due["message_id"]))
    elif change != "none":
        with sqlite3.connect(main_path) as conn:
            if change == "missing":
                conn.execute("UPDATE outbox SET status='failed' WHERE id=?", (origin_id,))
            elif change == "missing_provider":
                conn.execute("UPDATE outbox SET provider='' WHERE id IN (?,?)",
                             (origin_id, draft_id))
            elif change.startswith("origin_"):
                column = {
                    "origin_recipient": "to_email", "origin_prospect": "prospect_id",
                    "origin_environment": "environment",
                }[change]
                conn.execute(f"UPDATE outbox SET {column}='changed' WHERE id=?", (origin_id,))
            else:
                column = {
                    "mailbox": "mailbox_id", "provider": "provider",
                    "thread": "thread_ref", "reference": "in_reply_to",
                }[change]
                conn.execute(f"UPDATE outbox SET {column}='changed' WHERE id=?", (draft_id,))

    assert await state.claim_outbox_item(draft_id) is (change == "none")
    assert (await state.get_outbox_item(draft_id))["status"] == (
        "sending" if change == "none" else "approved"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", [
        "policy", "provider", "mailbox", "missing", "cancelled",
        "late_provider", "late_body", "late_cancelled", "late_body_strict",
    ],
)
async def test_claimed_ledger_followup_rechecks_sending_identity_and_policy(
    due_followup, monkeypatch, caplog, change,
):
    from rflow import state as state_module
    from rflow.operator_center import set_automation
    from tests.test_outbox_native import FakeProvider, make_sender

    ledger, due = due_followup
    followup_id = _claim(ledger, due)
    draft_id = str(uuid4())
    assert ledger.mark_followup_processed(
        followup_id, draft_id, "worker-a", ("Fixture", "Fictional draft."),
    )
    main_path = str(ledger.db_path) + ".main"
    monkeypatch.setenv("RFLOW_LEDGER_DB_PATH", str(ledger.db_path))
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    state = state_module.StateManager(main_path)
    await state.init_db()
    prospect_id = await _seed_matching_prospect(state, due)
    origin_id = await _seed_followup_origin(ledger, due, state, prospect_id)
    await state.update_outbox_item(origin_id, mailbox_id="")
    assert await state.add_outbox_item(
        item_id=draft_id, prospect_id=prospect_id, to_email=due["normalized_email"],
        subject="Fixture", body="Fictional draft.", send_at="", kind="followup",
        status="approved", approved_by="autopilot", mailbox_id="",
        provider="smtp", thread_ref="fixture-thread", in_reply_to="origin@example.test",
    ) == draft_id
    await set_automation(state, "follow_up_automation", True)
    original_claim = state.claim_outbox_item
    original_get = state.get_outbox_item

    async def disable_after_claim(item_id):
        claimed = await original_claim(item_id)
        if claimed:
            if change == "policy":
                await set_automation(state, "follow_up_automation", False)
            elif change == "missing":
                monkeypatch.setattr(state, "get_outbox_item", AsyncMock(return_value=None))
            elif change == "cancelled":
                await state.update_outbox_item(item_id, status="cancelled")
            elif change in ("provider", "mailbox"):
                await state.update_outbox_item(
                    item_id, **{change if change == "provider" else "mailbox_id": "changed"},
                )
        return claimed

    monkeypatch.setattr(state, "claim_outbox_item", disable_after_claim)
    original_rate = state.outbox_send_rate

    async def change_before_delivery(*args, **kwargs):
        rate = await original_rate(*args, **kwargs)
        if change == "late_provider":
            await state.update_outbox_item(draft_id, provider="changed")
        elif change in ("late_body", "late_body_strict"):
            await state.update_outbox_item(draft_id, body="Changed fictional draft.")
        elif change == "late_cancelled":
            await state.update_outbox_item(draft_id, status="cancelled")
        return rate

    monkeypatch.setattr(state, "outbox_send_rate", change_before_delivery)
    provider = FakeProvider()
    provider.name = "smtp"
    sender = make_sender(state, provider)
    if change == "late_body_strict":
        from rflow import outreach, reviewed_sending

        monkeypatch.setattr(outreach, "enabled", lambda config: True)
        monkeypatch.setattr(outreach, "sender_problem", lambda provider, config: None)
        monkeypatch.setattr(reviewed_sending, "enabled", lambda config: False)
        monkeypatch.setattr(state, "reserve_outreach_send", AsyncMock(return_value=True))
        monkeypatch.setattr(state, "finish_outreach_send", AsyncMock())
    # Exercise the post-claim policy recheck without lifting the production hold.
    monkeypatch.setattr(sender, "_blocked", AsyncMock(return_value=None))
    await sender._drain_due(item_id=draft_id)
    assert provider.sent == []
    item = await original_get(draft_id)
    if change == "policy":
        assert item["status"] == "approved"
        assert item["error"] == "waiting: operator automation control changed"
    elif change == "missing":
        assert item["status"] == "sending"
        assert "claimed outbox item" in caplog.text
    elif change in ("cancelled", "late_cancelled"):
        assert item["status"] == "cancelled"
    elif change in ("late_provider", "late_body", "late_body_strict"):
        assert item["status"] == "pending_review"
        assert item["error"] == "ledger follow-up changed before delivery"
        if change == "late_body_strict":
            state.finish_outreach_send.assert_awaited_once_with(
                draft_id, "failed", "follow-up changed before delivery",
            )
    else:
        assert item["status"] == "pending_review"
        assert item["error"] == "ledger follow-up originating inbox or provider changed"


def test_recovery_reuses_persisted_draft_after_publication_ack_failure(due_followup, monkeypatch):
    from rflow import state as state_module
    from rflow.followup_scheduler import FollowupScheduler

    ledger, due = due_followup
    main_path = str(ledger.db_path) + ".main"
    monkeypatch.setattr(state_module, "_notify_operator", AsyncMock())
    generated = AsyncMock(return_value={
        "subject": "Persisted subject",
        "body": "Persisted fictional draft.",
    })
    first_scheduler = FollowupScheduler(
        main_path, ledger_db_path=str(ledger.db_path), brain=object(),
    )
    first_scheduler._generate = generated
    original_ack = OutreachLedger.mark_followup_draft_published
    fail_ack = True

    def fail_after_outbox_write(self, followup_id, draft_id):
        nonlocal fail_ack
        if fail_ack:
            fail_ack = False
            raise OSError("simulated crash after Outbox persistence")
        return original_ack(self, followup_id, draft_id)

    monkeypatch.setattr(
        OutreachLedger, "mark_followup_draft_published", fail_after_outbox_write,
    )
    first_result = asyncio.run(first_scheduler.process_due_followups())
    assert first_result["errors"] == 1
    generated.assert_awaited_once()
    [pending] = ledger.pending_followup_drafts()

    with sqlite3.connect(main_path) as conn:
        rows = conn.execute(
            "SELECT id, status, subject, body FROM outbox WHERE kind='followup'"
        ).fetchall()
    assert rows == [(pending["draft_id"], "pending_review", "Persisted subject",
                     "Persisted fictional draft.")]
    state = state_module.StateManager(main_path)
    prospect_id = asyncio.run(_seed_matching_prospect(state, due))

    monkeypatch.setattr(
        OutreachLedger, "mark_followup_draft_published", original_ack,
    )
    second_scheduler = FollowupScheduler(
        main_path, ledger_db_path=str(ledger.db_path),
        brain=SimpleNamespace(think_json=AsyncMock(
            side_effect=AssertionError("recovery must reuse the persisted draft"),
        )),
    )
    recovered = asyncio.run(second_scheduler.process_due_followups())
    assert recovered["processed"] == 0
    second_scheduler.brain.think_json.assert_not_awaited()
    generated.assert_awaited_once()
    assert ledger.pending_followup_drafts() == []
    with sqlite3.connect(main_path) as conn:
        rows = conn.execute(
            "SELECT id, status, subject, body FROM outbox WHERE kind='followup'"
        ).fetchall()
    assert rows == [(pending["draft_id"], "pending_review", "Persisted subject",
                     "Persisted fictional draft.")]
    with sqlite3.connect(main_path) as conn:
        assert conn.execute(
            "SELECT prospect_id FROM outbox WHERE id=?", (pending["draft_id"],),
        ).fetchone()[0] == prospect_id


@pytest.mark.parametrize("legacy_schema", ["pre_lease", "deployed_v46"])
def test_legacy_schema_adds_lease_columns_and_preserves_rows(due_followup, legacy_schema):
    ledger, due = due_followup
    path = ledger.db_path
    ledger._connect().close()

    legacy = sqlite3.connect(path)
    legacy.execute("PRAGMA foreign_keys=OFF")
    legacy.execute("BEGIN IMMEDIATE")
    sql = legacy.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='outreach_followups'"
    ).fetchone()[0]
    if legacy_schema == "deployed_v46":
        sql = re.sub(r",\s*draft_id TEXT DEFAULT ''", "", sql)
        sql = re.sub(r",\s*rejection_reason TEXT DEFAULT ''", "", sql)
    sql = re.sub(r",\s*claimed_at TIMESTAMP", "", sql)
    sql = re.sub(r",\s*claimed_by TEXT DEFAULT ''", "", sql)
    sql = re.sub(r",\s*claim_expires_at TIMESTAMP", "", sql)
    sql = re.sub(
        r"'claimed',\s*'processed',\s*'rejected',\s*",
        "",
        sql,
    )
    legacy.execute("ALTER TABLE outreach_followups RENAME TO new_followups")
    sql = sql.replace('"new_followups"', '"outreach_followups"')
    sql = sql.replace("new_followups", "outreach_followups")
    legacy.execute(sql)
    excluded = {"claimed_at", "claimed_by", "claim_expires_at"}
    if legacy_schema == "deployed_v46":
        excluded.update({"draft_id", "rejection_reason"})
    columns = [
        row[1] for row in legacy.execute("PRAGMA table_info(new_followups)")
        if row[1] not in excluded
    ]
    quoted = ", ".join(f'"{name}"' for name in columns)
    legacy.execute(
        f"INSERT INTO outreach_followups ({quoted}) SELECT {quoted} FROM new_followups"
    )
    legacy.execute("DROP TABLE new_followups")
    if legacy_schema == "deployed_v46":
        legacy.execute(
            "UPDATE outreach_followups SET status='failed' WHERE id=?",
            (due["id"],),
        )
    else:
        legacy.execute(
            "UPDATE outreach_followups SET status='failed', draft_id='legacy-draft', "
            "rejection_reason='legacy-reason' WHERE id=?",
            (due["id"],),
        )
    legacy.commit()
    legacy.close()

    upgraded = OutreachLedger(path)
    columns = {row["name"] for row in upgraded._connect().execute(
        "PRAGMA table_info(outreach_followups)"
    )}
    assert {
        "draft_id", "rejection_reason", "claimed_at", "claimed_by",
        "claim_expires_at",
    } <= columns
    row = _lease_row(upgraded, due["id"])
    expected_legacy_fields = (
        ("", "") if legacy_schema == "deployed_v46"
        else ("legacy-draft", "legacy-reason")
    )
    assert row[:3] == ("failed", *expected_legacy_fields)
    with upgraded._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM outreach_followups").fetchone()[0] == 1
    OutreachLedger(path)
    assert _lease_row(upgraded, due["id"])[:3] == ("failed", *expected_legacy_fields)
