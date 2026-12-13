"""Tests for state management (SQLite operations)."""

import hashlib
import json
import os
import sqlite3
import tempfile

import pytest
import pytest_asyncio

from rflow.models.company import Company
from rflow.models.prospect import Prospect
from rflow.state import MIGRATIONS, StateManager

KNOWLEDGE_MIGRATION_VERSION = next(
    version for version, migration in enumerate(MIGRATIONS, start=1)
    if "ALTER TABLE knowledge_entries ADD COLUMN source_ref" in migration
)


def _create_db_at_version(db_path: str, version: int) -> None:
    """Create a database with schema at a specific version."""
    import sqlite3
    conn = sqlite3.connect(db_path)
    for i in range(version):
        conn.executescript(MIGRATIONS[i])
    conn.execute(f"PRAGMA user_version = {version}")
    conn.commit()
    conn.close()


def test_blank_rflow_env_is_not_explicit_production(tmp_path, monkeypatch):
    monkeypatch.setenv("RFLOW_ENV", "")
    db_path = str(tmp_path / "state.db")

    manager = StateManager(db_path)
    assert manager.environment == "production"
    assert manager.db_path == db_path

    monkeypatch.setenv("RFLOW_ENV", "production")
    with pytest.raises(RuntimeError, match="configured PostgreSQL backend"):
        StateManager(db_path)


@pytest.mark.asyncio
async def test_internal_test_permits_are_unavailable_in_production(tmp_path):
    state = StateManager(str(tmp_path / "production.db"))
    assert state.environment == "production"

    permit_args = {
        "original_message_id": "message",
        "to_email": "operator@example.test",
        "sender_identity": "sender@example.test",
        "subject_fingerprint": "subject",
        "body_fingerprint": "body",
        "combined_fingerprint": "combined",
        "expires_at": "2030-01-01T00:00:00+00:00",
        "audit_correlation_id": "audit",
    }
    with pytest.raises(ValueError, match="restricted to test environment"):
        await state.create_internal_test_permit(**permit_args)
    with pytest.raises(ValueError, match="restricted to test environment"):
        await state.approve_internal_test_permit("permit", authorized_by="operator")
    with pytest.raises(ValueError, match="restricted to test environment"):
        await state.consume_internal_test_permit(
            "permit", consumed_by="operator", smtp_result="sent",
        )


