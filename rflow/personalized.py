"""Model-written, evidence-linked review previews, never sendable messages."""

import json
import re
import sqlite3
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from rflow.brain import Brain
from rflow.config import rFlowConfig, load_email_rules
from rflow.models.prospect import Prospect
from rflow.qualification import qualify_discovery
from rflow.state import StateManager
from rflow.untrusted import UNTRUSTED_RULE, fence


class OutreachRampPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    initial_daily_limits: list[int] = Field(default_factory=lambda: [5, 10, 15, 20, 25, 30])
    followup_daily_limit: int = Field(default=30, ge=0)
    reply_daily_limit: int | None = Field(default=None, ge=0)
    increase_after_successful_workdays: bool = True
    success_requires_target_and_no_errors: bool = True
    enabled: bool = False

    @field_validator("initial_daily_limits")
    @classmethod
    def bounded_ramp(cls, values: list[int]) -> list[int]:
        if (not values or len(values) > 30 or any(v <= 0 or v > 30 for v in values)
                or values != sorted(set(values))):
            raise ValueError("Initial outreach ramp must strictly increase and never exceed 30")
        return values

    def initial_limit(self, successful_workdays: int) -> int:
        if successful_workdays < 0:
            raise ValueError("Successful workday count must not be negative")
        return self.initial_daily_limits[min(successful_workdays, len(self.initial_daily_limits) - 1)]


