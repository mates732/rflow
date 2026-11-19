"""Evidence-backed company facts and deterministic outbound claim checks."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

VALID_RELIABILITY = frozenset({
    "official_primary", "reputable_secondary", "approved_internal",
    "weak_unverified",
})
VALID_VERIFICATION = frozenset({
    "verified", "inference", "unverified", "disputed", "expired",
    "superseded", "unavailable",
})
VALIDATOR_VERSION = "1"
SINGLE_VALUE_FACT_TYPES = frozenset({
    "company_name", "official_domain", "industry", "number_of_branches",
    "pricing", "opening_hours", "business_hours", "online_booking",
})

DEFAULT_FRESHNESS_DAYS = {
    "company_name": 365,
    "official_domain": 365,
    "company_description": 180,
    "description": 180,
    "industry": 365,
    "services": 90,
    "locations": 90,
    "number_of_branches": 90,
    "opening_hours": 14,
    "business_hours": 14,
    "pricing": 30,
    "booking_methods": 30,
    "online_booking": 30,
    "contact_information": 60,
    "contact_person": 60,
    "contact_address": 60,
}

_STOP_WORDS = frozenset(
    ["a", "an", "and", "are", "as", "at", "by", "for", "from", "in", "is", "it", "of", "on", "or", "the", "to", "with"]
)
_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20",
}
_NUMBER_PATTERN = re.compile(
    r"\b(?:\d+(?:[.,]\d+)?|zero|one|two|three|four|five|six|seven|eight|nine|"
    r"ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
    r"eighteen|nineteen|twenty)\b",
    re.IGNORECASE,
)
_ASSERTION_PATTERN = re.compile(
    r"\b(?:offers?|provides?|serves?|operates?|located|based|"
    r"uses?|speciali[sz]es?|features?|accepts?|includes?|shows?|ranks?|ranked|"
    r"noticed|saw|found|reviewed|visited|contacted|called|currently|still|"
    r"only|missing|lacks?|missed|lost|"
    r"revenue|customers?|doesn['’]?t|does\s+not|"
    r"you['’]?re\s+(?:located|based|in))\b",
    re.IGNORECASE,
)
_COPULA_ASSERTION_PATTERN = re.compile(
    r"\b(?:(?:your|their|our|the)\s+)?"
    r"(?:company|business|website|site|booking|hours|price|pricing|service|"
    r"location|address|team|clinic|practice|organization|organisation|"
    r"you|we|they|it|this|that)\s+(?:is|are|has|have)\b|"
    r"\b(?!step\b)[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){1,3}\s+"
    r"(?:is|are|has|have)\b",
    re.IGNORECASE,
)
_QUANTIFIED_CLAIM_CONTEXT = re.compile(
    r"\b(?:customers?|clients?|employees?|staff|team members?|branches?|"
    r"locations?|offices?|stores?|sites?|days?|weeks?|months?|years?|hours?|"
    r"minutes?|percent(?:age)?|calls?|leads?|appointments?|projects?|"
    r"locations? per|per (?:day|week|month|year)|x)\b|%",
    re.IGNORECASE,
)
_FACT_SENTENCE = re.compile(r"[^.!?\n]+(?:[.!?]+|$)")
_HYPOTHETICAL = re.compile(r"\b(?:may|might|could|perhaps|possibly|if)\b", re.IGNORECASE)
_FALSE_PERSONAL_ACTION = re.compile(
    r"\b(?:i|we)\s+(?:have\s+|had\s+|'ve\s+)?"
    r"(?:reviewed|visited|contacted|called|spoke(?:\s+with)?|looked\s+at)\b",
    re.IGNORECASE,
)
_BRANCH_WORDS = re.compile(
    r"\b(?:branches|branch|locations|offices|stores|sites)\b", re.IGNORECASE,
)
_PRICE_WORDS = re.compile(
    r"(?:[$€£]\s*\d|\b(?:usd|eur|gbp)\s*\d|\d[\d,.]*\s*(?:usd|eur|gbp)\b)",
    re.IGNORECASE,
)
_EXAGGERATION_WORDS = frozenset({
    "always", "best", "every", "guaranteed", "huge", "leading", "never",
    "only", "proven", "significantly", "top", "unmatched",
})


def _utc(value: datetime | None = None) -> datetime:
    value = value or datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_datetime(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return _utc(parsed)


def source_domain(source_url: str) -> str:
    try:
        parsed = urlsplit(str(source_url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return ""
        return parsed.hostname.lower().removeprefix("www.")
    except ValueError:
        return ""


def classify_source(source_url: str, company_domain: str, claimed: str = "") -> str:
    """Only explicit provenance can promote a non-company source."""
    claimed = str(claimed or "").strip().lower()
    if claimed not in VALID_RELIABILITY:
        claimed = ""
    domain = source_domain(source_url)
    own = str(company_domain or "").lower().removeprefix("www.").strip(".")
    if domain and own and (domain == own or domain.endswith("." + own)):
        return "official_primary"
    if claimed == "official_primary":
        return claimed
    if claimed == "reputable_secondary":
        return claimed
    if claimed == "approved_internal":
        return claimed
    return "weak_unverified"


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or "").casefold())
    return "".join(char for char in text if not unicodedata.combining(char))


def _normalized(text: str) -> str:
    text = _fold(text)
    text = re.sub(r"\bweekdays?\b", "monday through friday", text)
    for word, digit in _NUMBER_WORDS.items():
        text = re.sub(rf"\b{word}\b", digit, text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _tokens(text: str) -> set[str]:
    return {token for token in _normalized(text).split() if token not in _STOP_WORDS}


def _numbers(text: str) -> set[str]:
    return {
        _NUMBER_WORDS.get(match.group(0).lower(), match.group(0).replace(",", "."))
        for match in _NUMBER_PATTERN.finditer(str(text or ""))
    }


def _value_json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _source_supports_value(value, excerpt: str) -> bool:
    value_text = str(value if value is not None else "").strip()
    excerpt = str(excerpt or "").strip()
    if not value_text or not excerpt:
        return False
    numbers = _numbers(value_text)
    if numbers and not numbers.issubset(_numbers(excerpt)):
        return False
    value_tokens = _tokens(value_text)
    if numbers:
        value_tokens -= numbers
        if not value_tokens:
            return True
    if not value_tokens:
        return _normalized(value_text) in _normalized(excerpt)
    overlap = len(value_tokens & _tokens(excerpt)) / len(value_tokens)
    return overlap >= 0.75


def _freshness_days(fact_type: str, policy: dict | None) -> int:
    if policy and fact_type in policy:
        try:
            days = int(policy[fact_type])
            if days > 0:
                return days
        except (TypeError, ValueError):
            pass
    return DEFAULT_FRESHNESS_DAYS.get(str(fact_type).lower(), 90)


def build_evidence_package(
    rows: list[dict],
    *,
    company_id: str,
    company_domain: str = "",
    current_version: int = 0,
    freshness_days: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Classify persisted profile facts; confidence never overrides evidence."""
    now = _utc(now)
    facts = []
    for row in rows:
        try:
            value_blob = json.loads(row.get("value_json") or "null")
        except (TypeError, ValueError):
            value_blob = row.get("value_json")
        metadata = {}
        value = value_blob
        if isinstance(value_blob, dict) and "_evidence" in value_blob:
            metadata = value_blob.get("_evidence") or {}
            value = value_blob.get("value")
        url = str(row.get("source_url") or metadata.get("source_url") or "")
        excerpt = str(row.get("source_excerpt") or metadata.get("source_excerpt") or "")
        domain = str(row.get("source_domain") or metadata.get("source_domain")
                     or source_domain(url))
        reliability = str(
            row.get("source_reliability") or metadata.get("source_reliability") or ""
        )
        reliability = classify_source(url, company_domain, reliability)
        extraction_method = str(
            row.get("extraction_method") or metadata.get("extraction_method") or ""
        )
        if "snippet" in extraction_method.lower():
            reliability = "weak_unverified"
        observed_at = str(row.get("observed_at") or metadata.get("observed_at") or "")
        verified_at = str(
            row.get("last_verified_at") or row.get("verified_at")
            or metadata.get("last_verified_at") or metadata.get("verified_at") or ""
        )
        fact_type = str(row.get("fact_key") or row.get("fact_type") or "")
        explicit = bool(
            row.get("is_explicit", metadata.get("is_explicit", False))
        )
        available = bool(row.get("source_available", metadata.get("source_available", False)))
        status = str(
            row.get("verification_status") or metadata.get("verification_status") or ""
        ).lower()
        if status not in VALID_VERIFICATION:
            status = "unverified"
        explicit_expiry = bool(metadata.get("expiration_is_explicit", False))
        expiry = str(row.get("expires_at") or metadata.get("expires_at") or "")
        expiry_dt = _parse_datetime(expiry)
        if freshness_days and fact_type in freshness_days and not explicit_expiry or not expiry_dt:
            observed_dt = _parse_datetime(observed_at)
            if observed_dt:
                expiry_dt = observed_dt + timedelta(
                    days=_freshness_days(fact_type, freshness_days)
                )
                expiry = expiry_dt.isoformat()
        classification = str(row.get("classification") or "")
        if int(row.get("version") or current_version or 0) != int(current_version or 0):
            status = "superseded"
        elif status == "disputed":
            pass
        elif status == "expired" or (expiry_dt and expiry_dt <= now):
            status = "expired"
        elif not explicit or classification == "estimate":
            status = "inference"
        elif not available:
            status = "unavailable"
        elif (
            classification != "verified" or not url
            or (not domain and reliability != "approved_internal") or not excerpt
            or not observed_at or not verified_at
            or not extraction_method
            or reliability not in (
                "official_primary", "reputable_secondary", "approved_internal",
            )
            or not _source_supports_value(value, excerpt)
        ):
            status = "unverified"
        else:
            status = "verified"
        confidence = row.get("confidence")
        try:
            confidence = max(0.0, min(1.0, float(confidence)))
        except (TypeError, ValueError):
            confidence = 0.0
        facts.append({
            "evidence_id": str(row.get("id") or ""),
            "company_id": company_id,
            "profile_version": int(row.get("version") or 0),
            "fact_type": fact_type,
            "fact_value": value,
            "source_url": url,
            "source_domain": domain,
            "source_title": str(
                row.get("source_title") or metadata.get("source_title") or ""
            ),
            "source_excerpt": excerpt,
            "observed_at": observed_at,
            "last_verified_at": verified_at,
            "confidence_score": confidence,
            "verification_status": status,
            "expires_at": expiry,
            "extraction_method": extraction_method,
            "source_reliability": reliability,
            "is_explicit": explicit,
            "source_available": available,
        })

    current = [fact for fact in facts if fact["profile_version"] == int(current_version or 0)]
    grouped: dict[str, list[dict]] = {}
    for fact in current:
        if (
            fact["fact_type"] in SINGLE_VALUE_FACT_TYPES
            and fact["source_available"] and fact["source_reliability"] in (
            "official_primary", "reputable_secondary",
            )
        ):
            grouped.setdefault(fact["fact_type"], []).append(fact)
    for group in grouped.values():
        values = {_normalized(_value_json(item["fact_value"])) for item in group}
        if len(values) > 1:
            for item in group:
                item["verification_status"] = "disputed"

    buckets = {
        "verified_facts": [],
        "inferences": [],
        "unverified_information": [],
        "contradicted_information": [],
        "expired_information": [],
    }
    bucket_by_status = {
        "verified": "verified_facts",
        "inference": "inferences",
        "unverified": "unverified_information",
        "unavailable": "unverified_information",
        "disputed": "contradicted_information",
        "expired": "expired_information",
        "superseded": "expired_information",
    }
    for fact in facts:
        bucket = bucket_by_status.get(
            fact["verification_status"], "unverified_information"
        )
        buckets[bucket].append(fact)
    payload = {
        "company_id": company_id,
        "research_version": int(current_version or 0),
        **buckets,
        "prohibited_claims": [
            "Do not assert inferred, unverified, contradicted, expired, or superseded facts.",
            "Do not infer customer behavior, missed calls, lost revenue, or performance metrics.",
            "Do not claim personal research, contact, or review that did not occur.",
        ],
    }
    snapshot_source = {
        "company_id": company_id,
        "research_version": payload["research_version"],
        "facts": facts,
    }
    payload["evidence_ids"] = sorted({
        fact["evidence_id"] for fact in facts if fact["evidence_id"]
    })
    payload["snapshot_sha256"] = hashlib.sha256(
        _value_json(snapshot_source).encode("utf-8")
    ).hexdigest()
    payload["prompt"] = render_evidence_package(payload)
    return payload


