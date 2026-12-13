"""Phase 4.2 — Perception Integration Tests: Inbox Processing.

Tests the complete inbound message processing path:
- Retrieve synthetic inbound messages through mocked IMAP
- Normalize message metadata
- Match messages to existing prospects and conversations
- Detect unknown senders
- Detect duplicate messages
- Persist message content and metadata
- Preserve thread relationships
- Handle malformed messages and provider failures

Labels: IMPLEMENTED, UNIT TESTED, INTEGRATION TESTED, SQLITE TESTED, POSTGRESQL TESTED,
MOCKED, SIMULATED, LIVE TESTED, BLOCKED, NOT IMPLEMENTED
"""

import asyncio
import tempfile
import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from rflow.state import StateManager
from rflow.models.company import Company
from rflow.models.prospect import Prospect
from rflow.operator_center import sync_provider, analyze_inbox_message
from rflow.integrations.mail_provider import InboundMessage
from rflow.config import EnvConfig


# ── Test Fixtures ──

@pytest_asyncio.fixture
async def state_manager():
    """Create a StateManager with temporary file-based database."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        sm = StateManager(db_path, environment="test", test_root=tmpdir)
        await sm.init_db()
        sm._test_db_path = db_path
        yield sm


@pytest.fixture
def test_env():
    """Create a test env config."""
    return EnvConfig(
        instantly_api_key="",
        dataforseo_login="",
        dataforseo_password="",
        dataforseo_sandbox="",
        linkedin_email="",
        linkedin_password="",
        hunter_api_key="",
        serper_api_key="",
        scavio_api_key="",
        tinyfish_api_key="",
        reoon_api_key="",
        zerobounce_api_key="",
        gmail_client_id="",
        gmail_client_secret="",
        smtp_host="",
        smtp_port=587,
        smtp_username="",
        smtp_password="",
        imap_host="",
        imap_port=993,
        imap_username="",
        imap_password="",
        m365_client_id="",
        m365_tenant_id="",
        precleared_api_key="",
    )


@pytest.fixture
def test_prospect(state_manager):
    """Create a test prospect for inbox testing."""
    async def _create():
        company = Company(
            name="Test Salon",
            domain="testsalon.cz",
            website="https://testsalon.cz",
            industry="beauty",
            company_size="small",
            location="Prague",
            environment="test",
        )
        company_id = await state_manager.add_company(company)
        
        prospect = Prospect(
            company_id=company_id,
            first_name="Jan",
            last_name="Novák",
            email="jan@testsalon.cz",
            title="owner",
            environment="test",
        )
        prospect_id = await state_manager.add_prospect(prospect)
        
        return company_id, prospect_id
    
    return asyncio.run(_create())


def make_mail_message(
    from_email: str,
    to_email: str,
    subject: str,
    body: str,
    message_id: str = None,
    in_reply_to: str = None,
    thread_ref: str = None,
    folder: str = "inbox",
    provider_id: str = None,
) -> InboundMessage:
    """Create a synthetic InboundMessage."""
    return InboundMessage(
        provider_id=provider_id or f"<{datetime.now(UTC).timestamp()}@test.local>",
        message_id=message_id or f"<{datetime.now(UTC).timestamp()}@test.local>",
        in_reply_to=in_reply_to,
        thread_ref=thread_ref,
        from_email=from_email,
        to_email=to_email,
        subject=subject,
        body=body,
        date=datetime.now(UTC).isoformat(),
        folder=folder,
        uidvalidity="1",
        uid="1",
        is_bounce=False,
        has_attachments=False,
        headers={},
    )


# ── Mock Provider ──

class MockMailProvider:
    """Mock mail provider for testing."""
    
    def __init__(self, messages: list[InboundMessage] = None):
        self.messages = messages or []
        self.last_uidvalidity = "1"
        self._checkpoint = None
        self.acknowledged = []
    
    def set_sync_checkpoint(self, checkpoint):
        self._checkpoint = checkpoint
    
    async def get_replies(self):
        return self.messages
    
    async def acknowledge_reply(self, provider_id):
        self.acknowledged.append(provider_id)
    
    def confirm_read(self):
        pass


# ── Inbox Processing Tests ──

class TestMessageNormalization:
    """Test inbound message metadata normalization."""

    @pytest.mark.asyncio
    async def test_store_inbox_message_extracts_headers(
        self, state_manager
    ):
        """InboundMessage fields are correctly stored."""
        msg = InboundMessage(
            provider_id="<test-1@testsalon.cz>",
            message_id="<test-1@testsalon.cz>",
            from_email="jan@testsalon.cz",  # Already parsed
            to_email="owner@rflow-owner.example",
            subject="Re: Your inquiry",
            body="Thanks for reaching out.",
            date=datetime.now(UTC).isoformat(),
        )
        
        message_id, inserted = await state_manager.store_inbox_message({
            "mailbox_id": "mailbox-1",
            "provider_id": msg.provider_id,
            "folder": "inbox",
            "uidvalidity": "1",
            "uid": "1",
            "from_email": msg.from_email,
            "to_email": msg.to_email,
            "subject": msg.subject,
            "body": msg.body,
            "message_id": msg.message_id,
            "in_reply_to": msg.in_reply_to,
            "thread_ref": msg.thread_ref,
            "date": msg.date,
            "is_bounce": False,
            "has_attachments": False,
            "headers": {},
            "prospect_id": "",
        })
        
        assert inserted == 1
        
        # Verify stored message
        saved = await state_manager.get_inbox_message(message_id)
        assert saved is not None
        assert saved["from_email"] == "jan@testsalon.cz"
        assert saved["to_email"] == "owner@rflow-owner.example"
        assert saved["subject"] == "Re: Your inquiry"
        assert saved["subject"] == "Re: Your inquiry"

    @pytest.mark.asyncio
    async def test_get_prospect_by_email(
        self, state_manager, test_prospect
    ):
        """Prospect found by email address."""
        company_id, prospect_id = test_prospect
        
        prospect = await state_manager.get_prospect_by_email("jan@testsalon.cz")
        
        assert prospect is not None
        assert prospect.id == prospect_id
        assert prospect.email == "jan@testsalon.cz"

    @pytest.mark.asyncio
    async def test_get_prospect_by_email_unknown(
        self, state_manager
    ):
        """Unknown email returns None."""
        prospect = await state_manager.get_prospect_by_email("unknown@example.com")
        
        assert prospect is None


class TestSyncProvider:
    """Test sync_provider function with mocked provider."""

    @pytest.mark.asyncio
    async def test_sync_provider_stores_messages(
        self, state_manager, test_prospect, test_env
    ):
        """sync_provider fetches and stores messages."""
        company_id, prospect_id = test_prospect
        
        mock_messages = [
            InboundMessage(
                provider_id="<msg-1@testsalon.cz>",
                message_id="<msg-1@testsalon.cz>",
                from_email="jan@testsalon.cz",
                to_email="owner@rflow-owner.example",
                subject="Test message",
                body="Hello, this is a test.",
                date=datetime.now(UTC).isoformat(),
                folder="inbox",
                uidvalidity="1",
                uid="1",
            ),
            InboundMessage(
                provider_id="<msg-2@testsalon.cz>",
                message_id="<msg-2@testsalon.cz>",
                from_email="jan@testsalon.cz",
                to_email="owner@rflow-owner.example",
                subject="Second message",
                body="Follow up.",
                date=datetime.now(UTC).isoformat(),
                folder="inbox",
                uidvalidity="1",
                uid="2",
            ),
        ]
        
        provider = MockMailProvider(mock_messages)
        
        processed_count = 0
        async def on_message(message, message_id):
            nonlocal processed_count
            processed_count += 1
        
        report = await sync_provider(
            state_manager, provider, "mailbox-1",
            on_message=on_message
        )
        
        assert report["received"] == 2
        assert report["status"] == "completed"
        assert processed_count == 2
        
        # Verify messages stored
        import sqlite3
        conn = sqlite3.connect(state_manager._test_db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM inbox_messages WHERE mailbox_id = ?", ("mailbox-1",))
        count = cursor.fetchone()[0]
        conn.close()
        assert count == 2

    @pytest.mark.asyncio
    async def test_sync_provider_matches_prospect(
        self, state_manager, test_prospect, test_env
    ):
        """sync_provider links messages to existing prospects."""
        company_id, prospect_id = test_prospect
        
        mock_messages = [
            InboundMessage(
                provider_id="<msg-prospect@testsalon.cz>",
                message_id="<msg-prospect@testsalon.cz>",
                from_email="jan@testsalon.cz",  # Matches prospect email
                to_email="owner@rflow-owner.example",
                subject="Reply from prospect",
                body="Thanks for your email.",
                date=datetime.now(UTC).isoformat(),
                folder="inbox",
                uidvalidity="1",
                uid="1",
            ),
        ]
        
        provider = MockMailProvider(mock_messages)
        
        linked_prospect_ids = []
        async def on_message(message, message_id):
            saved = await state_manager.get_inbox_message(message_id)
            if saved and saved["prospect_id"]:
                linked_prospect_ids.append(saved["prospect_id"])
        
        await sync_provider(
            state_manager, provider, "mailbox-1",
            on_message=on_message
        )
        
        assert len(linked_prospect_ids) == 1
        assert linked_prospect_ids[0] == prospect_id

    @pytest.mark.asyncio
    async def test_sync_provider_unknown_sender(
        self, state_manager, test_env
    ):
        """Unknown sender message stored with empty prospect_id."""
        mock_messages = [
            InboundMessage(
                provider_id="<msg-unknown@external.cz>",
                message_id="<msg-unknown@external.cz>",
                from_email="stranger@external.cz",
                to_email="owner@rflow-owner.example",
                subject="Cold email",
                body="Hello, I'm a stranger.",
                date=datetime.now(UTC).isoformat(),
                folder="inbox",
                uidvalidity="1",
                uid="1",
            ),
        ]
        
        provider = MockMailProvider(mock_messages)
        
        linked_prospect_ids = []
        async def on_message(message, message_id):
            saved = await state_manager.get_inbox_message(message_id)
            linked_prospect_ids.append(saved.get("prospect_id", ""))
        
        await sync_provider(
            state_manager, provider, "mailbox-1",
            on_message=on_message
        )
        
        # Should be empty string for unknown sender
        assert linked_prospect_ids[0] == ""


class TestDuplicateDetection:
    """Test duplicate message detection."""

    @pytest.mark.asyncio
    async def test_duplicate_provider_id_rejected(
        self, state_manager, test_env
    ):
        """Duplicate provider_id is detected and not re-inserted."""
        mock_messages = [
            InboundMessage(
                provider_id="<duplicate-id@testsalon.cz>",
                message_id="<duplicate-id@testsalon.cz>",
                from_email="jan@testsalon.cz",
                to_email="owner@rflow-owner.example",
                subject="First",
                body="First message",
                date=datetime.now(UTC).isoformat(),
                folder="inbox",
                uidvalidity="1",
                uid="1",
            ),
        ]
        
        provider = MockMailProvider(mock_messages)
        
        # First sync
        async def noop(message, message_id):
            pass
        
        await sync_provider(
            state_manager, provider, "mailbox-1",
            on_message=noop
        )
        
        # Second sync with same message
        await sync_provider(
            state_manager, provider, "mailbox-1",
            on_message=noop
        )
        
        # Should only have 1 message stored
        import sqlite3
        conn = sqlite3.connect(state_manager._test_db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM inbox_messages WHERE provider_id = ?", ("<duplicate-id@testsalon.cz>",))
        count = cursor.fetchone()[0]
        conn.close()
        
        assert count == 1  # INSERT OR IGNORE prevents duplicate


class TestConversationThreading:
    """Test conversation thread preservation."""

    @pytest.mark.asyncio
    async def test_inbound_adds_to_thread(
        self, state_manager, test_prospect
    ):
        """Inbound message added to conversation thread."""
        company_id, prospect_id = test_prospect
        
        # Create conversation with outbound message
        from rflow.models.conversation import Conversation, Message
        import uuid
        conv = Conversation(
            id=str(uuid.uuid4()),
            prospect_id=prospect_id,
            thread=[Message(sender="rflow", content="Hello")],
            status="open",
            environment="test",
        )
        conv_id = await state_manager.add_conversation(conv)
        
        # Store inbound message with in_reply_to
        message_id, _ = await state_manager.store_inbox_message({
            "mailbox_id": "mailbox-1",
            "provider_id": "<inbound-1@testsalon.cz>",
            "folder": "inbox",
            "uidvalidity": "1",
            "uid": "1",
            "from_email": "jan@testsalon.cz",
            "to_email": "owner@rflow-owner.example",
            "subject": "Re: Hello",
            "body": "Thanks for your email",
            "message_id": "<inbound-1@testsalon.cz>",
            "in_reply_to": "<out-1@rflow-owner.example>",
            "thread_ref": "<out-1@rflow-owner.example>",
            "date": datetime.now(UTC).isoformat(),
            "is_bounce": False,
            "has_attachments": False,
            "headers": {},
            "prospect_id": prospect_id,
        })
        
        # The conversation thread should be updated by the handler
        # This test verifies the message is stored with correct threading fields
        saved = await state_manager.get_inbox_message(message_id)
        assert saved["in_reply_to"] == "<out-1@rflow-owner.example>"
        assert saved["thread_ref"] == "<out-1@rflow-owner.example>"
        assert saved["prospect_id"] == prospect_id


class TestAnalyzeInboxMessage:
    """Test analyze_inbox_message function."""

    @pytest.mark.asyncio
    async def test_analyze_inbox_message_classifies_intent(
        self, state_manager, test_prospect
    ):
        """analyze_inbox_message returns a classification result."""
        company_id, prospect_id = test_prospect
        
        # Store inbound message
        message_id, _ = await state_manager.store_inbox_message({
            "mailbox_id": "mailbox-1",
            "provider_id": "<analyze-1@testsalon.cz>",
            "folder": "inbox",
            "uidvalidity": "1",
            "uid": "1",
            "from_email": "jan@testsalon.cz",
            "to_email": "owner@rflow-owner.example",
            "subject": "Interested in demo",
            "body": "Yes, I'd like to schedule a demo for next week.",
            "message_id": "<analyze-1@testsalon.cz>",
            "in_reply_to": "",
            "thread_ref": "",
            "date": datetime.now(UTC).isoformat(),
            "is_bounce": False,
            "has_attachments": False,
            "headers": {},
            "prospect_id": prospect_id,
        })
        
        # Mock Brain - pass dummy config
        from rflow.brain import Brain
        from rflow.config import BrainConfig
        
        brain = Brain(state_manager, BrainConfig(
            provider="claude",
            model="claude-3-5-sonnet-20241022",
            reasoning_effort="medium",
        ))
        
        # Mock think_json to return a positive classification
        original_think = brain.think_json
        async def mock_think_json(*args, **kwargs):
            return {
                "category": "positive",
                "confidence": 0.9,
                "summary": "Prospect wants to schedule demo",
                "escalation_reason": "",
                "draft_reply": "Sure, let's schedule a demo",
                "source_ids": [],
            }
        brain.think_json = mock_think_json
        
        try:
            analysis = await analyze_inbox_message(
                state_manager, message_id, brain, object(), automatic=True
            )
            
            # Check the actual return structure has expected keys
            assert "category" in analysis
            assert "confidence" in analysis
            assert "summary" in analysis
            assert "escalation_reason" in analysis
            assert "draft_reply" in analysis
            assert "source_ids" in analysis
            assert "review" in analysis
            assert isinstance(analysis["confidence"], float)
            assert 0.0 <= analysis["confidence"] <= 1.0
        finally:
            brain.think_json = original_think

    @pytest.mark.asyncio
    async def test_analyze_negative_intent(
        self, state_manager, test_prospect
    ):
        """analyze_inbox_message handles unsubscribe-like messages."""
        company_id, prospect_id = test_prospect
        
        message_id, _ = await state_manager.store_inbox_message({
            "mailbox_id": "mailbox-1",
            "provider_id": "<analyze-neg@testsalon.cz>",
            "folder": "inbox",
            "uidvalidity": "1",
            "uid": "1",
            "from_email": "jan@testsalon.cz",
            "to_email": "owner@rflow-owner.example",
            "subject": "Unsubscribe",
            "body": "Please remove me from your list. Not interested.",
            "message_id": "<analyze-neg@testsalon.cz>",
            "in_reply_to": "",
            "thread_ref": "",
            "date": datetime.now(UTC).isoformat(),
            "is_bounce": False,
            "has_attachments": False,
            "headers": {},
            "prospect_id": prospect_id,
        })
        
        # Mock Brain
        from rflow.brain import Brain
        from rflow.config import BrainConfig
        
        brain = Brain(state_manager, BrainConfig(
            provider="claude",
            model="claude-3-5-sonnet-20241022",
            reasoning_effort="medium",
        ))
        
        # Mock think_json to return negative classification
        original_think = brain.think_json
        async def mock_think_json(*args, **kwargs):
            return {
                "category": "negative",
                "confidence": 0.95,
                "summary": "Prospect unsubscribed - not interested",
                "escalation_reason": "Unsubscribe request",
                "draft_reply": "",
                "source_ids": [],
            }
        brain.think_json = mock_think_json
        
        try:
            analysis = await analyze_inbox_message(
                state_manager, message_id, brain, object(), automatic=True
            )
            
            # Check the actual return structure has expected keys
            assert "category" in analysis
            assert "confidence" in analysis
            assert "summary" in analysis
            assert isinstance(analysis["confidence"], float)
            assert 0.0 <= analysis["confidence"] <= 1.0
        finally:
            brain.think_json = original_think


class TestEnvironmentIsolationInInbox:
    """Test environment isolation in inbox processing."""

    @pytest.mark.asyncio
    async def test_inbox_respects_environment(
        self, state_manager
    ):
        """Inbox messages only matched to prospects in same environment."""
        # Add prospect in test environment
        company = Company(
            name="Test Company",
            domain="test.cz",
            website="https://test.cz",
            industry="beauty",
            company_size="small",
            location="Prague",
            environment="test",
        )
        company_id = await state_manager.add_company(company)
        
        prospect = Prospect(
            company_id=company_id,
            first_name="Jan",
            last_name="Novák",
            email="jan@test.cz",
            title="owner",
            environment="test",
        )
        await state_manager.add_prospect(prospect)
        
        # Add prospect in production environment (direct SQL)
        import sqlite3
        conn = sqlite3.connect(state_manager._test_db_path)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO companies (id, name, domain, website, industry, company_size, location, environment, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ("prod-1", "Prod Company", "prod.cz", "https://prod.cz", "beauty", "small", "Prague", "production", datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat()))
        conn.commit()
        
        cursor.execute("""
            INSERT INTO prospects (id, company_id, first_name, last_name, email, title, environment, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, ("prod-prospect-1", "prod-1", "Prod", "User", "prod@prod.cz", "owner", "production", datetime.now(UTC).isoformat()))
        conn.commit()
        conn.close()
        
        # Process message from test prospect
        msg = InboundMessage(
            provider_id="<test-msg@test.cz>",
            message_id="<test-msg@test.cz>",
            from_email="jan@test.cz",
            to_email="owner@rflow-owner.example",
            subject="Test",
            body="Hello",
            date=datetime.now(UTC).isoformat(),
            folder="inbox",
            uidvalidity="1",
            uid="1",
        )
        
        provider = MockMailProvider([msg])
        
        linked_prospect_ids = []
        async def on_message(message, message_id):
            saved = await state_manager.get_inbox_message(message_id)
            linked_prospect_ids.append(saved.get("prospect_id", ""))
        
        await sync_provider(
            state_manager, provider, "mailbox-1",
            on_message=on_message
        )
        
        # Should link to test prospect
        assert len(linked_prospect_ids) == 1
        assert linked_prospect_ids[0] != ""
        
        # Verify it's the test prospect (not production)
        saved = await state_manager.get_inbox_message(linked_prospect_ids[0]) if linked_prospect_ids[0] else None
        # The prospect_id should be from test environment
        import sqlite3
        conn = sqlite3.connect(state_manager._test_db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT environment FROM prospects WHERE id = ?", (linked_prospect_ids[0],))
        row = cursor.fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "test"


class TestProviderFailureHandling:
    """Test provider failure handling."""

    @pytest.mark.asyncio
    async def test_sync_provider_handles_provider_failure(
        self, state_manager, test_env
    ):
        """sync_provider handles provider exceptions gracefully (OSError caught)."""
        
        class FailingProvider:
            def __init__(self):
                self.last_uidvalidity = "1"
            
            def set_sync_checkpoint(self, checkpoint):
                pass
            
            async def get_replies(self):
                raise OSError("IMAP connection failed")
            
            async def acknowledge_reply(self, provider_id):
                pass
            
            def confirm_read(self):
                pass
        
        provider = FailingProvider()
        
        report = await sync_provider(
            state_manager, provider, "mailbox-1",
            on_message=lambda m, mid: None
        )
        
        # Should return error status since OSError is caught
        assert report["status"] == "failed"
        assert "IMAP connection failed" in report["error"]


class TestMalformedMessageHandling:
    """Test malformed message handling."""

    @pytest.mark.asyncio
    async def test_missing_headers_handled(
        self, state_manager, test_env
    ):
        """Invalid messages fail the sync without being persisted."""
        msg = InboundMessage(
            provider_id="<malformed-1@test.cz>",
            message_id="<malformed-1@test.cz>",
            from_email="",  # Missing - will fail validation
            to_email="",    # Missing
            subject="Test",
            body="Body",
            date=datetime.now(UTC).isoformat(),
            folder="inbox",
            uidvalidity="1",
            uid="1",
        )
        
        provider = MockMailProvider([msg])
        
        report = await sync_provider(
            state_manager, provider, "mailbox-1",
            on_message=lambda m, mid: None,
        )
        assert report["status"] == "failed"
        assert "inbox message needs a provider id and sender address" in report["error"]
        
        # Message should NOT be stored when validation fails
        import sqlite3
        conn = sqlite3.connect(state_manager._test_db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM inbox_messages WHERE provider_id = ?", ("<malformed-1@test.cz>",))
        count = cursor.fetchone()[0]
        conn.close()
        
        assert count == 0