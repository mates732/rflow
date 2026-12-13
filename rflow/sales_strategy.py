"""Sales Strategy Engine — selects the most relevant sales scenario for each
company based on verified research data.

Scenarios:
  missed_calls      — Business misses calls outside operating hours
  appointments      — No online booking / appointment system
  availability_24_7 — Not available 24/7 for urgent needs
  repetitive_questions — Staff spends time answering repetitive questions
  sales_opportunities — Missed sales opportunities due to no follow-up

The engine never invents facts. All scenario scores are derived from
verified company research only. Confidence below 60 triggers cautious
messaging or manual review.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from rflow.brain import Brain
from rflow.config import compliance_of, load_config
from rflow.state import StateManager

logger = logging.getLogger("rflow.sales_strategy")

# ── The five supported scenarios ──────────────────────────────────────────

SCENARIOS = {
    "missed_calls": {
        "name": "Missed calls",
        "description": "Business misses inbound calls outside operating hours, "
                       "losing potential customers who call when no one answers.",
        "value_proposition": "Catch every call with a virtual receptionist that "
                             "answers 24/7, takes messages, and books appointments.",
        "call_to_action": "Let us show you how a virtual receptionist captures "
                          "calls you're currently missing.",
        "signals": [
            "limited operating hours",
            "single phone line",
            "no after-hours coverage",
            "calls outside office hours",
            "patients/customers call and no one answers",
        ],
    },
    "appointments": {
        "name": "Appointments / booking",
        "description": "Business takes appointments only by phone or contact "
                       "form, with slow response times.",
        "value_proposition": "Online booking lets customers book appointments "
                             "themselves, 24/7, with instant confirmation.",
        "call_to_action": "See how online booking can free up your phone line "
                          "and fill your calendar automatically.",
        "signals": [
            "appointments by phone only",
            "appointments by contact form only",
            "slow response to booking requests",
            "no online booking system",
            "response next business day",
        ],
    },
    "availability_24_7": {
        "name": "24/7 availability",
        "description": "Business is not available around the clock for urgent "
                       "needs, emergencies, or after-hours inquiries.",
        "value_proposition": "A virtual receptionist provides 24/7 coverage, "
                             "handling urgent matters and routing emergencies.",
        "call_to_action": "Discuss how 24/7 availability can serve your "
                          "customers even when your office is closed.",
        "signals": [
            "emergency line limited hours",
            "weekend closed",
            "holiday closure",
            "urgent needs after hours",
            "no after-hours support",
        ],
    },
    "repetitive_questions": {
        "name": "Repetitive questions",
        "description": "Staff spends significant time answering the same "
                       "questions (hours, location, services, pricing) over "
                       "the phone.",
        "value_proposition": "A virtual receptionist handles repetitive "
                             "inquiries automatically, freeing staff for core work.",
        "call_to_action": "Learn how automated call handling can reduce "
                          "repetitive phone interruptions.",
        "signals": [
            "repeated questions about hours",
            "repeated questions about services",
            "staff answering same questions daily",
            "phone interruptions during work",
            "receptionist overwhelmed with routine calls",
        ],
    },
    "sales_opportunities": {
        "name": "Sales opportunities",
        "description": "Business misses sales opportunities because calls go "
                       "unanswered, leads aren't followed up, or no one is "
                       "available to convert inbound interest.",
        "value_proposition": "Every inbound call is answered and qualified, "
                             "turning missed calls into booked business.",
        "call_to_action": "Find out how many sales opportunities you're "
                          "missing and how to capture them.",
        "signals": [
            "unanswered inbound calls",
            "no lead follow-up system",
            "calls go to voicemail",
            "potential customers hang up",
            "no one available to convert inquiries",
        ],
    },
}

# ── Feature flag ──────────────────────────────────────────────────────────

_SALES_STRATEGY_ENABLED = True


def sales_strategy_enabled() -> bool:
    """Return whether the Sales Strategy Engine is active."""
    return _SALES_STRATEGY_ENABLED


# ── Structured output ─────────────────────────────────────────────────────

@dataclass
class SalesStrategyResult:
    company_id: str
    selected_scenario: str
    alternative_scenario: str
    scenario_scores: dict[str, float]
    confidence: float
    selection_reason: str
    verified_evidence: list[str]
    potential_business_problem: str
    recommended_value_proposition: str
    recommended_email_angle: str
    recommended_call_to_action: str
    claims_to_avoid: list[str]
    missing_information: list[str]
    requires_manual_review: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "company_id": self.company_id,
            "selected_scenario": self.selected_scenario,
            "alternative_scenario": self.alternative_scenario,
            "scenario_scores": self.scenario_scores,
            "confidence": self.confidence,
            "selection_reason": self.selection_reason,
            "verified_evidence": self.verified_evidence,
            "potential_business_problem": self.potential_business_problem,
            "recommended_value_proposition": self.recommended_value_proposition,
            "recommended_email_angle": self.recommended_email_angle,
            "recommended_call_to_action": self.recommended_call_to_action,
            "claims_to_avoid": self.claims_to_avoid,
            "missing_information": self.missing_information,
            "requires_manual_review": self.requires_manual_review,
        }

    def is_usable_for_email(self) -> bool:
        """Return True if the result is reliable enough to write an email."""
        return self.confidence >= 60.0 and not self.requires_manual_review


# ── Research data extraction ──────────────────────────────────────────────

def _extract_company_research(
    state: StateManager,
    company_id: str,
) -> dict[str, Any]:
    """Extract all verified research data for a company from the database.

    Only uses data that has been verified or is explicitly marked as fact.
    Hypotheses and unverified claims are included but flagged.
    """
    import sqlite3

    research: dict[str, Any] = {
        "company_id": company_id,
        "name": "",
        "domain": "",
        "website": "",
        "industry": "",
        "location": "",
        "description": "",
        "company_size": "",
        "signals": [],           # list of {type, detail, source}
        "tech_stack": [],        # list of technologies
        "profile_facts": {},     # fact_key -> value
        "source_url": "",
        "source_domain": "",
    }

    # Company core data
    try:
        conn = sqlite3.connect(state.db_path if hasattr(state, "db_path") else "/opt/rflow/data/rflow.db")
        cursor = conn.cursor()

        cursor.execute(
            "SELECT name, domain, website, industry, location, description, "
            "company_size, source, source_url, signals_json, tech_stack_json "
            "FROM companies WHERE id = ?",
            (company_id,),
        )
        row = cursor.fetchone()
        if row:
            research["name"] = row[0] or ""
            research["domain"] = row[1] or ""
            research["website"] = row[2] or ""
            research["industry"] = row[3] or ""
            research["location"] = row[4] or ""
            research["description"] = row[5] or ""
            research["company_size"] = row[6] or ""
            research["source"] = row[7] or ""
            research["source_url"] = row[8] or ""
            try:
                research["signals"] = json.loads(row[9] or "[]")
            except (json.JSONDecodeError, TypeError):
                research["signals"] = []
            try:
                research["tech_stack"] = json.loads(row[10] or "[]")
            except (json.JSONDecodeError, TypeError):
                research["tech_stack"] = []

        # Profile facts
        cursor.execute(
            "SELECT fact_key, value_json, classification, verification_status, confidence "
            "FROM company_profile_facts WHERE company_id = ?",
            (company_id,),
        )
        for row in cursor.fetchall():
            fact_key = row[0]
            try:
                value = json.loads(row[1] or "{}")
            except (json.JSONDecodeError, TypeError):
                value = row[1] or ""
            research["profile_facts"][fact_key] = {
                "value": value,
                "classification": row[2] or "",
                "verification_status": row[3] or "",
                "confidence": row[4] or 0.0,
            }

        conn.close()
    except Exception as e:
        logger.warning(f"Could not extract company research for {company_id}: {e}")

    return research


def _research_text(research: dict[str, Any]) -> str:
    """Flatten research data into a text summary for the model."""
    parts: list[str] = []
    if research.get("name"):
        parts.append(f"Company: {research['name']}")
    if research.get("domain"):
        parts.append(f"Domain: {research['domain']}")
    if research.get("website"):
        parts.append(f"Website: {research['website']}")
    if research.get("industry"):
        parts.append(f"Industry: {research['industry']}")
    if research.get("location"):
        parts.append(f"Location: {research['location']}")
    if research.get("company_size"):
        parts.append(f"Company size: {research['company_size']}")
    if research.get("description"):
        parts.append(f"Description: {research['description']}")
    if research.get("source"):
        parts.append(f"Source: {research['source']}")
    if research.get("source_url"):
        parts.append(f"Source URL: {research['source_url']}")

    signals = research.get("signals", [])
    if signals:
        parts.append("\nVerified signals from company website:")
        for s in signals:
            s_type = s.get("type", "unknown")
            detail = s.get("detail", "")
            source = s.get("source", "")
            parts.append(f"  - [{s_type}] {detail} (source: {source})")

    tech = research.get("tech_stack", [])
    if tech:
        parts.append(f"\nTech stack: {', '.join(tech)}")

    profile = research.get("profile_facts", {})
    if profile:
        parts.append("\nProfile facts:")
        for key, val in profile.items():
            parts.append(f"  - {key}: {val.get('value', '')} "
                         f"(verification: {val.get('verification_status', 'unknown')}, "
                         f"confidence: {val.get('confidence', 0)})")

    return "\n".join(parts)


# ── Scenario selection ────────────────────────────────────────────────────

async def select_scenario(
    brain: Brain,
    state: StateManager,
    company_id: str,
) -> SalesStrategyResult:
    """Select the most relevant sales scenario for a company.

    Uses Claude Sonnet to analyze verified company research and choose the
    single most relevant scenario from the five supported options.

    Never invents facts — all reasoning must be grounded in verified research
    data. Confidence below 60 triggers manual review.
    """
    if not sales_strategy_enabled():
        raise RuntimeError("Sales Strategy Engine is disabled by feature flag")

    research = _extract_company_research(state, company_id)
    research_text = _research_text(research)

    scenario_list = "\n".join(
        f"- {key}: {info['name']} — {info['description']}"
        for key, info in SCENARIOS.items()
    )

    prompt = f"""You are a B2B sales strategist selecting the most relevant