def render_evidence_package(package: dict) -> str:
    sections = (
        ("VERIFIED FACTS", "verified_facts"),
        ("INFERENCES", "inferences"),
        ("UNVERIFIED INFORMATION", "unverified_information"),
        ("CONTRADICTED INFORMATION", "contradicted_information"),
        ("EXPIRED INFORMATION", "expired_information"),
    )
    lines = []
    for title, key in sections:
        lines.append(title)
        entries = package.get(key) or []
        if not entries:
            lines.append("- None.")
            continue
        for fact in entries:
            lines.append("- " + json.dumps(
                {key: fact.get(key) for key in (
                    "evidence_id", "fact_type", "fact_value", "source_url",
                    "source_title", "source_excerpt", "observed_at",
                    "last_verified_at", "confidence_score",
                    "verification_status", "expires_at", "extraction_method",
                    "source_reliability",
                )},
                sort_keys=True, ensure_ascii=False, default=str,
            ))
    lines.append("EXPLICITLY PROHIBITED CLAIMS")
    lines.extend("- " + item for item in package.get("prohibited_claims", []))
    return "\n".join(lines)


def _fact_type_for_claim(sentence: str) -> str:
    if _BRANCH_WORDS.search(sentence):
        return "number_of_branches"
    if _PRICE_WORDS.search(sentence):
        return "pricing"
    if re.search(r"\b(?:booking|book online|appointment|schedule)\b", sentence, re.IGNORECASE):
        return "booking_methods"
    if re.search(r"\b(?:open|hours|closes?|weekdays?)\b", sentence, re.IGNORECASE):
        return "business_hours"
    if re.search(r"\b(?:located|based|serves?|serving|locations?)\b", sentence, re.IGNORECASE):
        return "locations"
    if re.search(r"\b(?:offers?|provides?|services?|speciali[sz]es?)\b", sentence, re.IGNORECASE):
        return "services"
    return ""