@pytest_asyncio.fixture
async def state():
    """Create a StateManager with a temp database."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        sm = StateManager(db_path)
        await sm.init_db()
        yield sm


@pytest.mark.asyncio
async def test_get_outbox_without_filters_returns_empty_list(state):
    assert await state.get_outbox() == []


@pytest.mark.asyncio
async def test_add_and_get_company(state):
    company = Company(name="Acme", domain="acme.com", industry="SaaS")
    company_id = await state.add_company(company)
    assert company_id

    fetched = await state.get_company_by_domain("acme.com")
    assert fetched is not None
    assert fetched.name == "Acme"


@pytest.mark.asyncio
async def test_company_exists(state):
    company = Company(name="Acme", domain="acme.com")
    await state.add_company(company)
    assert await state.company_exists("acme.com")
    assert not await state.company_exists("notreal.com")


@pytest.mark.asyncio
async def test_add_and_get_prospect(state):
    p = Prospect(
        first_name="Jane", last_name="Doe", email="jane@acme.com",
        title="VP Sales", status="new",
    )
    prospect_id = await state.add_prospect(p)
    assert prospect_id

    assert await state.prospect_exists(email="jane@acme.com")
    assert not await state.prospect_exists(email="nobody@acme.com")


@pytest.mark.asyncio
async def test_get_prospect_by_email(state):
    p = Prospect(
        first_name="Jane", last_name="Doe", email="jane@acme.com",
        title="VP Sales",
    )
    await state.add_prospect(p)

    found = await state.get_prospect_by_email("jane@acme.com")
    assert found is not None
    assert found.first_name == "Jane"

    not_found = await state.get_prospect_by_email("nobody@acme.com")
    assert not_found is None


@pytest.mark.asyncio
async def test_prospect_status_update(state):
    p = Prospect(first_name="Jane", last_name="Doe", email="jane@acme.com", title="VP")
    pid = await state.add_prospect(p)
    await state.update_prospect_status(pid, "contacted")

    prospects = await state.get_prospects_by_status("contacted")
    assert len(prospects) == 1
    assert prospects[0].status == "contacted"


@pytest.mark.asyncio
async def test_usage_tracking(state):
    """Usage increment should use UPSERT, not insert duplicate rows."""
    await state.increment_usage()
    await state.increment_usage()
    await state.increment_usage()

    count = await state.get_usage_today()
    assert count == 3


@pytest.mark.asyncio
async def test_company_fit_snapshots_are_audited_and_deduplicated(state):
    explanation = {
        "priority": "qualified",
        "dimensions": {"company_suitability": {
            "status": "verified_match", "evidence_ids": ["fact-1"],
        }},
    }
    assert await state.record_company_fit_score("company-1", explanation)
    assert not await state.record_company_fit_score("company-1", explanation)
    changed = {**explanation, "priority": "engaged"}
    assert await state.record_company_fit_score("company-1", changed)
    async with state._connect() as db:
        rows = await (await db.execute(
            "SELECT details_json FROM actions WHERE action_type='company_fit_scored'"
        )).fetchall()
    assert len(rows) == 2
    assert "engaged" in {
        json.loads(row[0])["explanation"]["priority"] for row in rows
    }


@pytest.mark.asyncio
async def test_operational_usage_records_research_and_email_activity(state):
    profile_run = await state.start_run("profile", provider="http", params={"companies": 1})
    await state.record_run_usage(profile_run, {"http_requests": 4})
    await state.finish_run(profile_run, status="completed", records=2)
    discovery_run = await state.start_run("discover", provider="test", params={"queries": 5})
    await state.record_run_usage(discovery_run, {"provider_queries": 3})
    await state.finish_run(
        discovery_run, status="completed", records=1, cost_usd=0.125,
    )
    prospect_id = await state.add_prospect(Prospect(
        first_name="Alex", email="alex@example.test", status="new",
    ))
    await state.add_outbox_item(
        prospect_id=prospect_id, to_email="alex@example.test",
        subject="Synthetic", body="A test message", send_at="2026-01-01T00:00:00",
        status="pending_review",
    )

    usage = await state.operational_usage()
    assert usage["research"]["discovery_provider_queries"] == 3
    assert usage["research"]["profile_http_requests"] == 4
    assert usage["research"]["recorded_discovery_cost_usd"] == 0.125
    assert usage["email_operations"] == [
        {"kind": "sequence", "status": "pending_review", "count": 1},
    ]
    assert usage["email_provider_cost_usd"] is None


@pytest.mark.asyncio
async def test_reply_deduplication(state):
    assert not await state.is_reply_processed("reply-123")
    await state.mark_reply_processed("reply-123")
    assert await state.is_reply_processed("reply-123")
    # Marking again should not error
    await state.mark_reply_processed("reply-123")


@pytest.mark.asyncio
async def test_inbox_recipient_migration_preserves_existing_messages(tmp_path):
    db_path = str(tmp_path / "inbox-migration.db")
    
    # Create DB at version just before the recipient migration
    recipient_migration = next(
        index for index, migration in enumerate(MIGRATIONS, start=1)
        if "ALTER TABLE inbox_messages ADD COLUMN to_email" in migration
    )
    _create_db_at_version(db_path, recipient_migration - 1)
    
    manager = StateManager(db_path)
    # Add test data at old version (only columns that exist at v23)
    import aiosqlite
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """INSERT INTO inbox_messages
               (id, mailbox_id, provider_id, from_email, subject, body, folder, headers_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ("old-id", "mailbox", "old-message", "sender@example.test", "Before upgrade", "Existing message body", "INBOX", "{}")
        )
        await db.commit()
    
    # Now run migration
    await manager.init_db()
    
    old_message = await manager.get_inbox_message("old-id")
    assert old_message["subject"] == "Before upgrade"
    assert old_message["body"] == "Existing message body"
    assert old_message["to_email"] == ""

    new_id, inserted = await manager.store_inbox_message({
        "mailbox_id": "mailbox", "provider_id": "new-message",
        "from_email": "sender@example.test", "to_email": "team@example.test",
        "subject": "After upgrade", "body": "New message body",
    })
    assert inserted
    assert (await manager.get_inbox_message(new_id))["to_email"] == "team@example.test"


@pytest.mark.asyncio
async def test_knowledge_provenance_migration_unapproves_untraceable_legacy_entries(tmp_path):
    db_path = str(tmp_path / "knowledge-migration.db")
    _create_db_at_version(db_path, KNOWLEDGE_MIGRATION_VERSION - 1)
    
    manager = StateManager(db_path)
    # Add legacy data
    import aiosqlite
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """INSERT INTO knowledge_entries
               (id,title,category,content,approved)
               VALUES ('legacy','Legacy fact','general','Untraceable content',1)"""
        )
        await db.commit()
    
    await manager.init_db()
    legacy = (await manager.list_knowledge_entries())[0]
    assert legacy["approved"] == 0
    assert legacy["review_status"] == "pending"
    assert legacy["verification_status"] == "unverified"
    assert legacy["source_ref"] == ""


