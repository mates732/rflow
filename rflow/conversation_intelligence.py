"""Conversation Intelligence Layer for rFlow.

This module provides:
- Intent classification for incoming messages
- Next-action decision making based on intent and context
- Conversation memory and context retrieval
- Follow-up lifecycle integration
- Safety boundary checks
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any

from rflow.brain import Brain
from rflow.state import StateManager
from rflow.config import rFlowConfig

logger = logging.getLogger("rflow.conversation_intelligence")


# ── Intent Taxonomy ──

INTENT_TAXONOMY = {
    "POSITIVE_INTEREST": "Prospect expresses interest in the product/service",
    "DEMO_REQUEST": "Prospect explicitly requests a demonstration",
    "PRICING_REQUEST": "Prospect asks about pricing",
    "INFORMATION_REQUEST": "Prospect requests more information",
    "OBJECTION": "Prospect raises a concern or objection",
    "NEGATIVE_RESPONSE": "Prospect declines the offer",
    "UNSUBSCRIBE": "Prospect requests to stop all communication",
    "COMPLAINT": "Prospect complains about the outreach",
    "OUT_OF_OFFICE": "Automatic out-of-office response",
    "REFERRAL": "Prospect refers another person",
    "HUMAN_REQUEST": "Prospect asks to speak to a human",
    "AMBIGUOUS": "Intent cannot be determined reliably",
    "UNKNOWN": "No supported classification",
}

VALID_INTENTS = set(INTENT_TAXONOMY.keys())


# ── Intent Classification ──

INTENT_CLASSIFICATION_PROMPT = """You are an intent classifier for business email replies.
Classify the incoming message into exactly ONE intent from the taxonomy below.

INTENT TAXONOMY:
{taxonomy}

CONVERSATION CONTEXT:
{context}

INCOMING MESSAGE:
{message}

Return ONLY a JSON object with these fields:
{{
    "intent": "POSITIVE_INTEREST" | "DEMO_REQUEST" | "PRICING_REQUEST" | "INFORMATION_REQUEST" | "OBJECTION" | "NEGATIVE_RESPONSE" | "UNSUBSCRIBE" | "COMPLAINT" | "OUT_OF_OFFICE" | "REFERRAL" | "HUMAN_REQUEST" | "AMBIGUOUS" | "UNKNOWN",
    "sentiment": "positive" | "negative" | "neutral",
    "urgency": "low" | "normal" | "high",
    "confidence": 0.0-1.0,
    "response_expected": true | false,
    "human_intervention_required": true | false,
    "should_close": true | false,
    "cancel_followups": true | false,
    "reasoning": "Brief explanation of classification decision"
}}

RULES:
- Choose the MOST SPECIFIC intent that matches
- DEMO_REQUEST takes precedence over POSITIVE_INTEREST when demo is explicitly mentioned
- PRICING_REQUEST takes precedence when price/cost is explicitly asked
- UNSUBSCRIBE must be chosen for explicit opt-out language (STOP, unsubscribe, remove me)
- OUT_OF_OFFICE for automatic replies only (auto-submitted header or clear OOO language)
- COMPLAINT for complaints about unsolicited contact, spam, privacy
- HUMAN_REQUEST when prospect explicitly asks to speak to a person
- REFERRAL when prospect provides another contact
- OBJECTION for concerns about product fit, integration, features
- NEGATIVE_RESPONSE for explicit decline without unsubscribe
- AMBIGUOUS for unclear intent with low confidence
- UNKNOWN when no taxonomy fits
- Low confidence (< 0.6) should default to AMBIGUOUS
- Always include reasoning
"""

NEXT_ACTION_PROMPT = """You are a conversation decision engine for autonomous outreach.
Given the classified intent and context, decide the NEXT ACTION.