def _fact_types_for_claim(sentence: str) -> set[str]:
    primary = _fact_type_for_claim(sentence)
    aliases = {
        "number_of_branches": {"number_of_branches", "locations"},
        "locations": {"locations", "number_of_branches"},
        "services": {"services", "company_description", "description"},
        "booking_methods": {"booking_methods", "online_booking"},
        "business_hours": {"business_hours", "opening_hours"},
    }
    return aliases.get(primary, {primary} if primary else set())


def _comparable_values(left, right) -> bool:
    if _normalized(_value_json(left)) == _normalized(_value_json(right)):
        return True
    left_numbers, right_numbers = _numbers(str(left)), _numbers(str(right))
    if left_numbers or right_numbers:
        return bool(left_numbers) and left_numbers == right_numbers
    return False


def _claim_matches_fact(sentence: str, fact: dict) -> bool:
    value = str(fact.get("fact_value") or "")
    excerpt = str(fact.get("source_excerpt") or "")
    sentence_numbers = _numbers(sentence)
    fact_numbers = _numbers(value) or _numbers(excerpt)
    if sentence_numbers and fact_numbers and not sentence_numbers.issubset(fact_numbers):
        return False
    value_tokens = _tokens(value)
    claim_tokens = _tokens(sentence)
    if value_tokens and value_tokens.issubset(claim_tokens):
        return True
    excerpt_tokens = _tokens(excerpt)
    relevant = claim_tokens & excerpt_tokens
    return len(relevant) >= 2 and len(relevant) / max(1, len(claim_tokens)) >= 0.35