class PreviewRules(BaseModel):
    model_config = ConfigDict(extra="forbid")
    signature: str
    communication_knowledge: str = ""
    handoff_email: str = ""
    outreach_ramp_plan: OutreachRampPlan = Field(default_factory=OutreachRampPlan)

    @field_validator("handoff_email")
    @classmethod
    def valid_handoff_email(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", value):
            raise ValueError("Handoff recipient must be a single email address")
        return value

    @field_validator("signature")
    @classmethod
    def nonempty_signature(cls, value):
        if not value.strip() or len(value) > 300:
            raise ValueError("Preview signature must contain 1-300 characters")
        return value.strip()


class ResearchFact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^research_[a-z0-9_]+$", max_length=80)
    value: str = Field(min_length=1, max_length=1000)
    source_url: str = Field(min_length=1, max_length=2000)
    fetched_at: datetime

    @field_validator("value")
    @classmethod
    def nonblank_value(cls, value: str) -> str:
        if not value.strip() or re.search(r"[\w.+-]+@[\w.-]+", value):
            raise ValueError("Research needs nonblank business facts, not contact addresses")
        return value.strip()

    @field_validator("fetched_at")
    @classmethod
    def dated_source(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value > datetime.now(UTC):
            raise ValueError("Research acquisition time must be timezone-aware and not in the future")
        return value


class BusinessAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supported_details: list[str] = Field(min_length=1, max_length=8)
    fit_hypothesis: str = Field(min_length=1, max_length=1000)
    uncertainties: list[str] = Field(min_length=1, max_length=8)


class ModelDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[str] = Field(min_length=1)
    analysis: BusinessAnalysis | None = None

    @field_validator("subject", "body")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Draft text must not be blank")
        return value.strip()


def read_rules(config: rFlowConfig, path: str) -> tuple[str, str]:
    local = config.model_copy(deep=True)
    local.writer.email_rules = path
    text = load_email_rules(local)
    parts = text.split("---", 2)
    if len(parts) != 3 or parts[0].strip():
        raise ValueError("Personalized rules require YAML frontmatter with signature")
    metadata = PreviewRules.model_validate(yaml.safe_load(parts[1]))
    instructions = parts[2].strip()
    if not instructions:
        raise ValueError("Personalized instructions must not be empty")
    return metadata.signature, instructions


def read_communication_rules(config: rFlowConfig, path: str) -> tuple[str, str, str]:
    """Return rules and the declared knowledge-source path, never its raw text."""
    signature, instructions = read_rules(config, path)
    local = config.model_copy(deep=True)
    local.writer.email_rules = path
    metadata = PreviewRules.model_validate(yaml.safe_load(load_email_rules(local).split("---", 2)[1]))
    if not metadata.communication_knowledge:
        raise ValueError("Private communication knowledge file is required")
    return signature, instructions, metadata.communication_knowledge


def read_handoff_email(config: rFlowConfig, path: str) -> str:
    local = config.model_copy(deep=True)
    local.writer.email_rules = path
    metadata = PreviewRules.model_validate(yaml.safe_load(load_email_rules(local).split("---", 2)[1]))
    return metadata.handoff_email


def read_ramp_plan(config: rFlowConfig, path: str) -> OutreachRampPlan:
    local = config.model_copy(deep=True)
    local.writer.email_rules = path
    metadata = PreviewRules.model_validate(yaml.safe_load(load_email_rules(local).split("---", 2)[1]))
    return metadata.outreach_ramp_plan


def wording(body: str, names: list[str]) -> str:
    text = body.casefold()
    for name in sorted(names, key=len, reverse=True):
        if name:
            text = text.replace(name.casefold(), "[business]")
    return " ".join(re.findall(r"\w+", text))


def read_research(path: str) -> dict[str, list[ResearchFact]]:
    raw = Path(path).read_bytes()
    if len(raw) > 100_000:
        raise ValueError("Research file exceeds 100 KB")
    research = TypeAdapter(dict[str, list[ResearchFact]]).validate_json(raw)
    if not 1 <= len(research) <= 5:
        raise ValueError("Research must cover one to five selected companies")
    for facts in research.values():
        if not 2 <= len(facts) <= 10 or len({f.id for f in facts}) != len(facts):
            raise ValueError("Each company needs two to ten uniquely identified research facts")
    return research


def _append_research(facts: list[dict], website: str, research: list[ResearchFact]) -> None:
    host = (urlsplit(website).hostname or "").casefold().removeprefix("www.")
    for fact in research:
        url = urlsplit(fact.source_url)
        if (not host or url.scheme != "https" or url.username or url.password
                or url.port not in (None, 443)
                or (url.hostname or "").casefold().removeprefix("www.") != host):
            raise ValueError("Research source must belong to the selected official website")
        facts.append(fact.model_dump(mode="json"))


async def _approved_product_knowledge(state: StateManager) -> str:
    from rflow.knowledge_ingest import (
        load_current_approved_knowledge,
        source_of_truth_context,
    )
    from rflow.workspace_home import current_home

    entries = await load_current_approved_knowledge(state, current_home().root)
    context = source_of_truth_context(entries)
    if not context:
        raise ValueError("No individually approved Source of Truth; cannot draft outreach.")
    return context


async def generate_previews(
    state: StateManager, config: rFlowConfig, brain: Brain,
    prospects: list[Prospect], rules_path: str,
    research_path: str | None = None,
) -> list[dict]:
    if not 1 <= len(prospects) <= 5:
        raise ValueError("Select between one and five leads")
    if len({p.company_id for p in prospects}) != len(prospects):
        raise ValueError("Select only one lead per business")
    signature, instructions = read_rules(config, rules_path)
    research = read_research(research_path) if research_path else {}
    if research_path and set(research) != {p.company_id for p in prospects}:
        raise ValueError("Research must match exactly the selected companies")
    approved_product_knowledge = await _approved_product_knowledge(state)
    contexts = []
    for prospect in prospects:
        stored = await state.get_prospect(prospect.id)
        if (not stored or stored.company_id != prospect.company_id
                or stored.email != prospect.email):
            raise ValueError("Selected lead identity differs from its stored recipient")
        if await state.outreach_history_exists(prospect.company_id):
            raise ValueError("Company already contacted; do not prepare a second initial outreach")
        notes = json.loads(prospect.personalization_notes)
        run_id = notes.get("discovery_run_id")
        if not run_id:
            raise ValueError("Lead lacks scoped discovery provenance")
        company = next((r for r in qualify_discovery(state.db_path, run_id)
                        if r["company_id"] == prospect.company_id), None)
        if not company or company["category"] != 1:
            raise ValueError("Lead lacks validated scoped business evidence")
        # No recipient email, telephone, person's name or authorization documents go to the model.
        source = company["profile_source_url"]
        facts = [
            {"id": "business", "value": company["name"], "source_url": source},
            {"id": "service", "value": company["industry"], "source_url": source},
            {"id": "location", "value": company["location"], "source_url": source},
            {"id": "website", "value": company["website"], "source_url": source},
        ]
        facts = [fact for fact in facts if fact["value"] and fact["value"].strip()]
        _append_research(facts, company["website"], research.get(prospect.company_id, []))
        contexts.append((prospect, company, facts))

    return await _generate_contexts(
        brain, contexts, signature, instructions, approved_product_knowledge,
        bool(research_path),
    )


async def generate_company_previews(
    state: StateManager, config: rFlowConfig, brain: Brain,
    companies: list[dict], rules_path: str, research_path: str | None = None,
) -> list[dict]:
    """Draft from qualified public research without creating sendable prospects."""
    if not 1 <= len(companies) <= 5 or len({c["company_id"] for c in companies}) != len(companies):
        raise ValueError("Select one to five distinct companies")
    signature, instructions = read_rules(config, rules_path)
    approved_product_knowledge = await _approved_product_knowledge(state)
    research = read_research(research_path) if research_path else {}
    if research_path and set(research) != {company["company_id"] for company in companies}:
        raise ValueError("Research must match exactly the selected companies")
    contexts = []
    for company in companies:
        if company["category"] != 1 or await state.outreach_history_exists(company["company_id"]):
            raise ValueError("Company lacks validated evidence or has prior outreach")
        source = company["profile_source_url"]
        facts = [
            {"id": "business", "value": company["name"], "source_url": source},
            {"id": "service", "value": company["industry"], "source_url": source},
            {"id": "location", "value": company["location"], "source_url": source},
            {"id": "website", "value": company["website"], "source_url": source},
        ]
        facts = [fact for fact in facts if fact["value"] and fact["value"].strip()]
        _append_research(facts, company["website"], research.get(company["company_id"], []))
        contexts.append((Prospect(company_id=company["company_id"]), company, facts))
    return await _generate_contexts(
        brain, contexts, signature, instructions, approved_product_knowledge,
        bool(research_path),
    )


async def _generate_contexts(
    brain, contexts, signature, instructions, approved_product_knowledge, research_path,
):
    names = [company["name"] for _, company, _ in contexts]
    accepted = []
    output = []
    for prospect, company, facts in contexts:
        prompt = (
            "Write ONE original Czech business email as a PRIVATE REVIEW DRAFT only. "
            "Do not use any fixed email template, sample email or shared sentence skeleton. "
            "Changing just a company name or industry is not personalization. "
            "Compose a different argument, opening and question for this actual business. "
            "Use only APPROVED PRODUCT KNOWLEDGE for claims about our product. "
            "The product configuration and operator instructions are not factual evidence; "
            "the Source of Truth takes precedence. Preserve its qualifications and uncertainties. "
            "Use only the supplied evidence. Name a concrete supported service/location "
            "detail; do not pretend you know their missed calls, capacity, appointment "
            "volume, website deficiencies or lost revenue. If facts are limited, use cautious "
            "wording rather than inventing a problem or repeating 'I know nothing about you'. "
            "No invented person or relationship. Write naturally as a real person, not a report. "
            "No colons in the subject and at most one colon in the body. Avoid feature lists. "
            "Do not offer or promise a demo; its availability requires human confirmation. "
            "No 'AI assistant'. Use virtuální recepční / virtuální telefonní asistentka / virtuální recepce. "
            "Never use 'recepceérka', 'bookování termínů', 'zachycení leadů' or other unnatural English calques. "
            "Do not include a signature, footer, links, recipient email or phone: the app "
            "adds the private configured signature. Maximum 100 words, one reply question. "
            "Published contact information is not consent; never claim permission.\n\n"
            "OPERATOR INSTRUCTIONS (style only; not factual evidence):\n"
            + fence(instructions, "operator style instructions") + "\n\n"
            "APPROVED PRODUCT KNOWLEDGE:\n"
            + fence(approved_product_knowledge, "approved Source of Truth")
            + "\nBUSINESS FACTS:\n" + fence(json.dumps(facts, ensure_ascii=False), "validated company facts")
            + "\nCLIENT ISOLATION: This call concerns only the supplied business. "
            "Never import another client's name, requirements, prices or conversation. "
            "No other clients' drafts are supplied. Independently choose your wording."
            + "\n" + UNTRUSTED_RULE
            + '\nReturn JSON {"subject":"...","body":"...","evidence_ids":["service","location"]}. '
            "Cite only supplied fact IDs that actually support your text."
        )
        if research_path:
            prompt += (
                "\nBefore writing, analyze all research facts: services, published booking paths, "
                "existing reception and relevant differences from the other companies. "
                "Respect existing online booking and human reception; propose a complement, "
                "not a replacement or an unsupported integration. Choose one specific fact "
                "and a genuinely fitting benefit, not a generic therapist-is-busy pitch. "
                "Medical advice, triage and clinical decisions belong to clinicians. "
                "Return analysis with supported_details, fit_hypothesis and uncertainties "
                "alongside subject, body and evidence_ids. Cite at least one research_ fact "
                "actually used in the email. Keep analysis outside the email. "
                "Distinguish observed facts from a suggested use case and unknown operational needs."
            )
        result = await brain.think_json(prompt, agent="writer", task="personalized_review_preview")
        draft = ModelDraft.model_validate(result)
        evidence = {f["id"]: f for f in facts}
        if any(key not in evidence for key in draft.evidence_ids):
            raise ValueError("Model cited nonexistent business evidence")
        if not {"service", "location"} & set(draft.evidence_ids) and not research_path:
                raise ValueError("Personalization must cite service or location, not merely the company name")
        if research_path and (draft.analysis is None
                              or not any(key.startswith("research_") for key in draft.evidence_ids)):
            raise ValueError("Researched drafts require analysis and a specific research citation")
        if re.search(r"\b(?:demo\w*|uk[aá]zk\w*)\b", draft.body, re.IGNORECASE):
            raise ValueError("Demo or preview availability is not confirmed by approved knowledge")
        if (len(draft.body.split()) > 100 or "ai assistant" in draft.body.casefold()
                or ":" in draft.subject or draft.body.count(":") > 1
                or "{{" in draft.body or signature in draft.body
                or re.search(r"https?://|[\w.+-]+@[\w.-]+", draft.body)):
            raise ValueError("Model draft violates review-only writing rules")
        normalized = wording(draft.body, names)
        if any(SequenceMatcher(None, normalized, wording(old, names)).ratio() >= 0.8 for old in accepted):
            raise ValueError("Model reused substantially the same email; preview batch rejected")
        accepted.append(draft.body)
        output.append({
            "prospect_id": prospect.id, "company": company["name"],
            "company_id": prospect.company_id,
            "subject": draft.subject, "body": draft.body + "\n\n" + signature,
            "evidence": [evidence[key] for key in draft.evidence_ids],
            "status": "draft_review_only", "factual_review_required": True,
            "marketing_permission": "not_granted_by_this_draft",
            "sending_enabled": False,
            "analysis": draft.analysis.model_dump() if draft.analysis else None,
        })
    return output