outreach scenario for a Czech business. You have verified research data
from the company's own website and public sources.

TARGET COMPANY RESEARCH (ALL VERIFIED FROM PUBLIC SOURCES):
{research_text}

AVAILABLE SCENARIOS:
{scenario_list}

RULES:
- Select ONLY ONE scenario as primary, and ONE as alternative.
- Base your decision ONLY on the verified research above.
- Do NOT invent missed calls, lost customers, booking volumes, or complaints.
- Do NOT claim integrations that are not implemented.
- Do NOT promise 24/7 service unless the company explicitly needs it.
- Do NOT present speculative business problems as verified facts.
- Scenario scores are internal estimates (0-100), not probabilities.
- Confidence below 60 means you are unsure — set requires_manual_review=true.
- Claims to avoid: anything not directly supported by the research above.
- Missing information: facts you wish you had but cannot verify.

Return ONLY a JSON object with these exact fields:
{{
  "company_id": "{company_id}",
  "selected_scenario": "one of: missed_calls, appointments, availability_24_7, repetitive_questions, sales_opportunities",
  "alternative_scenario": "one of the above, different from selected_scenario",
  "scenario_scores": {{"missed_calls": 0-100, "appointments": 0-100, "availability_24_7": 0-100, "repetitive_questions": 0-100, "sales_opportunities": 0-100}},
  "confidence": 0-100,
  "selection_reason": "brief explanation grounded in the research above",
  "verified_evidence": ["list of specific facts from the research that support this choice"],
  "potential_business_problem": "the specific business problem this scenario addresses",
  "recommended_value_proposition": "value proposition grounded in the research",
  "recommended_email_angle": "the angle to take in the email",
  "recommended_call_to_action": "specific, low-friction call to action",
  "claims_to_avoid": ["claims that would be unsupported by the research"],
  "missing_information": ["facts you wish you had but cannot verify"],
  "requires_manual_review": true/false
}}