VALID ACTIONS:
- GENERATE_REPLY_DRAFT: Generate an automated reply draft for operator approval
- REQUEST_HUMAN_REVIEW: Queue for human review before any response
- ESCALATE_TO_OPERATOR: Forward to Alex for personal follow-up
- MARK_AS_NOT_INTERESTED: Mark prospect as not interested, no automated response
- ADD_TO_SUPPRESSION: Add to suppression list immediately
- CANCEL_FOLLOWUPS: Cancel all pending follow-up emails
- MARK_OUT_OF_OFFICE: Mark as OOO, schedule future follow-up per policy
- SCHEDULE_FOLLOWUP: Schedule a follow-up for later
- WAIT_FOR_CUSTOMER: Wait for customer to respond, no action now
- CLOSE_CONVERSATION: Close the conversation permanently
- NO_ACTION: No action needed

CONTEXT:
{context}

CLASSIFIED INTENT: {intent}
INTENT CONFIDENCE: {confidence}
SENTIMENT: {sentiment}
URGENCY: {urgency}

Return ONLY a JSON object:
{{
    "action": "ACTION_NAME",
    "reason": "Explanation of why this action was chosen",
    "evidence": ["Supporting evidence items"],
    "confidence": 0.0-1.0,
    "previous_state": "current conversation state",
    "new_state": "new conversation state after action"
}}

DECISION RULES:

POSITIVE_INTEREST:
- If approved knowledge available → GENERATE_REPLY_DRAFT (new_state: engaged)
- Else → REQUEST_HUMAN_REVIEW

DEMO_REQUEST:
- Always → ESCALATE_TO_OPERATOR (Alex handles demos personally)
- new_state: escalated

PRICING_REQUEST:
- If approved pricing knowledge exists → GENERATE_REPLY_DRAFT
- Else → ESCALATE_TO_OPERATOR (never invent pricing)
- new_state: engaged or escalated

INFORMATION_REQUEST:
- If answer in approved knowledge → GENERATE_REPLY_DRAFT
- Else → REQUEST_HUMAN_REVIEW
- new_state: engaged

OBJECTION:
- If supported by approved knowledge → GENERATE_REPLY_DRAFT
- Else → REQUEST_HUMAN_REVIEW
- Never pressure the prospect
- new_state: engaged

NEGATIVE_RESPONSE:
- → CANCEL_FOLLOWUPS + MARK_AS_NOT_INTERESTED
- new_state: closed_lost

UNSUBSCRIBE:
- → ADD_TO_SUPPRESSION + CANCEL_FOLLOWUPS (immediate, before any response)
- new_state: suppressed

COMPLAINT:
- → ESCALATE_TO_OPERATOR + CANCEL_FOLLOWUPS
- new_state: escalated

OUT_OF_OFFICE:
- → MARK_OUT_OF_OFFICE (do not respond to auto-replies)
- Follow-up scheduling per campaign policy
- new_state: ooo

REFERRAL:
- → REQUEST_HUMAN_REVIEW (preserve referred contact as unverified)
- new_state: referred

HUMAN_REQUEST:
- → ESCALATE_TO_OPERATOR
- new_state: escalated

AMBIGUOUS:
- → REQUEST_HUMAN_REVIEW
- new_state: review_needed

UNKNOWN:
- → REQUEST_HUMAN_REVIEW
- new_state: review_needed

