"""Traceable, operator-reviewed ingestion of local product knowledge.

Supports SOURCE_OF_TRUTH.md with claim classification per Section 18:
- Confirmed Information (18.1) — May be communicated as fact
- Conditional Capability (18.2) — Must be communicated conditionally
- Strategic Aspiration (18.3) — Must be presented as direction/ambition
- Requires Human Confirmation (18.4) — Must not be filled with guesses
"""

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from enum import Enum

STAGEABLE_SOURCE = "skills/communication_knowledge.local.md"
SOURCE_OF_TRUTH_SOURCE = "docs/SOURCE_OF_TRUTH.md"
STAGEABLE_SOURCES = (STAGEABLE_SOURCE, SOURCE_OF_TRUTH_SOURCE)
SOURCE_OF_TRUTH_PROMPT_RULE = (
    "docs/SOURCE_OF_TRUTH.md is not automatically approved for customer replies. "
    "Use only its excerpts that have been individually reviewed, verified, and "
    "approved in the knowledge database. Preserve every qualification, uncertainty, "
    "limitation, or escalation instruction in those approved excerpts. "
    "The unverified skills/product_knowledge.md and skills/competitive_intel.md "
    "are never evidence. Answer only when approved knowledge fully supports the "
    "requested details; otherwise hand the case to a person."
)

# Section 18 claim classification
class ClaimClassification(Enum):
    CONFIRMED = "confirmed"                    # Section 18.1
    CONDITIONAL = "conditional"                # Section 18.2
    ASPIRATION = "aspiration"                  # Section 18.3
    REQUIRES_HUMAN = "requires_human"          # Section 18.4
    UNKNOWN = "unknown"

# Sections that are candidates for customer-facing knowledge
_SOURCE_OF_TRUTH_CANDIDATE_SECTIONS = frozenset({
    "Produkt a přizpůsobení",
    "Dvě možné formy spolupráce",
    "2. Company Identity",
    "2.1 Basic Information",
    "2.2 What We Are",
    "2.3 What We Are Not",
    "3. Mission",
    "4. Vision",
    "4.1 rBoard",
    "5. Values and Principles",
    "5.1 Reliability",
    "5.2 Professionalism",
    "5.3 Personal Approach",
    "5.4 Accessibility",
    "5.5 Quality and Craftsmanship",
    "5.6 Long-Term Thinking",
    "5.7 Innovation",
    "6. Products and Services",
    "6.1 Virtual Assistants",
    "6.2 Telephone Assistants",
    "6.3 Orchestrators",
    "6.4 Integrations and Automation",
    "6.5 Websites and Custom Digital Projects",
    "7. Our Customers",
    "7.1 No Artificial Market Limit",
    "7.2 Industries",
    "7.3 Decision-Makers",
    "7.4 Geographic Scope",
    "8. Customer Value",
    "9. Delivery and Implementation",
    "9.1 Basic Virtual Assistant Deployment",
    "9.2 Custom Projects",
    "9.3 Quality",
    "10. Support and Long-Term Cooperation",
    "11. Commercial Philosophy",
    "11.1 Recurring Revenue",
    "11.2 Prepaid Alternative",
    "11.3 Pricing",
    "11.4 One-Time Projects",
    "12. Ideal Customer Relationship",
    "13. Brand Personality",
    "14. Communication Rules",
    "14.1 Language",
    "14.2 Tone",
    "14.3 Honesty",
    "14.4 Sales Philosophy",
    "14.5 Founder Representation",
    "15. Escalation to Alex",
    "16. Security, Privacy, and Governance",
    "17. Rules for rFlow and Autonomous Agents",
    "17.1 Core Principles",
    "17.2 Evidence Classification",
    "17.3 Outreach",
    "17.4 Reply Handling",
    "17.5 Autonomy and Safety",
    "18. Claims and Commitments Policy",
    "18.1 Confirmed Information",
    "18.2 Conditional Capability",
    "18.3 Strategic Aspiration",
    "18.4 Requires Human Confirmation",
    "19. What We Want Customers to Say",
    "20. Final Operating Principles",
    "21. Unresolved Information Register",
    "22. Document Governance",
})