def validate_email_claims(
    subject: str,
    body: str,
    package: dict,
    *,
    company_name: str = "",
    contact_name: str = "",
) -> dict:
    """Deterministic conservative validator; no model confidence is consulted."""
    text = f"{subject}\n{body}"
    claims = []
    verified = package.get("verified_facts", [])
    inferences = package.get("inferences", [])
    disputed = package.get("contradicted_information", [])
    expired = package.get("expired_information", [])
    for match in _FACT_SENTENCE.finditer(text):
        sentence = match.group(0).strip()
        if not sentence or sentence.lower() in {"hi", "hello", "hey"}:
            continue
        if not (
            _ASSERTION_PATTERN.search(sentence)
            or _COPULA_ASSERTION_PATTERN.search(sentence)
            or _PRICE_WORDS.search(sentence)
            or (_numbers(sentence) and _QUANTIFIED_CLAIM_CONTEXT.search(sentence))
        ):
            continue
        start = match.start() + len(match.group(0)) - len(match.group(0).lstrip())
        end = start + len(sentence)
        category = _fact_type_for_claim(sentence) or "company_fact"
        result = "unsupported"
        supports = []
        if _FALSE_PERSONAL_ACTION.search(sentence):
            result = "requires_review"
        elif contact_name and re.search(r"^\s*(?:hi|hello|hey)\s+([A-Z][\w'-]+)", sentence):
            greeting_name = re.search(
                r"^\s*(?:hi|hello|hey)\s+([A-Z][\w'-]+)", sentence
            ).group(1)
            if _normalized(greeting_name) != _normalized(contact_name.split()[0]):
                result = "contradicted"
        company_facts = [f for f in verified if f["fact_type"] == "company_name"]
        opening = re.match(
            r"\s*([A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,4})\s+"
            r"(?:is|has|offers?|operates?|provides?)\b",
            sentence,
        )
        if (
            result == "unsupported" and opening
            and (
                _normalized(opening.group(1)) != _normalized(company_name)
                or company_facts and not any(
                _normalized(opening.group(1)) == _normalized(str(f["fact_value"]))
                for f in company_facts
                )
            )
        ):
            result = "contradicted"
        expected_types = _fact_types_for_claim(sentence)
        candidates = [
            fact for fact in verified
            if (
                not expected_types or fact["fact_type"] in expected_types
                or fact["source_reliability"] == "approved_internal"
            )
        ]
        relevant_disputed = [
            fact for fact in disputed
            if not expected_types or fact["fact_type"] in expected_types
        ]
        relevant_expired = [
            fact for fact in expired
            if not expected_types or fact["fact_type"] in expected_types
        ]
        if result == "unsupported" and relevant_disputed:
            result = "contradicted"
            supports = [fact["evidence_id"] for fact in relevant_disputed if fact.get("evidence_id")]
        elif result == "unsupported" and relevant_expired:
            result = "expired"
            supports = [fact["evidence_id"] for fact in relevant_expired if fact.get("evidence_id")]
        elif result == "unsupported":
            matched = [fact for fact in candidates if _claim_matches_fact(sentence, fact)]
            if matched:
                result = "verified"
                supports = [fact["evidence_id"] for fact in matched if fact.get("evidence_id")]
            elif candidates and category in ("number_of_branches", "pricing"):
                result = "contradicted"
                supports = [fact["evidence_id"] for fact in candidates if fact.get("evidence_id")]
            elif _HYPOTHETICAL.search(sentence) and any(
                _claim_matches_fact(sentence, fact) for fact in inferences
            ):
                result = "qualified"
                supports = [
                    fact["evidence_id"] for fact in inferences
                    if _claim_matches_fact(sentence, fact) and fact.get("evidence_id")
                ]
        supporting_sources = [
            fact for fact in verified + inferences + disputed + expired
            if fact.get("evidence_id") in supports
        ]
        exaggerated = any(
            word in _tokens(sentence)
            and not any(word in _tokens(fact.get("source_excerpt", ""))
                        for fact in supporting_sources)
            for word in _EXAGGERATION_WORDS
        )
        if exaggerated and result in ("verified", "qualified"):
            result = "requires_review"
        all_facts = (
            verified + inferences + disputed + expired
            + package.get("unverified_information", [])
        )
        supporting_evidence = [
            {
                key: fact.get(key) for key in (
                    "evidence_id", "fact_type", "fact_value", "source_url",
                    "source_title", "source_excerpt", "last_verified_at",
                    "verification_status", "source_reliability",
                )
            }
            for fact in all_facts
            if fact.get("evidence_id") in supports
        ]
        claims.append({
            "text": sentence,
            "start": start,
            "end": end,
            "category": category,
            "supporting_evidence_ids": sorted(set(supports)),
            "supporting_evidence": supporting_evidence,
            "directly_supported": result == "verified",
            "current": result in ("verified", "qualified"),
            "exaggeration_detected": exaggerated,
            "validation_result": result,
        })

    results = {claim["validation_result"] for claim in claims}
    if results & {"unsupported", "contradicted", "expired", "requires_review"}:
        decision = "requires_review"
    elif "qualified" in results:
        decision = "qualified"
    else:
        decision = "verified"
    return {
        "validator_version": VALIDATOR_VERSION,
        "decision": decision,
        "safe_for_automatic_send": decision in ("verified", "qualified"),
        "research_version": int(package.get("research_version") or 0),
        "snapshot_sha256": str(package.get("snapshot_sha256") or ""),
        "evidence_ids": sorted({
            evidence_id for claim in claims
            for evidence_id in claim["supporting_evidence_ids"]
        }),
        "claims": claims,
        "warnings": [
            f"{claim['validation_result']}: {claim['text']}"
            for claim in claims
            if claim["validation_result"] not in ("verified", "qualified")
        ],
    }