Low confidence (< 0.6) on any intent → REQUEST_HUMAN_REVIEW
"""


async def classify_intent(
    brain: Brain,
    message: str,
    conversation_history: list[dict] | None = None,
) -> dict[str, Any]:
    """Classify the intent of an incoming message.
    
    Args:
        brain: Brain instance for LLM calls
        message: The incoming message text
        conversation_history: Optional previous messages for context
    
    Returns:
        Dict with intent, sentiment, urgency, confidence, and reasoning
    """
    taxonomy_text = "\n".join(f"- {k}: {v}" for k, v in INTENT_TAXONOMY.items())
    
    context = ""
    if conversation_history:
        context = "Previous messages:\n" + "\n".join(
            f"  {msg.get('sender', 'unknown')}: {msg.get('content', '')[:200]}"
            for msg in conversation_history[-5:]
        )
    else:
        context = "(no previous conversation history)"
    
    prompt = INTENT_CLASSIFICATION_PROMPT.format(
        taxonomy=taxonomy_text,
        context=context,
        message=message,
    )
    
    try:
        result = await brain.think_json(
            prompt,
            session_id="rflow-intent-classifier",
            agent="classifier",
            task="intent_classification",
        )
        
        # Validate result
        if not isinstance(result, dict):
            return _default_classification("UNKNOWN", "Invalid response format")
        
        intent = result.get("intent", "UNKNOWN")
        if intent not in VALID_INTENTS:
            intent = "UNKNOWN"
        
        confidence = float(result.get("confidence", 0.0))
        if confidence < 0.0 or confidence > 1.0:
            confidence = 0.0
        
        # Low confidence defaults to AMBIGUOUS
        if confidence < 0.6 and intent not in ("UNSUBSCRIBE", "OUT_OF_OFFICE", "COMPLAINT"):
            intent = "AMBIGUOUS"
            confidence = max(confidence, 0.5)
        
        return {
            "intent": intent,
            "sentiment": result.get("sentiment", "neutral"),
            "urgency": result.get("urgency", "normal"),
            "confidence": confidence,
            "response_expected": bool(result.get("response_expected", False)),
            "human_intervention_required": bool(result.get("human_intervention_required", False)),
            "should_close": bool(result.get("should_close", False)),
            "cancel_followups": bool(result.get("cancel_followups", False)),
            "reasoning": result.get("reasoning", "No reasoning provided"),
        }
    except Exception as e:
        logger.error(f"Intent classification failed: {e}")
        return _default_classification("UNKNOWN", f"Classification error: {e}")


def _default_classification(intent: str, reasoning: str) -> dict[str, Any]:
    """Return a safe default classification."""
    return {
        "intent": intent,
        "sentiment": "neutral",
        "urgency": "low",
        "confidence": 0.0,
        "response_expected": False,
        "human_intervention_required": True,
        "should_close": False,
        "cancel_followups": False,
        "reasoning": reasoning,
    }


async def decide_next_action(
    brain: Brain,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Decide the next action based on intent and conversation context.
    
    Args:
        brain: Brain instance for LLM calls
        context: Dict containing message, intent, conversation_state, prospect_state, etc.
    
    Returns:
        Dict with action, reason, evidence, confidence, and state transitions
    """
    intent = context.get("intent", "UNKNOWN")
    confidence = context.get("confidence", 0.0)
    
    # Low confidence always escalates to human review
    if confidence < 0.6:
        return {
            "action": "REQUEST_HUMAN_REVIEW",
            "reason": f"Low confidence ({confidence:.2f}) on intent '{intent}' requires human review",
            "evidence": [f"Intent: {intent}", f"Confidence: {confidence}"],
            "confidence": confidence,
            "previous_state": context.get("conversation_state", "open"),
            "new_state": "review_needed",
        }
    
    prompt = NEXT_ACTION_PROMPT.format(
        context=_format_context(context),
        intent=intent,
        confidence=confidence,
        sentiment=context.get("sentiment", "neutral"),
        urgency=context.get("urgency", "normal"),
    )
    
    try:
        result = await brain.think_json(
            prompt,
            session_id="rflow-decision-engine",
            agent="decision_engine",
            task="next_action_decision",
        )
        
        if not isinstance(result, dict):
            return _default_action(context, "Invalid response format")
        
        action = result.get("action", "REQUEST_HUMAN_REVIEW")
        valid_actions = {
            "GENERATE_REPLY_DRAFT", "REQUEST_HUMAN_REVIEW", "ESCALATE_TO_OPERATOR",
            "MARK_AS_NOT_INTERESTED", "ADD_TO_SUPPRESSION", "CANCEL_FOLLOWUPS",
            "MARK_OUT_OF_OFFICE", "SCHEDULE_FOLLOWUP", "WAIT_FOR_CUSTOMER",
            "CLOSE_CONVERSATION", "NO_ACTION"
        }
        if action not in valid_actions:
            action = "REQUEST_HUMAN_REVIEW"
        
        return {
            "action": action,
            "reason": result.get("reason", "No reason provided"),
            "evidence": result.get("evidence", []),
            "confidence": float(result.get("confidence", 0.0)),
            "previous_state": result.get("previous_state", context.get("conversation_state", "open")),
            "new_state": result.get("new_state", "review_needed"),
        }
    except Exception as e:
        logger.error(f"Next action decision failed: {e}")
        return _default_action(context, f"Decision error: {e}")