# Knowledge categories for storage
KNOWLEDGE_CATEGORIES = (
    "company_overview",
    "products_services",
    "assistant_capabilities",
    "target_customers",
    "implementation",
    "pricing",
    "cooperation_process",
    "commercial_conditions",
    "common_questions",
    "objections",
    "restrictions",
    "human_handoff",
    "communication_rules",
    "escalation_rules",
    "security_governance",
    "agent_rules",
    "claims_policy",
)

SOURCE_AUDIT = (
    {
        "path": "skills/product_knowledge.md",
        "status": "needs_corroboration",
        "reason": "Training-derived product claims have no source links or review date.",
    },
    {
        "path": "skills/competitive_intel.md",
        "status": "excluded_unverified_claims",
        "reason": "Contains uncited comparisons and explicit category-level inferences.",
    },
    {
        "path": "skills/email_frameworks.md",
        "status": "excluded_not_product_facts",
        "reason": "Contains outreach guidance and market statistics without citations.",
    },
    {
        "path": "skills/email_rules.md",
        "status": "excluded_private_operating_rules",
        "reason": "Contains sender configuration and campaign instructions, not product facts.",
    },
    {
        "path": "skills/objection_handling.md",
        "status": "excluded_generic_templates",
        "reason": "Contains generic advice and example claims that are not verified product facts.",
    },
    {
        "path": STAGEABLE_SOURCE,
        "status": "operator_supplied_unverified",
        "reason": "Can be staged individually; no independently verified source date is recorded.",
    },
    {
        "path": SOURCE_OF_TRUTH_SOURCE,
        "status": "candidate_source_pending_review",
        "reason": "Relevant excerpts can be staged, but are never approved automatically.",
    },
)

MISSING_BUSINESS_INFORMATION = (
    "service packages and exact inclusions",
    "recurring fees and payment terms",
    "confirmed technical limits and supported integrations",
    "implementation timelines",
    "support and maintenance conditions",
    "contract, cancellation, and refund terms",
    "prepaid credit minimum, rates, validity, usage, refunds, top-ups, and payment terms",
    "approved negotiation and discount limits",
    "confirmed demo availability and access method",
    "permission to publish customer-specific references",
    "product packages, inclusions, and limitations",
)

_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE = re.compile(
    r"(?<!\w)(?:\+\d[\d\s()./-]{6,}\d|\(\d{2,4}\)[\d\s()./-]{5,}\d)(?!\w)"
)
_FENCE = re.compile(r"^\s*(```|~~~)")
_WORDS = re.compile(r"[^\W_]{3,}", re.UNICODE)
_CZECH_STOPWORDS = frozenset({"dobrý", "den", "co"})
_CZECH_SUFFIXES = (
    "ujete", "ujeme", "ěte", "ete", "eme", "íte", "íme", "áte", "áme",
    "ají", "ějí", "ují",
)

# Section 18 classification markers in content
_CLASSIFICATION_MARKERS = {
    ClaimClassification.CONFIRMED: (
        "confirmed information",
        "explicitly established",
        "may be communicated as fact",
        "we are",
        "we build",
        "we provide",
        "our mission",
        "our vision",
        "our value",
        "motto",
    ),
    ClaimClassification.CONDITIONAL: (
        "conditional capability",
        "depending on configuration",
        "must be communicated conditionally",
        "we can evaluate",
        "we can connect",
        "can be delivered depending",
        "may be suitable",
        "evaluate connecting",
    ),
    ClaimClassification.ASPIRATION: (
        "strategic aspiration",
        "long-term vision",
        "long-term direction includes",
        "planned or desired future",
        "ambition",
        "intended direction",
        "roadmap",
        "vision includes",
    ),
    ClaimClassification.REQUIRES_HUMAN: (
        "requires human confirmation",
        "must not fill these gaps",
        "refer the question to maty",
        "escalate to maty",
        "not established or approved",
        "exact pricing",
        "discounts",
        "contract terms",
        "legal details",
        "guaranteed delivery",
        "service-level agreements",
        "unverified integration",
        "unverified integrations",
        "exact language coverage",
        "customer-specific technical commitments",
        "legal entity",
        "registration details",
        "registered address",
        "setup fees",
        "recurring fees",
        "prepaid rates",
        "contract durations",
        "cancellation",
        "payment terms",
        "availability guarantees",
        "response times",
        "support hours",
        "supported countries",
        "operators",
        "sim requirements",
        "verified language coverage",
        "implemented and verified integrations",
        "security architecture",
        "data-processing documentation",
        "privacy policy",
        "retention periods",
        "data-processing terms",
        "rboard",
        "implementation status",
        "customer references",
        "case studies",
        "product packages",
        "gdpr",
        "data protection",
    ),
}