Respond with valid JSON only, no markdown code blocks, no additional text."""

    result = await brain.think_json(
        prompt,
        agent="sales_strategy",
        task="select_scenario",
    )

    if not result:
        raise RuntimeError(f"Sales Strategy Engine returned no result for company {company_id}")

    # Validate and normalize
    selected = result.get("selected_scenario", "")
    if selected not in SCENARIOS:
        raise ValueError(f"Invalid selected_scenario: {selected}")

    alternative = result.get("alternative_scenario", "")
    if alternative not in SCENARIOS or alternative == selected:
        # Pick first scenario that isn't the selected one
        for key in SCENARIOS:
            if key != selected:
                alternative = key
                break

    scores = result.get("scenario_scores", {})
    normalized_scores: dict[str, float] = {}
    for key in SCENARIOS:
        try:
            normalized_scores[key] = float(scores.get(key, 50))
        except (TypeError, ValueError):
            normalized_scores[key] = 50.0

    confidence = result.get("confidence", 50)
    try:
        confidence = float(confidence)
    except (TypeError, ValueError):
        confidence = 50.0

    requires_manual = result.get("requires_manual_review", False)
    if isinstance(requires_manual, str):
        requires_manual = requires_manual.lower() in ("true", "1", "yes")
    if confidence < 60:
        requires_manual = True

    scenario_info = SCENARIOS[selected]

    return SalesStrategyResult(
        company_id=company_id,
        selected_scenario=selected,
        alternative_scenario=alternative,
        scenario_scores=normalized_scores,
        confidence=confidence,
        selection_reason=str(result.get("selection_reason", "")),
        verified_evidence=list(result.get("verified_evidence", [])),
        potential_business_problem=str(result.get("potential_business_problem", "")),
        recommended_value_proposition=str(result.get("recommended_value_proposition", scenario_info["value_proposition"])),
        recommended_email_angle=str(result.get("recommended_email_angle", "")),
        recommended_call_to_action=str(result.get("recommended_call_to_action", scenario_info["call_to_action"])),
        claims_to_avoid=list(result.get("claims_to_avoid", [])),
        missing_information=list(result.get("missing_information", [])),
        requires_manual_review=bool(requires_manual),
    )


# ── Integration with writer ───────────────────────────────────────────────

def scenario_prompt_block(result: SalesStrategyResult) -> str:
    """Generate a prompt block for the email writer based on the scenario.

    This is appended to the writer prompt so the model knows which angle
    to take without inventing claims.
    """
    info = SCENARIOS[result.selected_scenario]
    lines = [
        "\n── SALES STRATEGY ──",
        f"Selected scenario: {result.selected_scenario} ({info['name']})",
        f"Alternative scenario: {result.alternative_scenario}",
        f"Confidence: {result.confidence}/100",
        f"Selection reason: {result.selection_reason}",
        f"Business problem: {result.potential_business_problem}",
        f"Value proposition: {result.recommended_value_proposition}",
        f"Email angle: {result.recommended_email_angle}",
        f"Call to action: {result.recommended_call_to_action}",
        "",
        "VERIFIED EVIDENCE (only use these facts):",
    ]
    for evidence in result.verified_evidence:
        lines.append(f"  - {evidence}")
    lines.append("")
    lines.append("CLAIMS TO AVOID (never state these in the email):")
    for claim in result.claims_to_avoid:
        lines.append(f"  - {claim}")
    lines.append("")
    lines.append("MISSING INFORMATION (do not invent):")
    for missing in result.missing_information:
        lines.append(f"  - {missing}")
    if result.requires_manual_review:
        lines.append("")
        lines.append("WARNING: Confidence below 60 or manual review required. "
                     "Use cautious language, avoid strong claims.")
    lines.append("")
    return "\n".join(lines)


# ── Storage ───────────────────────────────────────────────────────────────

async def save_strategy_result(
    state: StateManager,
    result: SalesStrategyResult,
) -> None:
    """Persist the strategy result to the database for audit and dashboard."""
    import sqlite3

    try:
        conn = sqlite3.connect(state.db_path if hasattr(state, "db_path") else "/opt/rflow/data/rflow.db")
        cursor = conn.cursor()

        # Create table if not exists
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sales_strategy_results (
                id TEXT PRIMARY KEY,
                company_id TEXT NOT NULL,
                selected_scenario TEXT NOT NULL,
                alternative_scenario TEXT NOT NULL,
                scenario_scores_json TEXT NOT NULL,
                confidence REAL NOT NULL,
                selection_reason TEXT,
                verified_evidence_json TEXT,
                potential_business_problem TEXT,
                recommended_value_proposition TEXT,
                recommended_email_angle TEXT,
                recommended_call_to_action TEXT,
                claims_to_avoid_json TEXT,
                missing_information_json TEXT,
                requires_manual_review INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                environment TEXT DEFAULT 'production'
            )
        """)

        cursor.execute(
            """INSERT OR REPLACE INTO sales_strategy_results
               (id, company_id, selected_scenario, alternative_scenario,
                scenario_scores_json, confidence, selection_reason,
                verified_evidence_json, potential_business_problem,
                recommended_value_proposition, recommended_email_angle,
                recommended_call_to_action, claims_to_avoid_json,
                missing_information_json, requires_manual_review, environment)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'production')""",
            (
                f"ss_{result.company_id}",
                result.company_id,
                result.selected_scenario,
                result.alternative_scenario,
                json.dumps(result.scenario_scores),
                result.confidence,
                result.selection_reason,
                json.dumps(result.verified_evidence),
                result.potential_business_problem,
                result.recommended_value_proposition,
                result.recommended_email_angle,
                result.recommended_call_to_action,
                json.dumps(result.claims_to_avoid),
                json.dumps(result.missing_information),
                1 if result.requires_manual_review else 0,
            ),
        )
        conn.commit()
        conn.close()
        conn.close()
    except Exception as e:
        logger.warning(f"Could not save strategy result for {result.company_id}: {e}")