def _default_action(context: dict[str, Any], reason: str) -> dict[str, Any]:
    """Return a safe default action."""
    return {
        "action": "REQUEST_HUMAN_REVIEW",
        "reason": reason,
        "evidence": [],
        "confidence": 0.0,
        "previous_state": context.get("conversation_state", "open"),
        "new_state": "review_needed",
    }


def _format_context(context: dict[str, Any]) -> str:
    """Format context for the decision prompt."""
    lines = []
    for key, value in context.items():
        if key not in ("message", "intent", "confidence", "sentiment", "urgency"):
            lines.append(f"  {key}: {value}")
    return "\n".join(lines) if lines else "(no additional context)"


# ── Conversation Memory ──

async def get_conversation_context(
    state: StateManager,
    conversation_id: str,
    max_messages: int = 20,
) -> dict[str, Any]:
    """Retrieve full conversation context for reasoning.
    
    Returns:
        Dict with conversation, messages, classifications, decisions, and prospect info
    """
    conversation = await state.get_conversation(conversation_id)
    if not conversation:
        return {"error": "Conversation not found"}
    
    prospect = await state.get_prospect(conversation.prospect_id)
    company = await state.get_company(prospect.company_id) if prospect else None
    
    history = await state.get_relevant_conversation_history(conversation_id)
    
    return {
        "conversation_id": conversation_id,
        "conversation_state": conversation.status,
        "conversation_intent": conversation.intent,
        "conversation_stage": conversation.stage,
        "prospect": {
            "id": prospect.id if prospect else None,
            "email": prospect.email if prospect else None,
            "name": f"{prospect.first_name} {prospect.last_name}".strip() if prospect else None,
            "status": prospect.status if prospect else None,
        } if prospect else None,
        "company": {
            "name": company.name if company else None,
            "domain": company.domain if company else None,
        } if company else None,
        "message_history": [
            {
                "sender": msg.sender,
                "content": msg.content,
                "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
            }
            for msg in history[-max_messages:]
        ],
        "thread_length": len(conversation.thread),
    }


# ── Follow-up Lifecycle Integration ──

async def cancel_followups_for_prospect(
    state: StateManager,
    prospect_id: str,
    reason: str,
) -> int:
    """Cancel all pending follow-up outbox items for a prospect.
    
    Args:
        state: StateManager instance
        prospect_id: Prospect ID
        reason: Reason for cancellation (intent that triggered it)
    
    Returns:
        Number of items cancelled
    """
    outbox_items = await state.get_outbox(status="pending_review")
    cancelled = 0
    
    for item in outbox_items:
        if item.get("prospect_id") == prospect_id:
            await state.update_outbox_item(
                item["id"],
                status="cancelled",
                error=f"Cancelled due to {reason}",
            )
            cancelled += 1
    
    # Also cancel approved/queued follow-ups
    for status in ["approved", "queued"]:
        items = await state.get_outbox(status=status)
        for item in items:
            if item.get("prospect_id") == prospect_id:
                await state.update_outbox_item(
                    item["id"],
                    status="cancelled",
                    error=f"Cancelled due to {reason}",
                )
                cancelled += 1
    
    if cancelled > 0:
        await state.log_action(
            action_type="cancel_followups",
            agent="conversation_intelligence",
            details={
                "prospect_id": prospect_id,
                "reason": reason,
                "cancelled_count": cancelled,
            },
        )
    
    return cancelled


async def handle_unsubscribe(
    state: StateManager,
    prospect_id: str,
) -> dict[str, Any]:
    """Handle unsubscribe request - immediate suppression and follow-up cancellation.
    
    Args:
        state: StateManager instance
        prospect_id: Prospect ID
    
    Returns:
        Dict with action results
    """
    # Update prospect status
    await state.update_prospect_status(prospect_id, "opted_out")
    
    # Add to suppression
    prospect = await state.get_prospect(prospect_id)
    if prospect and prospect.email:
        await state.add_suppression(
            "address", prospect.email, "opted_out", "inbound_reply")
    
    # Cancel all follow-ups
    cancelled = await cancel_followups_for_prospect(state, prospect_id, "UNSUBSCRIBE")
    
    await state.log_action(
        action_type="unsubscribe",
        agent="conversation_intelligence",
        details={
            "prospect_id": prospect_id,
            "email": prospect.email if prospect else None,
            "followups_cancelled": cancelled,
        },
    )
    
    return {
        "prospect_status": "opted_out",
        "suppressed": True,
        "followups_cancelled": cancelled,
    }