def _read_stageable_source(
    root: Path, source_path: str = STAGEABLE_SOURCE,
) -> tuple[str, str]:
    if source_path not in STAGEABLE_SOURCES:
        raise ValueError("knowledge source isn't allowlisted")
    root = Path(root).resolve()
    path = root / source_path
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f"knowledge source is unavailable: {source_path}")
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("knowledge source escapes the project root")
    text = resolved.read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _category(section: str) -> str:
    """Map section heading to knowledge category."""
    lowered = section.casefold()
    if any(word in lowered for word in ("price", "cost", "cena", "fee", "payment", "pricing")):
        return "pricing"
    if any(word in lowered for word in ("integration", "connect", "api", "technical limit")):
        return "technical_issue"
    if any(word in lowered for word in ("support", "maintenance", "spolupr", "cooperation", "commercial")):
        return "cooperation_process"
    if any(word in lowered for word in ("product", "assistant", "capability", "feature", "virtual assistant", "orchestrator")):
        return "products_services"
    if any(word in lowered for word in ("customer", "target", "industry", "decision-maker", "geographic")):
        return "target_customers"
    if any(word in lowered for word in ("implementation", "delivery", "deployment", "timeline")):
        return "implementation"
    if any(word in lowered for word in ("communication", "tone", "language", "vyk", "honesty", "sales")):
        return "communication_rules"
    if any(word in lowered for word in ("escalation", "maty", "handoff")):
        return "human_handoff"
    if any(word in lowered for word in ("security", "privacy", "governance", "permission")):
        return "security_governance"
    if any(word in lowered for word in ("agent", "autonomous", "rflow", "autonomy")):
        return "agent_rules"
    if any(word in lowered for word in ("claim", "commitment", "policy")):
        return "claims_policy"
    if any(word in lowered for word in ("objection", "námit")):
        return "objections"
    if any(word in lowered for word in ("restriction", "limitation", "must not", "never")):
        return "restrictions"
    return "company_overview"


def _classify_claim(section: str, content: str) -> ClaimClassification:
    """Classify a claim according to Section 18 of SOURCE_OF_TRUTH."""
    text = f"{section} {content}".casefold()
    
    # Check for explicit section 18 headers
    if "18.1" in section or "confirmed information" in text:
        return ClaimClassification.CONFIRMED
    if "18.2" in section or "conditional capability" in text:
        return ClaimClassification.CONDITIONAL
    if "18.3" in section or "strategic aspiration" in text:
        return ClaimClassification.ASPIRATION
    if "18.4" in section or "requires human confirmation" in text:
        return ClaimClassification.REQUIRES_HUMAN
    
    # Check content markers
    for classification, markers in _CLASSIFICATION_MARKERS.items():
        if any(marker in text for marker in markers):
            return classification
    
    # Default heuristic based on section
    if any(term in text for term in ("long-term", "vision", "ambition", "roadmap", "planned", "intended direction")):
        return ClaimClassification.ASPIRATION
    if any(term in text for term in ("depending on", "conditional", "can evaluate", "may be suitable", "must be confirmed")):
        return ClaimClassification.CONDITIONAL
    if any(term in text for term in ("exact pricing", "discount", "contract term", "legal detail", "guaranteed", "sla")):
        return ClaimClassification.REQUIRES_HUMAN
    
    # Most factual statements about what we are/do are confirmed
    if any(term in text for term in ("we are", "we build", "we provide", "our mission", "our vision", "our value", "motto")):
        return ClaimClassification.CONFIRMED
    
    return ClaimClassification.UNKNOWN


def _source_of_truth_section(section: str) -> bool:
    if section in _SOURCE_OF_TRUTH_CANDIDATE_SECTIONS:
        return True
    # Also match product sections like "### Product Name — product offered to customers"
    return bool(re.search(r"\s[—-]\s+produkt nabízený zákazníkům$", section, re.IGNORECASE))


def _source_of_truth_candidate(section: str, content: str) -> bool:
    if not _source_of_truth_section(section):
        return False
    if section.casefold().endswith("produkt nabízený zákazníkům"):
        internal_markers = ("codebase", "databázová migrace")
        if any(marker in content.casefold() for marker in internal_markers):
            return False
    return True


