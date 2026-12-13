"""Tests for Conversation Intelligence Layer."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from rflow.conversation_intelligence import (
    classify_intent,
    decide_next_action,
    get_conversation_context,
    cancel_followups_for_prospect,
    handle_unsubscribe,
    handle_out_of_office,
    process_inbound_reply,
    can_send_reply,
    get_conversation_dashboard_data,
    INTENT_TAXONOMY,
    VALID_INTENTS,
)


class TestIntentTaxonomy:
    """Test the intent taxonomy constants."""
    
    def test_taxonomy_has_all_expected_intents(self):
        expected = {
            "POSITIVE_INTEREST", "DEMO_REQUEST", "PRICING_REQUEST",
            "INFORMATION_REQUEST", "OBJECTION", "NEGATIVE_RESPONSE",
            "UNSUBSCRIBE", "COMPLAINT", "OUT_OF_OFFICE", "REFERRAL",
            "HUMAN_REQUEST", "AMBIGUOUS", "UNKNOWN",
        }
        assert VALID_INTENTS == expected
    
    def test_taxonomy_descriptions_exist(self):
        for intent in VALID_INTENTS:
            assert intent in INTENT_TAXONOMY
            assert len(INTENT_TAXONOMY[intent]) > 0


class TestClassifyIntent:
    """Test intent classification."""
    
    @pytest.mark.asyncio
    async def test_classify_positive_interest(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "intent": "POSITIVE_INTEREST",
            "sentiment": "positive",
            "urgency": "normal",
            "confidence": 0.9,
            "response_expected": True,
            "human_intervention_required": False,
            "should_close": False,
            "cancel_followups": False,
            "reasoning": "Prospect expresses interest in our product",
        }
        
        result = await classify_intent(brain, "I'm interested in your product!")
        
        assert result["intent"] == "POSITIVE_INTEREST"
        assert result["confidence"] == 0.9
        assert result["sentiment"] == "positive"
    
    @pytest.mark.asyncio
    async def test_classify_demo_request(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "intent": "DEMO_REQUEST",
            "sentiment": "positive",
            "urgency": "high",
            "confidence": 0.95,
            "response_expected": True,
            "human_intervention_required": True,
            "should_close": False,
            "cancel_followups": False,
            "reasoning": "Explicit demo request",
        }
        
        result = await classify_intent(brain, "Can you show me a demo?")
        
        assert result["intent"] == "DEMO_REQUEST"
        assert result["urgency"] == "high"
    
    @pytest.mark.asyncio
    async def test_classify_unsubscribe(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "intent": "UNSUBSCRIBE",
            "sentiment": "negative",
            "urgency": "high",
            "confidence": 0.99,
            "response_expected": False,
            "human_intervention_required": False,
            "should_close": True,
            "cancel_followups": True,
            "reasoning": "Explicit unsubscribe request",
        }
        
        result = await classify_intent(brain, "Please unsubscribe me from your emails")
        
        assert result["intent"] == "UNSUBSCRIBE"
        assert result["cancel_followups"] is True
        assert result["should_close"] is True
    
    @pytest.mark.asyncio
    async def test_classify_out_of_office(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "intent": "OUT_OF_OFFICE",
            "sentiment": "neutral",
            "urgency": "low",
            "confidence": 0.95,
            "response_expected": False,
            "human_intervention_required": False,
            "should_close": False,
            "cancel_followups": False,
            "reasoning": "Automatic OOO reply",
        }
        
        result = await classify_intent(brain, "I'm out of office until Monday")
        
        assert result["intent"] == "OUT_OF_OFFICE"
        assert result["cancel_followups"] is False
    
    @pytest.mark.asyncio
    async def test_low_confidence_defaults_to_ambiguous(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "intent": "POSITIVE_INTEREST",
            "sentiment": "positive",
            "urgency": "normal",
            "confidence": 0.4,  # Below 0.6 threshold
            "response_expected": True,
            "human_intervention_required": True,
            "should_close": False,
            "cancel_followups": False,
            "reasoning": "Unclear",
        }
        
        result = await classify_intent(brain, "Maybe?")
        
        assert result["intent"] == "AMBIGUOUS"
        assert result["confidence"] >= 0.5
    
    @pytest.mark.asyncio
    async def test_unsubscribe_not_downgraded_to_ambiguous(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "intent": "UNSUBSCRIBE",
            "sentiment": "negative",
            "urgency": "high",
            "confidence": 0.4,  # Low confidence but UNSUBSCRIBE should stay
            "response_expected": False,
            "human_intervention_required": False,
            "should_close": True,
            "cancel_followups": True,
            "reasoning": "Maybe unsubscribe?",
        }
        
        result = await classify_intent(brain, "STOP")
        
        assert result["intent"] == "UNSUBSCRIBE"
    
    @pytest.mark.asyncio
    async def test_classification_error_returns_unknown(self):
        brain = AsyncMock()
        brain.think_json.side_effect = Exception("LLM failed")
        
        result = await classify_intent(brain, "Some message")
        
        assert result["intent"] == "UNKNOWN"
        assert result["confidence"] == 0.0
        assert "Classification error" in result["reasoning"]


class TestDecideNextAction:
    """Test next action decision making."""
    
    @pytest.mark.asyncio
    async def test_low_confidence_escalates_to_review(self):
        brain = AsyncMock()
        
        context = {
            "intent": "POSITIVE_INTEREST",
            "confidence": 0.5,
            "sentiment": "positive",
            "urgency": "normal",
            "conversation_state": "open",
        }
        
        result = await decide_next_action(brain, context)
        
        assert result["action"] == "REQUEST_HUMAN_REVIEW"
        assert result["new_state"] == "review_needed"
        assert "Low confidence" in result["reason"]
    
    @pytest.mark.asyncio
    async def test_demo_request_escalates_to_operator(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "action": "ESCALATE_TO_OPERATOR",
            "reason": "Demo requests handled by Alex personally",
            "evidence": ["DEMO_REQUEST intent", "High confidence"],
            "confidence": 0.95,
            "previous_state": "open",
            "new_state": "escalated",
        }
        
        context = {
            "intent": "DEMO_REQUEST",
            "confidence": 0.95,
            "sentiment": "positive",
            "urgency": "high",
            "conversation_state": "open",
        }
        
        result = await decide_next_action(brain, context)
        
        assert result["action"] == "ESCALATE_TO_OPERATOR"
        assert result["new_state"] == "escalated"
    
    @pytest.mark.asyncio
    async def test_unsubscribe_adds_to_suppression(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "action": "ADD_TO_SUPPRESSION",
            "reason": "Immediate suppression on unsubscribe",
            "evidence": ["UNSUBSCRIBE intent"],
            "confidence": 0.99,
            "previous_state": "open",
            "new_state": "suppressed",
        }
        
        context = {
            "intent": "UNSUBSCRIBE",
            "confidence": 0.99,
            "sentiment": "negative",
            "urgency": "high",
            "conversation_state": "open",
        }
        
        result = await decide_next_action(brain, context)
        
        assert result["action"] == "ADD_TO_SUPPRESSION"
        assert result["new_state"] == "suppressed"
    
    @pytest.mark.asyncio
    async def test_complaint_escalates_and_cancels(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "action": "ESCALATE_TO_OPERATOR",
            "reason": "Complaints require operator attention",
            "evidence": ["COMPLAINT intent"],
            "confidence": 0.9,
            "previous_state": "open",
            "new_state": "escalated",
        }
        
        context = {
            "intent": "COMPLAINT",
            "confidence": 0.9,
            "sentiment": "negative",
            "urgency": "high",
            "conversation_state": "open",
        }
        
        result = await decide_next_action(brain, context)
        
        assert result["action"] == "ESCALATE_TO_OPERATOR"
        assert result["new_state"] == "escalated"
    
    @pytest.mark.asyncio
    async def test_invalid_action_defaults_to_review(self):
        brain = AsyncMock()
        brain.think_json.return_value = {
            "action": "INVALID_ACTION",
            "reason": "Test",
            "evidence": [],
            "confidence": 0.8,
            "previous_state": "open",
            "new_state": "review_needed",
        }
        
        context = {
            "intent": "POSITIVE_INTEREST",
            "confidence": 0.8,
            "sentiment": "positive",
            "urgency": "normal",
            "conversation_state": "open",
        }
        
        result = await decide_next_action(brain, context)
        
        assert result["action"] == "REQUEST_HUMAN_REVIEW"
    
    @pytest.mark.asyncio
    async def test_decision_error_returns_review(self):
        brain = AsyncMock()
        brain.think_json.side_effect = Exception("LLM failed")
        
        context = {
            "intent": "POSITIVE_INTEREST",
            "confidence": 0.8,
            "sentiment": "positive",
            "urgency": "normal",
            "conversation_state": "open",
        }
        
        result = await decide_next_action(brain, context)
        
        assert result["action"] == "REQUEST_HUMAN_REVIEW"
        assert "Decision error" in result["reason"]


class TestConversationContext:
    """Test conversation context retrieval."""
    
    @pytest.mark.asyncio
    async def test_get_context_returns_full_data(self):
        state = AsyncMock()
        
        # Mock conversation
        convo = MagicMock()
        convo.id = "conv-123"
        convo.status = "open"
        convo.intent = "POSITIVE_INTEREST"
        convo.stage = "engaged"
        convo.prospect_id = "prospect-456"
        convo.thread = [{"id": "1"}, {"id": "2"}]
        convo.updated_at = MagicMock()
        convo.updated_at.isoformat.return_value = "2024-01-01T00:00:00Z"
        
        state.get_conversation.return_value = convo
        
        # Mock prospect
        prospect = MagicMock()
        prospect.id = "prospect-456"
        prospect.email = "test@example.com"
        prospect.first_name = "John"
        prospect.last_name = "Doe"
        prospect.status = "active"
        
        state.get_prospect.return_value = prospect
        
        # Mock company
        company = MagicMock()
        company.name = "Acme Corp"
        company.domain = "acme.com"
        
        state.get_company.return_value = company
        
        # Mock history
        msg1 = MagicMock()
        msg1.sender = "prospect"
        msg1.content = "Hello"
        msg1.timestamp = MagicMock()
        msg1.timestamp.isoformat.return_value = "2024-01-01T10:00:00Z"
        
        state.get_relevant_conversation_history.return_value = [msg1]
        
        result = await get_conversation_context(state, "conv-123")
        
        assert result["conversation_id"] == "conv-123"
        assert result["conversation_state"] == "open"
        assert result["prospect"]["email"] == "test@example.com"
        assert result["company"]["name"] == "Acme Corp"
        assert len(result["message_history"]) == 1
        assert result["thread_length"] == 2
    
    @pytest.mark.asyncio
    async def test_get_context_missing_conversation(self):
        state = AsyncMock()
        state.get_conversation.return_value = None
        
        result = await get_conversation_context(state, "nonexistent")
        
        assert "error" in result
        assert result["error"] == "Conversation not found"


class TestFollowupLifecycle:
    """Test follow-up lifecycle integration."""
    
    @pytest.mark.asyncio
    async def test_cancel_followups_cancels_pending_items(self):
        state = AsyncMock()
        
        # Mock outbox items
        state.get_outbox.side_effect = [
            [{"id": "item-1", "prospect_id": "prospect-1"}],  # pending_review
            [{"id": "item-2", "prospect_id": "prospect-1"}],  # approved
            [],  # queued
        ]
        
        cancelled = await cancel_followups_for_prospect(state, "prospect-1", "UNSUBSCRIBE")
        
        assert cancelled == 2
        assert state.update_outbox_item.call_count == 2
    
    @pytest.mark.asyncio
    async def test_cancel_followups_no_items_returns_zero(self):
        state = AsyncMock()
        state.get_outbox.return_value = []
        
        cancelled = await cancel_followups_for_prospect(state, "prospect-1", "NEGATIVE_RESPONSE")
        
        assert cancelled == 0
        state.update_outbox_item.assert_not_called()
    
    @pytest.mark.asyncio
    async def test_handle_unsubscribe_updates_status_and_suppresses(self):
        state = AsyncMock()
        
        prospect = MagicMock()
        prospect.email = "test@example.com"
        state.get_prospect.return_value = prospect
        
        # Mock cancel_followups
        state.get_outbox.side_effect = [[], [], []]
        
        result = await handle_unsubscribe(state, "prospect-1")
        
        assert result["prospect_status"] == "opted_out"
        assert result["suppressed"] is True
        state.update_prospect_status.assert_called_with("prospect-1", "opted_out")
        state.add_suppression.assert_called_with(
            "address", "test@example.com", "opted_out", "inbound_reply")
    
    @pytest.mark.asyncio
    async def test_handle_out_of_office_does_not_cancel(self):
        state = AsyncMock()
        
        result = await handle_out_of_office(state, "prospect-1")
        
        assert result["action"] == "MARK_OUT_OF_OFFICE"
        assert result["followups_cancelled"] == 0
        state.log_action.assert_called_once()
    
    @pytest.mark.asyncio
    async def test_process_inbound_reply_idempotent(self):
        state = AsyncMock()
        
        # First call - new message
        state.store_inbox_message.side_effect = [
            ("item-123", True),
            ("item-123", False),
        ]
        
        result = await process_inbound_reply(state, "prospect-1", {
            "message_id": "msg-456",
            "from_email": "test@example.com",
            "body": "Hello",
        })
        
        assert result["status"] == "processed"
        assert result["message_id"] == "msg-456"
        
        # The database uniqueness constraint atomically identifies duplicates.
        result = await process_inbound_reply(state, "prospect-1", {
            "message_id": "msg-456",
            "from_email": "test@example.com",
            "body": "Hello",
        })
        
        assert result["status"] == "duplicate"
        assert result["item_id"] == "item-123"


class TestSafetyBoundary:
    """Test safety boundary checks."""
    
    @pytest.mark.asyncio
    async def test_can_send_reply_blocked_by_auto_reply_disabled(self):
        state = AsyncMock()
        config = MagicMock()
        
        safety_policy = MagicMock()
        safety_policy.can_send = AsyncMock(return_value=("block", "Auto-reply disabled"))
        safety_policy.SafetyDecision = MagicMock()
        safety_policy.SafetyDecision.ALLOW = "allow"
        safety_policy.SafetyDecision.BLOCK = "block"
        
        with patch("rflow.safety_policy.SafetyPolicy", return_value=safety_policy):
            prospect = MagicMock()
            prospect.status = "active"
            prospect.email = "test@example.com"
            
            state.is_suppressed.return_value = False
            state.get_conversation.return_value = MagicMock(status="open")
            
            allowed, reason = await can_send_reply(state, config, prospect, "conv-123")
            
            assert allowed is False
            assert "Auto-reply blocked" in reason
    
    @pytest.mark.asyncio
    async def test_can_send_reply_blocked_by_prospect_status(self):
        state = AsyncMock()
        config = MagicMock()
        
        safety_policy = MagicMock()
        safety_policy.can_send = AsyncMock(return_value=("allow", "OK"))
        safety_policy.SafetyDecision = MagicMock()
        safety_policy.SafetyDecision.ALLOW = "allow"
        safety_policy.SafetyDecision.BLOCK = "block"
        
        with patch("rflow.safety_policy.SafetyPolicy", return_value=safety_policy):
            prospect = MagicMock()
            prospect.status = "opted_out"
            prospect.email = "test@example.com"
            
            state.is_suppressed.return_value = False
            
            allowed, reason = await can_send_reply(state, config, prospect, "conv-123")
            
            assert allowed is False
            assert "opted_out" in reason
    
    @pytest.mark.asyncio
    async def test_can_send_reply_blocked_by_suppression(self):
        state = AsyncMock()
        config = MagicMock()
        
        safety_policy = MagicMock()
        safety_policy.can_send = AsyncMock(return_value=("allow", "OK"))
        safety_policy.SafetyDecision = MagicMock()
        safety_policy.SafetyDecision.ALLOW = "allow"
        safety_policy.SafetyDecision.BLOCK = "block"
        
        with patch("rflow.safety_policy.SafetyPolicy", return_value=safety_policy):
            prospect = MagicMock()
            prospect.status = "active"
            prospect.email = "test@example.com"
            
            state.is_suppressed.return_value = True
            
            allowed, reason = await can_send_reply(state, config, prospect, "conv-123")
            
            assert allowed is False
            assert "suppressed" in reason
    
    @pytest.mark.asyncio
    async def test_can_send_reply_allowed_when_all_clear(self):
        state = AsyncMock()
        config = MagicMock()
        
        safety_policy = MagicMock()
        safety_policy.can_send = AsyncMock(return_value=("allow", "OK"))
        safety_policy.SafetyDecision = MagicMock()
        safety_policy.SafetyDecision.ALLOW = "allow"
        safety_policy.SafetyDecision.BLOCK = "block"
        
        with patch("rflow.safety_policy.SafetyPolicy", return_value=safety_policy):
            prospect = MagicMock()
            prospect.status = "active"
            prospect.email = "test@example.com"
            
            state.is_suppressed.return_value = False
            state.get_conversation.return_value = MagicMock(status="open")
            
            allowed, reason = await can_send_reply(state, config, prospect, "conv-123")
            
            assert allowed is True
            assert reason == "OK"


class TestDashboardData:
    """Test observability dashboard data."""
    
    @pytest.mark.asyncio
    async def test_get_dashboard_data_returns_conversations(self):
        state = AsyncMock()
        
        # Mock conversations
        convo1 = MagicMock()
        convo1.id = "conv-1"
        convo1.prospect_id = "p-1"
        convo1.intent = "POSITIVE_INTEREST"
        convo1.stage = "engaged"
        convo1.status = "open"
        convo1.updated_at = MagicMock()
        convo1.updated_at.isoformat.return_value = "2024-01-01T10:00:00Z"
        
        convo2 = MagicMock()
        convo2.id = "conv-2"
        convo2.prospect_id = "p-2"
        convo2.intent = "DEMO_REQUEST"
        convo2.stage = "escalated"
        convo2.status = "escalated"
        convo2.updated_at = MagicMock()
        convo2.updated_at.isoformat.return_value = "2024-01-01T11:00:00Z"
        
        state.get_conversations_by_status.side_effect = [
            [convo1],  # open
            [],  # replied
            [convo2],  # escalated
        ]
        
        # Mock prospects
        prospect1 = MagicMock()
        prospect1.email = "a@example.com"
        prospect1.first_name = "Alice"
        prospect1.last_name = "Smith"
        
        prospect2 = MagicMock()
        prospect2.email = "b@example.com"
        prospect2.first_name = "Bob"
        prospect2.last_name = "Jones"
        
        state.get_prospect.side_effect = [prospect1, prospect2]
        
        result = await get_conversation_dashboard_data(state, limit=50)
        
        assert len(result) == 2
        assert result[0]["conversation_id"] == "conv-1"
        assert result[0]["prospect_email"] == "a@example.com"
        assert result[0]["prospect_name"] == "Alice Smith"
        assert result[1]["conversation_id"] == "conv-2"
        assert result[1]["intent"] == "DEMO_REQUEST"