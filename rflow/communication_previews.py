"""Read-only reply and single-follow-up drafts; no sending or scheduling."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

from rflow.agents.handler import _opt_out_reason
from rflow.brain import Brain
from rflow.config import rFlowConfig
from rflow.gate import do_not_contact_match
from rflow.paths import PROJECT_ROOT
from rflow.personalized import read_communication_rules, read_handoff_email
from rflow.state import StateManager
from rflow.untrusted import UNTRUSTED_RULE, fence

PRAGUE = ZoneInfo("Europe/Prague")


def czech_workday(day: date) -> bool:
    # Gregorian Easter (Meeus/Jones/Butcher), for Czech movable public holidays.
    year = day.year
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    value = h + l - 7 * m + 114
    easter = date(year, value // 31, value % 31 + 1)
    fixed = {(1, 1), (5, 1), (5, 8), (7, 5), (7, 6), (9, 28),
             (10, 28), (11, 17), (12, 24), (12, 25), (12, 26)}
    return (day.weekday() < 5 and (day.month, day.day) not in fixed
            and day not in (easter - timedelta(days=2), easter + timedelta(days=1)))


def followup_due(sent_at: datetime) -> datetime:
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=UTC)  # Existing DB timestamps are UTC.
    due = sent_at.astimezone(PRAGUE)
    remaining = 4
    while remaining:
        due += timedelta(days=1)
        if czech_workday(due.date()):
            remaining -= 1
    return due


async def has_inbound_since(state, address: str, sent_at: str) -> bool:
    """Treat undated messages as replies rather than risk a follow-up."""
    async with state._connect() as db:
        rows = await (await db.execute(
            "SELECT received_at FROM inbox_messages WHERE environment=? AND lower(from_email)=?",
            (state.environment, address.strip().lower()),
        )).fetchall()
    if not rows:
        return False
    try:
        start = datetime.fromisoformat(str(sent_at))
    except ValueError:
        return True
    start = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
    for (received_at,) in rows:
        try:
            received = datetime.fromisoformat(str(received_at))
        except ValueError:
            return True
        received = received.replace(tzinfo=UTC) if received.tzinfo is None else received.astimezone(UTC)
        if received >= start:
            return True
    return False


class PricingRequirements(BaseModel):
    model_config = ConfigDict(extra="forbid")
    services: str | None = Field(default=None, max_length=1000)
    monthly_minutes: str | None = Field(default=None, max_length=300)
    sms: str | None = Field(default=None, max_length=300)


class HumanHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Literal["pricing", "complex_request", "complaint", "technical_uncertainty"]
    summary: str = Field(min_length=1, max_length=2000)
    missing_information: list[str] = Field(max_length=10)


class CommunicationDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=2000)
    review_notes: list[str] = Field(min_length=1, max_length=8)
    requirements: PricingRequirements = Field(default_factory=PricingRequirements)
    handoff: HumanHandoff | None = None

    @field_validator("body")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Communication draft must not be blank")
        return value.strip()


async def generate_communication_preview(
    state: StateManager, config: rFlowConfig, brain: Brain, rules_path: str, *,
    conversation_id: str = "", outbox_id: str = "", now: datetime | None = None,
) -> dict:
    if bool(conversation_id) == bool(outbox_id):
        raise ValueError("Select exactly one conversation or first sent outbox item")
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("Current time must include a timezone")
    signature, instructions, knowledge_source = read_communication_rules(config, rules_path)
    operator_email = read_handoff_email(config, rules_path)
    from rflow.knowledge_ingest import (
        SOURCE_OF_TRUTH_PROMPT_RULE,
        STAGEABLE_SOURCE,
        load_current_approved_knowledge,
        relevant_approved_knowledge,
    )
    from rflow.workspace_home import current_home

    home = current_home()
    declared_source = Path(knowledge_source).expanduser()
    if not declared_source.is_absolute():
        declared_source = PROJECT_ROOT / declared_source
    expected_source = home.root / STAGEABLE_SOURCE
    if (declared_source.is_symlink()
            or declared_source.resolve() != expected_source.resolve()):
        raise ValueError("Communication knowledge must use the allowlisted local source.")
    due = None
    if conversation_id:
        convo = await state.get_conversation(conversation_id)
        if (not convo or convo.channel != "email" or not convo.thread
                or convo.thread[-1].sender != "prospect" or convo.status == "closed"
                or convo.intent in {"not_interested", "ooo", "wrong_person"}
                or convo.stage in {"closed_won", "closed_lost"}):
            raise ValueError("Conversation does not need a business reply")
        if any(_opt_out_reason(m.content, m.content) for m in convo.thread if m.sender == "prospect"):
            raise ValueError("Refusal or opt-out blocks business reply previews")
        prospect_id = convo.prospect_id
        context = [{"sender": m.sender, "body": m.content} for m in convo.thread]
        subject = "Reply in the existing thread"
        mode = "reply"
    else:
        item = await state.get_outbox_item(outbox_id)
        if (not item or item["status"] != "sent" or item["kind"] != "sequence"
                or item["step"] != 1 or not item.get("sent_at")):
            raise ValueError("Follow-up requires the first successfully sent sequence message")
        prospect_id = item["prospect_id"]
        due = followup_due(datetime.fromisoformat(item["sent_at"]))
        if not czech_workday(now.astimezone(PRAGUE).date()) or now < due:
            raise ValueError(f"Follow-up is not due; earliest Prague time is {due.isoformat()}")
        context = [{"sender": "rflow", "body": item["body"]}]
        subject = item["subject"]
        mode = "followup"

    approved = relevant_approved_knowledge(
        context[-1]["body"], await load_current_approved_knowledge(state, home.root),
    )
    if mode == "reply" and not approved:
        raise ValueError(
            "No current approved knowledge answers this message; hand it to a human."
        )
    knowledge = "\n\n".join(
        f"[{entry['id']}] {entry['title']}\n"
        f"Source: {entry['source_ref']}\n{entry['content']}"
        for entry in approved
    ) or "(No relevant approved product facts; refer only to the sent message.)"

    prospect = await state.get_prospect(prospect_id)
    if (not prospect or not prospect.email
            or prospect.status in {"opted_out", "unsubscribed", "bounced", "lost", "closed"}
            or prospect.email_status == "invalid"):
        raise ValueError("Recipient is unavailable, refused or bounced")
    if (await state.is_suppressed(prospect.email)
            or do_not_contact_match(prospect.email, config.compliance.do_not_contact)):
        raise ValueError("Recipient is suppressed or excluded")
    company = await state.get_company(prospect.company_id)
    if not company:
        raise ValueError("Recipient company is missing")
    if mode == "followup" and item["to_email"].strip().casefold() != prospect.email.casefold():
        raise ValueError("Original message recipient differs from the selected lead")
    if mode == "followup" and await has_inbound_since(state, prospect.email, item["sent_at"]):
        raise ValueError("An inbound message from this mailbox stopped the follow-up")
    if mode == "reply":
        async with state._connect() as db:
            async with db.execute(
                "SELECT prospect_id,to_email,campaign_id FROM outbox WHERE conversation_id=?",
                (conversation_id,),
            ) as cursor:
                for linked_prospect, address, campaign in await cursor.fetchall():
                    if (linked_prospect != prospect.id or address.casefold() != prospect.email.casefold()
                            or (convo.campaign_id and campaign and campaign != convo.campaign_id)):
                        raise ValueError("Conversation contains a message linked to another client or campaign")
    if mode == "followup":
        async with state._connect() as db:
            # A reply from anyone at the company stops follow-ups, not only this address.
            async with db.execute(
                "SELECT c.thread_json FROM conversations c JOIN prospects p "
                "ON p.id=c.prospect_id WHERE p.company_id=?", (company.id,),
            ) as cursor:
                for (raw,) in await cursor.fetchall():
                    thread = json.loads(raw)
                    if not isinstance(thread, list):
                        raise TypeError("Invalid conversation history blocks follow-up")
                    if any(m["sender"] == "prospect" for m in thread):
                        raise ValueError("A company reply already stopped follow-ups")
            async with db.execute(
                "SELECT o.id FROM outbox o JOIN prospects p ON p.id=o.prospect_id "
                "WHERE p.company_id=? AND o.id<>? "
                "AND (o.status IN ('pending_review','approved','sending','failed') "
                "OR o.status='sent') LIMIT 1", (company.id, outbox_id),
            ) as cursor:
                if await cursor.fetchone():
                    raise ValueError("Another message or uncertain attempt blocks the single follow-up")
            async with db.execute(
                "SELECT 1 FROM prospects WHERE company_id=? AND "
                "(status IN ('replied','opted_out','unsubscribed','bounced','lost','closed','meeting') "
                "OR email_status='invalid') LIMIT 1", (company.id,),
            ) as cursor:
                if await cursor.fetchone():
                    raise ValueError("Company reply, refusal or bounce blocks follow-up")
    prompt = (
        f"Compose a private Czech {mode} REVIEW draft, never a send instruction. "
        "Be warm, kind, pleasant and genuinely informative. Answer the actual question first. "
        "Use only the approved knowledge below and evidenced conversation details. "
        + SOURCE_OF_TRUTH_PROMPT_RULE + " "
        "If the approved knowledge does not answer the question, create a human handoff "
        "and do not assert an answer. Do not invent "
        "prices, integrations, references, savings or deployment dates. Distinguish possible "
        "configurations from confirmed features. Do not reveal internal vendors. "
        "Use virtualni recepce, not AI assistant. No signature (the app appends it). "
        "At most one colon and one question. Maximum 150 words for replies, 70 for follow-ups. "
        "A follow-up is the ONE final gentle reminder after four Czech working days; "
        "do not blame silence, repeat the full pitch or create urgency. Offer a demo if interested. "
        "A reply must address their specific question and keep any demo invitation relevant. "
        "For a first pricing question collect requested assistant services/tasks, approximate "
        "monthly call minutes and whether SMS is wanted, without asking again for known details. "
        "One natural question may request all missing items. Never invent numbers or prices. "
        "Extract requirements only from their messages; unknowns are null, not assumptions. "
        "Return a pricing handoff when requirements are supplied or a concrete price is requested "
        "again without supplying them. Escalate complaints, complex requests and unresolved "
        "technical issues to a human, not a sales pitch. Include known facts and missing details. "
        "Do not claim a notification has been sent, a human already contacted them, or promise "
        "response times. Internal handoff recipient comes from local configuration only; "
        "never invent, request or reveal that address in customer wording. "
        "Use the operator-provided demo number only for an explicit request for a telephone demo; "
        "note in review_notes that a human must verify its availability before sharing. "
        "No automatic booking, call, unsubscribe operation or transport action.\n\n"
        "CLIENT ISOLATION: Use only this company's thread. Never transfer another "
        "client's requirements, pricing, demo configuration or commitments here.\n\n"
        "OPERATOR STYLE INSTRUCTIONS (not factual evidence):\n"
        + fence(instructions, "operator style instructions")
        + "\nOPERATOR KNOWLEDGE:\n" + knowledge
        + "\nBUSINESS:\n" + fence(json.dumps(
            {"name": company.name, "industry": company.industry}, ensure_ascii=False), "company")
        + "\nTHREAD:\n" + fence(json.dumps(context, ensure_ascii=False), "email thread")
        + "\n" + UNTRUSTED_RULE
        + '\nReturn JSON {"body":"...","review_notes":["facts and conditions to check"],'
        '"requirements":{"services":null,"monthly_minutes":null,"sms":null},'
        '"handoff":null}. When human review is needed replace handoff with '
        '{"reason":"pricing|complex_request|complaint|technical_uncertainty",'
        '"summary":"factual thread summary","missing_information":["unknown items"]}. '
        "No handoff for a follow-up."
    )
    draft = CommunicationDraft.model_validate(
        await brain.think_json(prompt, agent="handler" if mode == "reply" else "writer",
                               task=f"{mode}_review_preview"))
    if (len(draft.body.split()) > (150 if mode == "reply" else 70)
            or draft.body.count(":") > 1 or draft.body.count("?") > 1
            or "ai assistant" in draft.body.casefold() or "{{" in draft.body
            or signature in draft.body
            or (operator_email and operator_email.casefold() in draft.body.casefold())):
        raise ValueError("Model violated communication writing rules")
    handoff = None
    if draft.handoff:
        if mode != "reply":
            raise ValueError("Follow-ups cannot initiate a human handoff")
        recipient = operator_email
        if not recipient:
            raise ValueError("Human handoff requires a configured operator email")
        handoff = {
            "id": f"handoff:{conversation_id}:{len(context)}",
            "to_email": recipient, "subject": f"Human review - {company.name}",
            "reason": draft.handoff.reason, "summary": draft.handoff.summary,
            "requirements": draft.requirements.model_dump(),
            "missing_information": draft.handoff.missing_information,
            "conversation_id": conversation_id, "prospect_id": prospect.id,
            "reply_to_customer": prospect.email,
            "status": "pending_manual_dispatch", "sent": False,
            "customer_automation_paused_recommendation": True,
        }
    return {
        "preview_id": f"{mode}:{conversation_id or outbox_id}:1",
        "kind": mode, "prospect_id": prospect.id, "company": company.name,
        "company_id": company.id,
        "conversation_id": conversation_id, "original_outbox_id": outbox_id,
        "subject": subject, "body": draft.body + "\n\n" + signature,
        "due_at": due.isoformat() if due else None,
        "maximum_followups": 1, "working_day_interval": 4,
        "review_notes": draft.review_notes, "status": "draft_review_only",
        "sending_enabled": False, "marketing_permission": "not_granted_by_this_draft",
        "scheduled": False,
        "requirements": draft.requirements.model_dump(), "handoff": handoff,
        "recommended_next_action": "human_takeover" if handoff else "review_customer_draft",
    }