def _candidate_category(source_path: str, section: str, content: str) -> str:
    if source_path != SOURCE_OF_TRUTH_SOURCE:
        return _category(section)
    
    # For SOURCE_OF_TRUTH, use more granular categorization
    text = content.casefold()
    section_lower = section.casefold()
    
    if section_lower.endswith("produkt nabízený zákazníkům"):
        return "products_services"
    if section_lower == "produkt a přizpůsobení":
        return "assistant_capabilities"
    if section_lower == "dvě možné formy spolupráce":
        return "pricing"
    if "company identity" in section_lower or "what we are" in section_lower or "mission" in section_lower or "vision" in section_lower:
        return "company_overview"
    if "product" in section_lower or "assistant" in section_lower or "orchestrator" in section_lower or "integration" in section_lower:
        return "products_services"
    if "customer" in section_lower or "industry" in section_lower or "decision-maker" in section_lower or "geographic" in section_lower:
        return "target_customers"
    if "delivery" in section_lower or "implementation" in section_lower or "deployment" in section_lower:
        return "implementation"
    if "support" in section_lower or "long-term" in section_lower or "cooperation" in section_lower:
        return "cooperation_process"
    if "pricing" in section_lower or "commercial" in section_lower or "revenue" in section_lower or "prepaid" in section_lower:
        return "pricing"
    if "communication" in section_lower or "tone" in section_lower or "language" in section_lower or "honesty" in section_lower or "sales" in section_lower:
        return "communication_rules"
    if "escalation" in section_lower or "maty" in section_lower:
        return "human_handoff"
    if "security" in section_lower or "privacy" in section_lower or "governance" in section_lower:
        return "security_governance"
    if "agent" in section_lower or "autonomous" in section_lower or "rflow" in section_lower:
        return "agent_rules"
    if "claim" in section_lower or "commitment" in section_lower:
        return "claims_policy"
    if "objection" in section_lower:
        return "objections"
    if "unresolved" in section_lower or "register" in section_lower:
        return "restrictions"
    
    return "company_overview"


def _paragraphs(text: str):
    """Split markdown into (section, first_line, last_line, content) tuples."""
    section = "Document"
    start = 1
    lines: list[str] = []
    in_fence = False

    def flush(end: int):
        nonlocal lines, start
        content = "\n".join(line.rstrip() for line in lines).strip()
        lines = []
        if content:
            yield section, start, end, content

    source_lines = text.splitlines()
    line_offset = 0
    if source_lines and source_lines[0].strip() == "---":
        try:
            frontmatter_end = next(
                index for index, line in enumerate(source_lines[1:], start=1)
                if line.strip() == "---"
            )
        except StopIteration as exc:
            raise ValueError("knowledge source has incomplete front matter") from exc
        source_lines = source_lines[frontmatter_end + 1:]
        line_offset = frontmatter_end + 1
    for number, line in enumerate(source_lines, start=line_offset + 1):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if heading:
            yield from flush(number - 1)
            section = heading.group(1).strip()
            start = number + 1
        elif line.strip():
            if not lines:
                start = number
            lines.append(line)
        else:
            yield from flush(number - 1)
            start = number + 1
    yield from flush(line_offset + len(source_lines))