async def handle_out_of_office(
    state: StateManager,
    prospect_id: str,
) -> dict[str, Any]:
    """Handle out-of-office response.
    
    Args:
        state: StateManager instance
        prospect_id: Prospect ID
    
    Returns:
        Dict with action taken
    """
    # For OOO, we don't cancel follow-ups, just note the status
    # The follow-up scheduler should handle rescheduling
    await state.log_action(
        action_type="out_of_office",
        agent="conversation_intelligence",
        details={"prospect_id": prospect_id},
    )
    
    return {
        "action": "MARK_OUT_OF_OFFICE",
        "followups_cancelled": 0,
    }


async def process_inbound_reply(
    state: StateManager,
    prospect_id: str,
    message: dict[str, str],
) -> dict[str, Any]:
    """Process an inbound reply - idempotent by message_id.
    
    Args:
        state: StateManager instance
        prospect_id: Prospect ID
        message: Dict with from_email, body, message_id
    
    Returns:
        Processing result
    """
    message_id = message.get("message_id", "")
    if not message_id:
        return {"error": "Missing message_id"}
    
    # Let the database's mailbox/provider uniqueness check decide atomically.
    item_id, is_new = await state.store_inbox_message({
        "mailbox_id": "main",
        "provider_id": message_id,
        "from_email": message.get("from_email", ""),
        "to_email": "",
        "subject": "Re: ",
        "body": message.get("body", ""),
        "date": datetime.now(UTC).isoformat(),
        "message_id": message_id,
        "prospect_id": prospect_id,
    })
    
    return {
        "status": "processed" if is_new else "duplicate",
        "item_id": item_id,
        "message_id": message_id,
    }


# ── Safety Boundary Checks ──

async def can_send_reply(
    state: StateManager,
    config: rFlowConfig,
    prospect,
    conversation_id: str,
) -> tuple[bool, str]:
    """Check if a reply can be sent - revalidates all safety conditions.
    
    Returns:
        Tuple of (allowed, reason_if_blocked)
    """
    from rflow.safety_policy import SafetyPolicy
    
    safety_policy = SafetyPolicy(state)
    
    # Check auto-reply enabled
    auto_reply_result = await safety_policy.can_send(require_auto_reply=True)
    if auto_reply_result[0] != safety_policy.SafetyDecision.ALLOW:
        return False, f"Auto-reply blocked: {auto_reply_result[1]}"
    
    # Check prospect status
    if prospect.status in ("opted_out", "bounced", "complained", "suppressed"):
        return False, f"Prospect status '{prospect.status}' blocks sending"
    
    # Check suppression
    if prospect.email and await state.is_suppressed(prospect.email):
        return False, f"Email {prospect.email} is suppressed"
    
    # Check conversation state
    conversation = await state.get_conversation(conversation_id)
    if conversation and conversation.status == "closed":
        return False, "Conversation is closed"
    
    # Check for pending drafts that might conflict
    # (This would check for duplicate response generation)
    
    return True, "OK"


# ── Observability ──

async def get_conversation_dashboard_data(
    state: StateManager,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Get conversation data for operator dashboard."""
    conversations = await state.get_conversations_by_status("open")
    conversations += await state.get_conversations_by_status("replied")
    conversations += await state.get_conversations_by_status("escalated")
    
    result = []
    for convo in conversations[:limit]:
        prospect = await state.get_prospect(convo.prospect_id)
        result.append({
            "conversation_id": convo.id,
            "prospect_email": prospect.email if prospect else None,
            "prospect_name": f"{prospect.first_name} {prospect.last_name}".strip() if prospect else None,
            "intent": convo.intent,
            "stage": convo.stage,
            "status": convo.status,
            "updated_at": convo.updated_at.isoformat() if convo.updated_at else None,
        })
    
    return result