@pytest.mark.asyncio
async def test_knowledge_migration_rolls_back_interruption_and_retries_idempotently(tmp_path):
    db_path = str(tmp_path / "knowledge-migration-interrupted.db")
    _create_db_at_version(db_path, KNOWLEDGE_MIGRATION_VERSION - 1)
    
    manager = StateManager(db_path)
    # Add legacy data
    import aiosqlite
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """INSERT INTO knowledge_entries
               (id,title,category,content,approved)
               VALUES ('legacy','Legacy fact','general','Untraceable content',1)"""
        )
        # Inject a trigger that will fail the migration
        await db.execute(
            """CREATE TRIGGER inject_v28_failure BEFORE UPDATE ON knowledge_entries
               BEGIN SELECT RAISE(ABORT, 'injected v28 interruption'); END"""
        )
        await db.commit()

    with pytest.raises(sqlite3.IntegrityError, match="injected v28 interruption"):
        await manager.init_db()

    with sqlite3.connect(db_path) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        columns = {row[1] for row in db.execute("PRAGMA table_info(knowledge_entries)")}
        legacy = db.execute(
            "SELECT approved FROM knowledge_entries WHERE id='legacy'"
        ).fetchone()
        assert version == KNOWLEDGE_MIGRATION_VERSION - 1
        assert not {
            "source_ref", "source_path", "source_section", "source_sha256",
            "ingested_at", "verification_status", "review_status", "reviewed_at",
            "reviewed_by",
        } & columns
        assert legacy == (1,)
        db.execute("DROP TRIGGER inject_v28_failure")

    await manager.init_db()
    await manager.init_db()  # second call should be idempotent
    legacy = (await manager.list_knowledge_entries())[0]
    assert legacy["approved"] == 0
    assert legacy["review_status"] == "pending"
    assert legacy["verification_status"] == "unverified"
    assert legacy["source_ref"] == ""
    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.asyncio
async def test_later_migration_failure_rolls_back_the_entire_upgrade(tmp_path):
    db_path = str(tmp_path / "later-migration-interrupted.db")
    _create_db_at_version(db_path, 27)
    
    manager = StateManager(db_path)
    # Add legacy data and create the telephony table that v28 expects
    import aiosqlite
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """INSERT INTO knowledge_entries
               (id,title,category,content,approved)
               VALUES ('legacy','Legacy fact','general','Untraceable content',1)"""
        )
        # v28 migration creates telephony_call_events, but we'll create a dummy one
        # to simulate a partial migration state
        await db.execute(
            "CREATE TABLE telephony_call_events (source TEXT, event_id TEXT)"
        )
        await db.commit()

    with pytest.raises(sqlite3.OperationalError, match="no such column"):
        await manager.init_db()

    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 27
        columns = {row[1] for row in db.execute(
            "PRAGMA table_info(knowledge_entries)"
        )}
        assert not {
            "source_ref", "source_path", "source_section", "source_sha256",
            "ingested_at", "verification_status", "review_status", "reviewed_at",
            "reviewed_by",
        } & columns
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name='idx_knowledge_entries_review'"
        ).fetchone() is None
        db.execute("DROP TABLE telephony_call_events")

    await manager.init_db()
    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.asyncio
async def test_company_dedup_migration_refuses_to_delete_referenced_parent(tmp_path):
    db_path = str(tmp_path / "duplicate-company-parent.db")
    _create_db_at_version(db_path, 1)
    with sqlite3.connect(db_path) as db:
        db.executemany(
            "INSERT INTO companies(id,name,domain) VALUES (?,?,?)",
            [
                ("company-a", "Example A", "duplicate.example"),
                ("company-b", "Example B", "duplicate.example"),
            ],
        )
        db.execute(
            "INSERT INTO prospects(id,company_id,email) VALUES (?,?,?)",
            ("prospect-a", "company-b", "person@example.test"),
        )

    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
        await StateManager(db_path).init_db()

    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM prospects").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.asyncio