def preview_knowledge_sources(root: Path) -> dict:
    """Return local candidates and audit metadata without writing to SQLite."""
    candidates = []
    from rflow.operator_center import redact_secrets

    loaded_sources = []
    for source_path in STAGEABLE_SOURCES:
        try:
            text, source_sha256 = _read_stageable_source(root, source_path)
        except FileNotFoundError:
            continue
        loaded_sources.append(source_path)
        for section, first_line, last_line, content in _paragraphs(text):
            if (
                source_path == SOURCE_OF_TRUTH_SOURCE
                and not _source_of_truth_candidate(section, content)
            ):
                continue
            digest = hashlib.sha256(
                f"{source_path}\0{section}\0{source_sha256}\0{content}".encode()
            ).hexdigest()
            sensitive_section = (
                bool(_EMAIL.search(section) or _PHONE.search(section))
                or redact_secrets(section) != section
            )
            sensitive = (
                sensitive_section
                or bool(_EMAIL.search(content) or _PHONE.search(content))
                or redact_secrets(content) != content
            )
            first_line_text = next(
                (line.strip(" -*#\t") for line in content.splitlines() if line.strip()),
                section,
            )
            title = (
                "Excluded sensitive knowledge excerpt"
                if sensitive else f"{section} — {first_line_text[:120]}"
            )
            classification = _classify_claim(section, content)
            candidates.append({
                "candidate_id": digest,
                "title": title,
                "category": _candidate_category(source_path, section, content),
                "content": "" if sensitive else content,
                "source_ref": f"{source_path}, lines {first_line}-{last_line}",
                "source_path": source_path,
                "source_section": "Excluded sensitive section" if sensitive_section else section,
                "source_sha256": source_sha256,
                "verification_status": "unverified",
                "status": "CANDIDATE",
                "auto_reply_allowed": False,
                "stageable": not sensitive,
                "excluded_reason": (
                    "Contains a direct contact detail or credential-like text; review and add manually."
                    if sensitive else ""
                ),
                "claim_classification": classification.value,
            })

    if not loaded_sources:
        raise FileNotFoundError(
            f"knowledge source is unavailable: {STAGEABLE_SOURCE}"
        )

    audits = []
    project_root = Path(root).resolve()
    for item in SOURCE_AUDIT:
        path = project_root / item["path"]
        audits.append({
            **item,
            "present": path.is_file() and not path.is_symlink(),
            "candidate_count": (
                sum(
                    candidate["stageable"]
                    for candidate in candidates
                    if candidate["source_path"] == item["path"]
                )
            ),
        })
    source_candidates = [
        item for item in candidates
        if item["source_path"] == SOURCE_OF_TRUTH_SOURCE and item["stageable"]
    ]
    category_counts = {
        category: sum(item["category"] == category for item in source_candidates)
        for category in KNOWLEDGE_CATEGORIES
    }
    classification_counts = {
        cls.value: sum(item["claim_classification"] == cls.value for item in source_candidates)
        for cls in ClaimClassification
    }
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "candidates": candidates,
        "sources": audits,
        "missing_business_information": list(MISSING_BUSINESS_INFORMATION),
        "source_of_truth_category_coverage": {
            category: {
                "status": "CANDIDATE" if count else "UNKNOWN",
                "candidate_count": count,
                "auto_reply_allowed": False,
            }
            for category, count in category_counts.items()
        },
        "source_of_truth_classification_coverage": classification_counts,
    }


async def stage_knowledge_candidates(state, candidate_ids: list[str], root: Path) -> dict:
    """Stage selected source excerpts as unverified, unapproved knowledge."""
    if not isinstance(candidate_ids, list) or not candidate_ids:
        raise ValueError("select at least one knowledge candidate")
    if any(not isinstance(item, str) or not re.fullmatch(r"[a-f0-9]{64}", item)
           for item in candidate_ids):
        raise ValueError("knowledge candidate selection is invalid")
    if len(set(candidate_ids)) != len(candidate_ids):
        raise ValueError("knowledge candidate selection contains duplicates")

    preview = preview_knowledge_sources(root)
    by_id = {item["candidate_id"]: item for item in preview["candidates"]}
    selected = []
    for candidate_id in candidate_ids:
        candidate = by_id.get(candidate_id)
        if not candidate or not candidate["stageable"]:
            raise ValueError("selected knowledge candidate is unavailable for staging")
        selected.append(candidate)

    staged = 0
    for candidate in selected:
        entry_id = "source-" + candidate["candidate_id"]
        staged += await state.stage_knowledge_entry(
            entry_id,
            candidate["title"],
            candidate["category"],
            candidate["content"],
            source_ref=candidate["source_ref"],
            source_path=candidate["source_path"],
            source_section=candidate["source_section"],
            source_sha256=candidate["source_sha256"],
            ingested_at=preview["generated_at"],
            claim_classification=candidate["claim_classification"],
        )
    return {"staged": staged, "already_present": len(selected) - staged}


def knowledge_source_is_current(entry: dict, root: Path) -> bool:
    """Fail closed for entries imported from a file changed since ingestion."""
    if not str(entry.get("source_ref") or "").strip():
        return False
    source_path = entry.get("source_path") or ""
    if not source_path:
        return True
    if source_path not in STAGEABLE_SOURCES or not entry.get("source_sha256"):
        return False
    try:
        _, current_hash = _read_stageable_source(root, source_path)
    except (OSError, UnicodeError, ValueError):
        return False
    return current_hash == entry["source_sha256"]


