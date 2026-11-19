"""Traceable, operator-reviewed ingestion of local product knowledge."""

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path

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
_SOURCE_OF_TRUTH_CANDIDATE_SECTIONS = frozenset({
    "Produkt a přizpůsobení",
    "Dvě možné formy spolupráce",
    "Kvalifikace a obchodní postup",
    "Komunikace a námitky",
})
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
)

_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE = re.compile(
    r"(?<!\w)(?:\+\d[\d\s()./-]{6,}\d|\(\d{2,4}\)[\d\s()./-]{5,}\d)(?!\w)"
)
_FENCE = re.compile(r"^\s*(```|~~~)")
_WORDS = re.compile(r"[^\W_]{3,}", re.UNICODE)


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
    lowered = section.casefold()
    if any(word in lowered for word in ("price", "cost", "cena")):
        return "pricing"
    if any(word in lowered for word in ("limit", "technical", "integrat")):
        return "technical_issue"
    if any(word in lowered for word in ("support", "maintenance", "spolupr")):
        return "organization"
    return "general_information"


def _source_of_truth_section(section: str) -> bool:
    if section in _SOURCE_OF_TRUTH_CANDIDATE_SECTIONS:
        return True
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

    text = content.casefold()
    if section.casefold().endswith("produkt nabízený zákazníkům"):
        return "products_services"
    if section == "Produkt a přizpůsobení":
        return "assistant_capabilities"
    if section == "Dvě možné formy spolupráce":
        if any(term in text for term in (
            "čeká na lidské potvrzení", "nesmí sám potvrdit", "neuvádět ani neodhadovat",
        )):
            return "commercial_conditions"
        return "pricing"
    if section == "Kvalifikace a obchodní postup":
        if any(term in text for term in ("předat člověku", "lidské předání", "předání člověku")):
            return "human_handoff"
        if any(term in text for term in ("implement", "nasazen", "zahájení")):
            return "implementation"
        return "cooperation_process"
    if section == "Komunikace a námitky":
        if any(term in text for term in ("námitk", "obav")):
            return "objections"
        if any(term in text for term in ("předat člověku", "lidské předání", "předání člověku")):
            return "human_handoff"
        return "restrictions"
    return "products_services"


def _paragraphs(text: str):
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
    from sellbird.operator_center import redact_secrets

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
        from sellbird.workspace_home import current_home

        root = current_home().root
    entries = await state.list_knowledge_entries(approved_only=True)
    project_root = Path(root)
    return current_approved_knowledge(entries, project_root)


def relevant_approved_knowledge(message: str, entries: list[dict]) -> list[dict]:
    """Select a small set of approved entries with direct keyword overlap."""
    words = {word.lower() for word in _WORDS.findall(message)}
    ranked = []
    for entry in entries:
        text = f"{entry['title']} {entry['category']} {entry['content']}"
        overlap = words & {word.lower() for word in _WORDS.findall(text)}
        if overlap:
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