async def test_v30_review_history_snapshots_existing_approval_and_survives_delete(tmp_path):
    db_path = str(tmp_path / "knowledge-review-history.db")
    _create_db_at_version(db_path, 29)
    
    manager = StateManager(db_path)
    # Add legacy approved knowledge entry
    import aiosqlite
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """INSERT INTO knowledge_entries
               (id, title, category, content, approved, reviewed_by, reviewed_at, review_status, verification_status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("entry1", "Fictional service", "products_services",
             "A fictional service description.", 1, "Reviewer Example",
             "2024-01-01T00:00:00Z", "approved", "operator_verified")
        )
        await db.commit()
    
    await manager.init_db()
    original = (await manager.list_knowledge_review_history())[0]
    assert original["decision"] == "legacy_snapshot"
    assert original["reviewed_by"] == "Reviewer Example"
    assert original["content"] == "A fictional service description."
    assert original["content_sha256"] == hashlib.sha256(
        b"A fictional service description."
    ).hexdigest()
    assert "older decision history was not available" in original["note"]

    # Second init_db() should be idempotent and not create duplicate snapshots
    await manager.init_db()
    after_second = await manager.list_knowledge_review_history()
    assert len(after_second) == 1
    assert after_second[0]["entry_id"] == "entry1"
    assert after_second[0]["decision"] == "legacy_snapshot"

    assert await manager.delete_knowledge_entry("entry1")
    retained = await manager.list_knowledge_review_history()
    assert len(retained) == 1
    assert retained[0]["entry_id"] == "entry1"


@pytest.mark.asyncio
async def test_inbox_preserves_distinct_uids_with_duplicate_message_id(state):
    first_id, inserted = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "provider-first",
        "from_email": "sender@example.test", "message_id": "<stable@example.test>",
        "folder": "INBOX", "uidvalidity": "9", "uid": "101",
        "headers": {"References": "<older@example.test> <sent@example.test>"},
    })
    second_id, second_inserted = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "provider-second",
        "from_email": "sender@example.test", "message_id": "<stable@example.test>",
        "folder": "INBOX", "uidvalidity": "9", "uid": "102",
    })
    duplicate_id, duplicate_inserted = await state.store_inbox_message({
        "mailbox_id": "mailbox-1", "provider_id": "provider-third",
        "from_email": "sender@example.test", "message_id": "<another@example.test>",
        "folder": "INBOX", "uidvalidity": "9", "uid": "102",
    })

    assert inserted and second_inserted and not duplicate_inserted
    assert second_id != first_id
    assert duplicate_id == second_id
    assert (await state.get_inbox_message(first_id))["headers"]["references"] == (
        "<older@example.test> <sent@example.test>"
    )


@pytest.mark.asyncio
async def test_current_company_outreach_blocks_an_alternate_contact_but_not_shared_domains(state):
    company_id = await state.add_company(
        Company(name="Fictional Workshop", domain="workshop.example.test")
    )
    async with state._connect() as db:
        await db.execute(
            """INSERT INTO messages
               (id,company_id,direction,to_email,delivery_state,body)
               VALUES ('sent-company-message',?,'outbound','owner@workshop.example.test',
                       'sent','A fictional message')""",
            (company_id,),
        )
        await db.commit()
        blocker = await state._prior_outreach_blocker(
            db, email="sales@workshop.example.test", company_id=company_id,
            contact_id="different-contact", company_name="Fictional Workshop",
            domain="workshop.example.test",
        )
    assert blocker == "prior_outreach_found"

    unrelated_id = await state.add_company(
        Company(name="Unrelated Fictional Service", domain="gmail.com")
    )
    async with state._connect() as db:
        blocker = await state._prior_outreach_blocker(
            db, email="contact@example.invalid", company_id=unrelated_id,
            contact_id="", company_name="Unrelated Fictional Service",
            domain="gmail.com",
        )
    assert blocker is None


@pytest.mark.asyncio
async def test_inbound_reference_matching_requires_exact_sender_and_sent_message(state):
    prospect_id = await state.add_prospect(Prospect(
        first_name="Fictional", last_name="Contact", email="person@example.test",
    ))
    item_id = await state.add_outbox_item(
        prospect_id=prospect_id, to_email="person@example.test", subject="Question",
        body="A fictional message.", send_at="2026-01-01T00:00:00",
        status="pending_review", conversation_id="conversation-a", campaign_id="campaign-a",
        kind="reply", mailbox_id="mailbox-1",
    )
    await state.update_outbox_item(
        item_id, status="sent", message_id="<sent@example.test>",
        thread_ref="provider-thread",
    )

    matched = await state.find_outbox_for_inbound(
        "person@example.test", mailbox_id="mailbox-1",
        references="<older@example.test> <sent@example.test>",
    )
    assert matched["id"] == item_id
    assert await state.find_outbox_for_inbound(
        "other@example.test", mailbox_id="mailbox-1",
        in_reply_to="<sent@example.test>",
    ) is None
    assert await state.find_outbox_for_inbound(
        "person@example.test", mailbox_id="other-mailbox",
        in_reply_to="<sent@example.test>",
    ) is None
    assert await state.find_outbox_for_inbound(
        "person@example.test", mailbox_id="mailbox-1",
        thread_ref="unknown-thread",
    ) is None


@pytest.mark.asyncio
async def test_contacts_for_company(state):
    company = Company(name="Acme", domain="acme.com")
    cid = await state.add_company(company)

    p1 = Prospect(first_name="Jane", last_name="Doe", email="jane@acme.com", title="VP", company_id=cid)
    p2 = Prospect(first_name="John", last_name="Doe", email="john@acme.com", title="Dir", company_id=cid)
    await state.add_prospect(p1)
    await state.add_prospect(p2)

    contacts = await state.get_contacts_for_company(cid)
    assert len(contacts) == 2