def current_approved_knowledge(entries: list[dict], root: Path) -> list[dict]:
    return [
        entry for entry in entries
        if entry.get("approved")
        and entry.get("review_status") == "approved"
        and entry.get("verification_status") in (
            "operator_verified", "external_source_verified",
        )
        and knowledge_source_is_current(entry, root)
    ]


async def load_current_approved_knowledge(state, root: Path | None = None) -> list[dict]:
    """Load only current, individually reviewed knowledge entries."""
    if root is None:
        from rflow.workspace_home import current_home

        root = current_home().root
    entries = await state.list_knowledge_entries(approved_only=True)
    project_root = Path(root)
    return current_approved_knowledge(entries, project_root)


def _czech_stem(word: str) -> str:
    word = word.lower()
    for suffix in _CZECH_SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[:-len(suffix)]
    return word


def _tokenize_czech(text: str) -> set[str]:
    return {
        stem
        for word in _WORDS.findall(text.lower())
        if word.lower() not in _CZECH_STOPWORDS
        if (stem := _czech_stem(word))
    }


def relevant_approved_knowledge(message: str, entries: list[dict]) -> list[dict]:
    """Select approved entries with keyword overlap and light Czech stemming."""
    words = _tokenize_czech(message)
    ranked = []
    for entry in entries:
        text = f"{entry['title']} {entry['category']} {entry['content']}"
        overlap = words & _tokenize_czech(text)
        if overlap:
            # Prefer non-SOURCE_OF_TRUTH sources for tiebreaking
            source_priority = int(entry.get("source_path") != SOURCE_OF_TRUTH_SOURCE)
            ranked.append((source_priority, len(overlap), entry))
    ranked.sort(key=lambda pair: (pair[0], -pair[1], pair[2]["title"]))
    return [entry for _, _, entry in ranked[:5]]


def source_of_truth_context(entries: list[dict]) -> str:
    """Format only currently loaded Source of Truth excerpts for customer prompts."""
    return "\n\n".join(
        f"[{entry['id']}] {entry['title']}\n"
        f"Source: {entry['source_ref']}\n{entry['content']}"
        for entry in entries
        if entry.get("source_path") == SOURCE_OF_TRUTH_SOURCE
    )


def source_of_truth_context_by_classification(entries: list[dict]) -> dict[str, str]:
    """Format Source of Truth entries grouped by claim classification."""
    result = {
        "confirmed": [],
        "conditional": [],
        "aspiration": [],
        "requires_human": [],
    }
    for entry in entries:
        if entry.get("source_path") != SOURCE_OF_TRUTH_SOURCE:
            continue
        classification = entry.get("claim_classification", "unknown")
        formatted = f"[{entry['id']}] {entry['title']}\nSource: {entry['source_ref']}\n{entry['content']}"
        if classification in result:
            result[classification].append(formatted)
    return {k: "\n\n".join(v) for k, v in result.items()}


def filter_knowledge_for_draft(entries: list[dict], allow_aspirations: bool = False) -> list[dict]:
    """Filter knowledge entries for use in email drafting.
    
    Only CONFIRMED and CONDITIONAL claims may be used in drafts.
    ASPIRATION claims may be used only if explicitly allowed.
    REQUIRES_HUMAN claims must never be used in drafts.
    """
    allowed = {"confirmed", "conditional"}
    if allow_aspirations:
        allowed.add("aspiration")
    
    return [
        entry for entry in entries
        if entry.get("claim_classification") in allowed
    ]


# Export for tests
__all__ = [
    "CLAIM_CLASSIFICATIONS",
    "ClaimClassification",
    "SOURCE_OF_TRUTH_SOURCE",
    "STAGEABLE_SOURCE",
    "STAGEABLE_SOURCES",
    "SOURCE_OF_TRUTH_PROMPT_RULE",
    "KNOWLEDGE_CATEGORIES",
    "SOURCE_AUDIT",
    "MISSING_BUSINESS_INFORMATION",
    "preview_knowledge_sources",
    "stage_knowledge_candidates",
    "knowledge_source_is_current",
    "current_approved_knowledge",
    "load_current_approved_knowledge",
    "relevant_approved_knowledge",
    "source_of_truth_context",
    "source_of_truth_context_by_classification",
    "filter_knowledge_for_draft",
    "_classify_claim",
    "_candidate_category",
    "_czech_stem",
    "_tokenize_czech",
]