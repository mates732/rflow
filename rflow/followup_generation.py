"""Follow-up generation using Claude Writer.

Generates follow-up emails from existing conversation context.
Uses the canonical writer prompt from prompts/writer.md.
"""

from __future__ import annotations

import json
import logging
from typing import Optional

logger = logging.getLogger("rflow.followup_generation")

CANONICAL_SIGNATURE = "S pozdravem,\n\nAlex\nrTech"


def build_followup_context(
    original_subject: str,
    original_body: str,
    original_sent_at: str = "",
    conversation_history: list = None,
    company_name: str = "",
    recipient_name: str = "",
    research_facts: list = None,
    followup_number: int = 1,
    previous_followups: list = None,
) -> str:
    """Build the context prompt for Claude follow-up generation."""
    research_facts = research_facts or []
    conversation_history = conversation_history or []
    previous_followups = previous_followups or []
    parts = []
    parts.append(f"Company: {company_name}")
    if recipient_name:
        parts.append(f"Recipient: {recipient_name}")
    parts.append(f"Follow-up number: {followup_number}")
    parts.append(f"Original subject: {original_subject}")
    parts.append(f"Original email (sent {original_sent_at}):\n{original_body}")
    if research_facts:
        parts.append("Verified research facts:")
        for fact in research_facts:
            parts.append(f"- {fact}")
    if conversation_history:
        parts.append("Conversation history:")
        for msg in conversation_history:
            sender = msg.get("sender", "unknown")
            content = msg.get("content", "")
            parts.append(f"[{sender}]: {content}")
    if previous_followups:
        parts.append("Previous follow-ups:")
        for fu in previous_followups:
            parts.append(f"- {fu}")
    return "\n\n".join(parts)


async def generate_followup_with_claude(
    brain,
    original_subject: str,
    original_body: str,
    original_sent_at: str = "",
    conversation_history: list = None,
    company_name: str = "",
    recipient_name: str = "",
    research_facts: list = None,
    followup_number: int = 1,
    previous_followups: list = None,
    quality_gate=None,
) -> Optional[dict]:
    """Generate a follow-up email using Claude via brain.think_json().

    Returns dict with 'subject' and 'body' if successful, None otherwise.
    """
    conversation_history = conversation_history or []
    research_facts = research_facts or []
    previous_followups = previous_followups or []

    context = build_followup_context(
        original_subject, original_body, original_sent_at,
        conversation_history, company_name, recipient_name,
        research_facts, followup_number, previous_followups,
    )

    prompt = (
        "You are generating a follow-up email for a B2B outreach campaign.\n\n"
        + context
        + "\n\nFollow-up writing rules:\n"
        "- This is follow-up #" + str(followup_number) + ". Continue naturally from the original email.\n"
        "- Do NOT repeat the original email or previous follow-ups.\n"
        "- Reference the previous contact naturally.\n"
        "- Use verified research facts only. Do not invent anything.\n"
        "- Keep it under 80 words (shorter than the original).\n"
        "- Use natural, professional Czech with formal vykani.\n"
        "- End with the canonical signature: S pozdravem,\\n\\nAlex\\nrTech\n"
        '- Return ONLY JSON: {"subject": "...", "body": "...", "decision": "generate", '
        '"references_original_email": true, "uses_verified_facts": true, '
        '"new_angle": "...", "reasoning_summary": "..."}\n\n'
        "If there is insufficient context, return:\n"
        '{"decision": "insufficient_context", "reasoning_summary": "..."}\n\n'
        "Do not add explanations outside the JSON."
    )

    try:
        result = await brain.think_json(
            prompt, session_id="rflow-followup", agent="writer",
            task="generate_followup",
        )
        if not isinstance(result, dict):
            logger.warning("Claude returned non-dict result")
            return None
        decision = result.get("decision", "generate")
        if decision == "insufficient_context":
            logger.info(f"Insufficient context: {result.get('reasoning_summary', '')}")
            return None
        subject = str(result.get("subject") or "").strip()
        body = str(result.get("body") or "").strip()
        if not subject or not body:
            logger.warning("Claude returned empty subject or body")
            return None
        if "Alex" not in body and "Alex" not in body:
            body = body.rstrip() + "\n\n" + CANONICAL_SIGNATURE

        # Run Quality Gate if available
        if quality_gate is not None:
            try:
                result = await quality_gate.review_email(
                    to_email="",
                    subject=subject,
                    body=body,
                    category="followup",
                )
                decision = getattr(result, "decision", None)
                decision = getattr(decision, "value", decision)
                if str(decision).upper() in ("BLOCKED", "REJECT", "ESCALATE"):
                    logger.warning(f"Quality Gate rejected follow-up: {result}")
                    return None
            except Exception as e:
                logger.warning(f"Quality Gate check failed: {e}")
                return None

        return {"subject": subject[:120], "body": body[:2000]}
    except Exception as e:
        logger.error(f"Claude follow-up generation failed: {e}")
        return None
