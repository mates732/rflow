"""Phase 2 — Company Intelligence & Contact Verification.

Pipeline: DISCOVER -> COMPANY RESEARCH -> CONTACT DISCOVERY ->
EMAIL VERIFICATION -> QUALITY GATE -> OUTREACH.

Safety invariants (unchanged by this module):
- Produces NO invented e-mail addresses. Candidates come only from
  fetched pages (mailto / visible text) or explicitly supplied,
  already-evidenced records.
- Never sends mail, never probes SMTP. The default e-mail provider is
  None (= unavailable -> TEMPORARY_ERROR, fail-closed); production
  callers pass the existing central provider (ReoonProvider).
- Role-based addresses are NOT penalised; catch-all is reported as
  CATCH_ALL_UNKNOWN, never as verified and never as invalid.
- Suppression and historical hard bounce take precedence over any
  fresh provider result.
- Only an APPROVED gate decision promotes a prospect to
  ``email_status='verified'``. APPROVED_WITH_LIMITATIONS /
  MANUAL_REVIEW / UNKNOWN / REJECTED never promote, and the sender
  additionally honours a stored non-APPROVED gate decision.
- Historical results are append-only audit rows (v65 tables).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Awaitable, Callable, Protocol
from urllib.parse import urljoin, urlparse

try:  # reuse the central role-local list, do not fork the policy
    from rflow.integrations.email_finder import ROLE_LOCALS
except Exception:  # pragma: no cover - import guard
    ROLE_LOCALS = {
        "info", "office", "contact", "hello", "sales", "support", "admin",
        "noreply", "no-reply", "inbox", "mail", "team", "help",
        "recepce", "reception", "rezervace", "booking", "kontakt",
    }

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
EMAIL_IN_TEXT_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
MAILTO_RE = re.compile(r"""href\s*=\s*["']mailto:([^"'?\s>]+)""", re.I)
HREF_RE = re.compile(r"""href\s*=\s*["']([^"'#\s>]+)""", re.I)

DISPOSABLE_DOMAINS = frozenset({
    "mailinator.com", "guerrillamail.com", "10minutemail.com",
    "tempmail.com", "yopmail.com", "throwaway.email", "getnada.com",
    "maildrop.cc", "temp-mail.org", "fakeinbox.com",
})

# Contact relevance categories
OFFICIAL_PUBLISHED = "OFFICIAL_PUBLISHED"
OFFICIAL_PERSONAL_CONTACT = "OFFICIAL_PERSONAL_CONTACT"
OFFICIAL_GENERAL_CONTACT = "OFFICIAL_GENERAL_CONTACT"
THIRD_PARTY_LISTING = "THIRD_PARTY_LISTING"
UNCONFIRMED = "UNCONFIRMED"
CONFLICTING_SOURCES = "CONFLICTING_SOURCES"

# Email verification states
EMAIL_VERIFIED = "VERIFIED"
EMAIL_INVALID = "INVALID"
EMAIL_RISKY = "RISKY"
EMAIL_UNKNOWN = "UNKNOWN"
EMAIL_CATCH_ALL_UNKNOWN = "CATCH_ALL_UNKNOWN"
EMAIL_TEMPORARY_ERROR = "TEMPORARY_ERROR"
EMAIL_MANUAL_REVIEW = "MANUAL_REVIEW"
EMAIL_SUPPRESSED = "SUPPRESSED"
# Candidate was discovered and audited but not verified because the
# per-company verification cap was already reached (defect 3).
EMAIL_NOT_VERIFIED_CAP = "NOT_VERIFIED_CAP"
# Candidate was discovered but is not in the operator-approved address
# allowlist for this company (approved-address enforcement). It never
# reaches EVH reuse or the provider.
EMAIL_NOT_OPERATOR_APPROVED = "NOT_OPERATOR_APPROVED"

EMAIL_STATE_RANK = {
    EMAIL_VERIFIED: 6, EMAIL_RISKY: 3, EMAIL_UNKNOWN: 2,
    EMAIL_CATCH_ALL_UNKNOWN: 2, EMAIL_MANUAL_REVIEW: 2,
    EMAIL_TEMPORARY_ERROR: 1, EMAIL_INVALID: 0, EMAIL_SUPPRESSED: 0,
    EMAIL_NOT_VERIFIED_CAP: 0, EMAIL_NOT_OPERATOR_APPROVED: 0,
}

# Quality gate decisions
GATE_APPROVED = "APPROVED"
GATE_APPROVED_WITH_LIMITATIONS = "APPROVED_WITH_LIMITATIONS"
GATE_MANUAL_REVIEW = "MANUAL_REVIEW"
GATE_REJECTED = "REJECTED"
GATE_UNKNOWN = "UNKNOWN"
GATE_BLOCKING = frozenset({
    GATE_APPROVED_WITH_LIMITATIONS, GATE_MANUAL_REVIEW,
    GATE_REJECTED, GATE_UNKNOWN,
})

_CONTACT_PAGE_HINTS = (
    "kontakt", "contact", "spojeni", "spojení",
)
_ABOUT_PAGE_HINTS = ("o-nas", "onas", "o_nas", "about")
_TEAM_PAGE_HINTS = ("tym", "tým", "team", "staff", "personal", "lide", "lidé")
_LEADERSHIP_PAGE_HINTS = ("vedeni", "vedení", "management", "director", "owner", "majitel")
_BOOKING_PAGE_HINTS = ("rezerv", "booking", "objedn", "appointment")

_CLOSED_PATTERNS = (
    r"ukon[cč]en[ií]\s+(činnosti|provozu|podnik[aá]n[ií])",
    r"v\s+likvidaci", r"firm[ay]?\s+zanikl", r"provoz\s+ukoncen",
    r"trvale\s+zav[řr]eno", r"permanently\s+closed", r"we\s+are\s+closed",
    r"business\s+has\s+closed",
)
_APPOINTMENT_KEYWORDS = (
    "objedn", "rezerv", "recepce", "ordinace", "klinik", "salon",
    "wellness", "hotel", "restaurac", "autoservis", "kadeřnik", "kader",
    "zubn", "stomatolog", "fyzioterap", "masáž", "masaz",
)
_LEGAL_FORMS = {
    "s.r.o.", "s.r.o", "spol", "spol.", "s", "r", "o", "a.s.", "a.s",
    "v.o.s.", "k.s.", "o.p.s.", "z.s.", "ltd", "gmbh", "inc", "llc",
}


class TemporaryDNSError(Exception):
    """Raised by an MX checker when DNS fails transiently (-> UNKNOWN)."""


class ProviderBudgetExhausted(Exception):
    """Raised by a budget-guarding provider wrapper (phase2_batch).

    Must propagate out of verification (never converted to a per-candidate
    TEMPORARY_ERROR) so the batch runner can halt instead of spending.
    """

    is_budget_exhaustion = True


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def host_of(url_or_domain: str) -> str:
    raw = (url_or_domain or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    host = (parsed.netloc or parsed.path or "").lower().split(":")[0]
    return host.removeprefix("www.")


def domain_of(email: str) -> str:
    return normalize_email(email).partition("@")[2]


def is_role_based(email: str) -> bool:
    return normalize_email(email).partition("@")[0] in ROLE_LOCALS


def is_disposable_domain(domain: str) -> bool:
    d = (domain or "").strip().lower()
    return any(d == s or d.endswith("." + s) for s in DISPOSABLE_DOMAINS)


def _now() -> datetime:
    return datetime.now(UTC)


def _fmt(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse_dt(raw: Any) -> datetime | None:
    if raw is None:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass
class PageFetch:
    url: str
    status_code: int = 0
    text: str = ""
    final_url: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400 and bool(self.text)

    @property
    def effective_url(self) -> str:
        return self.final_url or self.url


# A page fetcher: async callable(url) -> PageFetch (never raises in prod impl)
PageFetcher = Callable[[str], Awaitable[PageFetch]]


@dataclass
class ContactCandidate:
    email_original: str
    email_normalized: str
    source_url: str = ""
    source_type: str = "unknown"
    person_hint: str = ""
    sources: list[dict] = field(default_factory=list)

    def add_source(self, source_url: str, source_type: str, person_hint: str = ""):
        entry = {"source_url": source_url, "source_type": source_type}
        if person_hint:
            entry["person_hint"] = person_hint
        if entry not in self.sources:
            self.sources.append(entry)
        if not self.person_hint and person_hint:
            self.person_hint = person_hint


def classify_source_type(url: str, *, official: bool = True) -> str:
    """Classify a page by URL path (CZ/EN hints), for source auditing."""
    if not official:
        return "third_party_listing"
    path = urlparse(url or "").path.lower()
    for hint in _CONTACT_PAGE_HINTS:
        if hint in path:
            return "official_contact_page"
    for hint in _BOOKING_PAGE_HINTS:
        if hint in path:
            return "official_booking_portal"
    for hint in _LEADERSHIP_PAGE_HINTS:
        if hint in path:
            return "official_leadership_page"
    for hint in _TEAM_PAGE_HINTS:
        if hint in path:
            return "official_team_page"
    for hint in _ABOUT_PAGE_HINTS:
        if hint in path:
            return "official_about_page"
    return "official_other_page"


def extract_emails_from_text(text: str) -> list[str]:
    """E-mails visible in text plus mailto: targets (originals, deduped)."""
    seen: dict[str, str] = {}
    for m in MAILTO_RE.finditer(text or ""):
        addr = m.group(1).strip()
        if EMAIL_RE.match(addr):
            seen.setdefault(normalize_email(addr), addr)
    for m in EMAIL_IN_TEXT_RE.finditer(text or ""):
        addr = m.group(0).strip().strip(".,;:)\"'")

        if EMAIL_RE.match(addr):
            seen.setdefault(normalize_email(addr), addr)
    return list(seen.values())


_PERSON_NEAR_RE = re.compile(
    r"([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][a-záčďéěíňóřšťúůýž]+(?:\s+"
    r"[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][a-záčďéěíňóřšťúůýž]+)+)"
)


def _person_hint_near(text: str, email: str) -> str:
    """Last capitalised two-word name shortly before the address, if any."""
    idx = (text or "").find(email)
    if idx < 0:
        # case-insensitive fallback
        idx = (text or "").lower().find(email.lower())
    if idx < 0:
        return ""
    window = text[max(0, idx - 160):idx]
    names = _PERSON_NEAR_RE.findall(window)
    return names[-1] if names else ""


def _local_matches_person(local: str, person_hint: str) -> bool:
    if not person_hint or local in ROLE_LOCALS:
        return False
    parts = [
        p.lower() for p in re.split(r"\s+", person_hint.strip()) if len(p) > 2
    ]
    return any(p in local for p in parts)


def score_contact_relevance(
    email_normalized: str,
    *,
    source_type: str,
    company_domain: str = "",
    source_count: int = 1,
    person_hint: str = "",
    conflicting: bool = False,
) -> tuple[str, int, list[str]]:
    """Explainable relevance score (0-100). NOT a deliverability score.

    Role-based addresses are not penalised: an official-domain role
    inbox on the contact page is a legitimate general contact.
    """
    reasons: list[str] = []
    local, _, domain = normalize_email(email_normalized).partition("@")
    official = source_type.startswith("official")
    base_map = {
        "official_contact_page": 40,
        "official_about_page": 32,
        "official_team_page": 35,
        "official_leadership_page": 35,
        "official_booking_portal": 30,
        "official_homepage": 25,
        "official_other_page": 20,
        "third_party_listing": 10,
        "existing_prospect_record": 15,
        "unknown": 0,
    }
    score = base_map.get(source_type, 10 if not official else 20)
    reasons.append(f"source={source_type} base={score}")

    company_domain = (company_domain or "").strip().lower().removeprefix("www.")
    if company_domain and domain == company_domain:
        score += 20
        reasons.append("email domain matches official company domain (+20)")
    elif official:
        reasons.append("official page but off-domain address (0)")

    person_match = _local_matches_person(local, person_hint)
    if person_match:
        score += 10
        reasons.append(f"local part matches named person '{person_hint}' (+10)")

    if source_count >= 2:
        score += 10
        reasons.append(f"confirmed by {source_count} independent sources (+10)")

    if conflicting:
        score = min(score, 30)
        reasons.append("conflicting sources for same contact (capped at 30)")
        return CONFLICTING_SOURCES, score, reasons

    if not official and source_type != "existing_prospect_record":
        category = THIRD_PARTY_LISTING
    elif source_type == "unknown":
        category = UNCONFIRMED
    elif person_match:
        category = OFFICIAL_PERSONAL_CONTACT
    elif official and local in ROLE_LOCALS and source_type in (
        "official_contact_page", "official_booking_portal", "official_homepage",
    ):
        category = OFFICIAL_GENERAL_CONTACT
    elif official:
        category = OFFICIAL_PUBLISHED
    elif source_type == "existing_prospect_record":
        category = UNCONFIRMED if source_count == 0 else THIRD_PARTY_LISTING
    else:
        category = UNCONFIRMED
    return category, max(0, min(100, score)), reasons


# ===CHUNK2===
def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", text or "")


def _title_of(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    return re.sub(r"\s+", " ", _strip_html(m.group(1))).strip() if m else ""


def _name_tokens(name: str) -> list[str]:
    tokens = []
    for tok in re.findall(r"[A-Za-zÁČĎÉĚÍŇÓŘŠŤÚŮÝŽáčďéěíňóřšťúůýž0-9]+", name or ""):
        low = tok.lower()
        if low not in _LEGAL_FORMS and len(low) > 2:
            tokens.append(low)
    return tokens


def _industry_matches(industry: str, icp_industries) -> bool:
    ind = (industry or "").strip().lower()
    if not ind:
        return False
    for wanted in icp_industries or ():
        w = str(wanted).strip().lower()
        if w and (w in ind or ind in w):
            return True
    return False


def evaluate_company_identity(
    company: dict,
    pages: list[PageFetch],
    *,
    icp_industries=(),
) -> dict:
    """Identity / activity / relevance of the company from fetched pages.

    A reachable website alone is never proof the company operates:
    activity additionally needs live-service or contact evidence and
    no closure signals.
    """
    reasons: list[str] = []
    evidence: dict[str, Any] = {}
    ok_pages = [p for p in pages if p.ok]
    homepage = ok_pages[0] if ok_pages else (pages[0] if pages else None)

    company_name = str(company.get("name") or "")
    company_domain = host_of(str(company.get("domain") or ""))
    website_url = str(company.get("website") or "")
    website_host = host_of(website_url) or host_of(homepage.effective_url if homepage else "")
    evidence.update({
        "company_name": company_name,
        "company_domain": company_domain,
        "website_url": website_url,
        "website_host": website_host,
        "pages_fetched": len(pages),
        "pages_ok": len(ok_pages),
    })

    if not ok_pages:
        return {
            "identity_status": "unknown",
            "activity_status": "unknown",
            "relevance_status": "unknown",
            "evidence": evidence,
            "reasons": ["no reachable official website page (existence not proven)"],
        }

    home_text = homepage.text or ""
    home_plain = _strip_html(home_text)
    title = _title_of(home_text)
    evidence["homepage_title"] = title[:200]
    evidence["homepage_url"] = homepage.effective_url

    tokens = _name_tokens(company_name)
    haystack = f"{title} {home_plain[:4000]}".lower()
    matched = [t for t in tokens if t in haystack]
    evidence["name_token_matches"] = matched

    domain_matches = bool(company_domain and website_host and company_domain == website_host)
    evidence["domain_matches_website"] = domain_matches
    if company_domain and website_host and not domain_matches:
        reasons.append(
            f"stored domain {company_domain} != website host {website_host} (manual check)"
        )

    if matched:
        reasons.append(f"company name token(s) present on website: {', '.join(matched)}")
    if domain_matches:
        reasons.append("website host matches stored company domain")

    if matched or domain_matches:
        identity_status = "verified"
    else:
        identity_status = "manual_review"
        reasons.append("website reachable but name/domain do not corroborate identity")

    # Address / phone corroboration (supporting evidence only)
    all_plain = " ".join(_strip_html(p.text or "") for p in ok_pages)
    evidence["has_phone_like"] = bool(re.search(r"\+?420\s?\d{3}\s?\d{3}\s?\d{3}", all_plain))
    evidence["has_email_published"] = bool(EMAIL_IN_TEXT_RE.search(all_plain))
    evidence["has_address_like"] = bool(
        re.search(r"\b(r\.?\s?č\.?|č\.p\.|\d{3}\s?\d{2}\s?\d{3})\b", all_plain)
    )

    # Activity
    closed_hits = [pat for pat in _CLOSED_PATTERNS if re.search(pat, all_plain, re.I)]
    evidence["closure_signals"] = closed_hits
    live_service = any(
        kw in all_plain.lower() for kw in ("objedn", "rezerv", "ceník", "cenik", "ordinacni", "otevírací", "otev")
    )
    if closed_hits:
        activity_status = "inactive_closed"
        reasons.append("public closure signal found; company treated as inactive")
    elif live_service or evidence["has_email_published"] or evidence["has_phone_like"]:
        activity_status = "active"
        reasons.append("website reachable with live service/contact evidence")
    else:
        activity_status = "unknown"
        reasons.append("website reachable but no live-service evidence")

    # Relevance for the rTech segment
    industry = str(company.get("industry") or "")
    evidence["industry"] = industry
    if _industry_matches(industry, icp_industries):
        relevance_status = "relevant"
        reasons.append(f"industry '{industry}' matches rTech ICP")
    elif any(kw in all_plain.lower() for kw in _APPOINTMENT_KEYWORDS):
        relevance_status = "relevant"
        reasons.append("appointment-based business signals on website (ICP keyword)")
    elif industry:
        relevance_status = "not_relevant"
        reasons.append(f"industry '{industry}' outside rTech ICP and no appointment signals")
    else:
        relevance_status = "unknown"
        reasons.append("no industry/segment evidence")

    return {
        "identity_status": identity_status,
        "activity_status": activity_status,
        "relevance_status": relevance_status,
        "evidence": evidence,
        "reasons": reasons,
    }


async def _default_mx_checker(domain: str) -> str | None:
    from rflow.integrations.email_finder import get_mx_host

    return await get_mx_host(domain)


async def verify_contact_email(
    email: str,
    *,
    provider=None,
    mx_checker: Callable[[str], Awaitable[str | None]] | None = None,
    suppressed: bool = False,
    bounce_history=(),
    checked_at: datetime | None = None,
) -> dict:
    """Central verification policy for one candidate address.

    Precedence: suppression > historical hard bounce > invalid syntax /
    disposable / no-MX > provider. Catch-all is CATCH_ALL_UNKNOWN.
    A missing provider result is TEMPORARY_ERROR (fail-closed).
    """
    norm = normalize_email(email)
    local, sep, domain = norm.partition("@")
    checks: dict[str, Any] = {
        "syntax_valid": bool(sep and EMAIL_RE.match(norm)),
        "domain": domain,
        "role_based": local in ROLE_LOCALS,
        "disposable": is_disposable_domain(domain),
        "hard_bounce_history": any(
            (b.get("bounce_class") or "") == "hard" for b in bounce_history
        ),
        "suppressed": bool(suppressed),
    }
    base = {
        "email_normalized": norm,
        "checks": checks,
        "provider_status": None,
        "catch_all": None,
        "provider_response": None,
        "checked_at": _fmt(checked_at or _now()),
        # Provider accounting (defect 2): actual invocations only.
        "provider_invoked": False,
        "provider_outcome": "not_invoked",
    }

    if suppressed:
        return {**base, "state": EMAIL_SUPPRESSED,
                "reasons": ["active suppression takes precedence over verification"]}
    if checks["hard_bounce_history"]:
        return {**base, "state": EMAIL_INVALID,
                "reasons": ["historical hard bounce takes precedence (never send again)"]}
    if not checks["syntax_valid"]:
        return {**base, "state": EMAIL_INVALID, "reasons": ["syntax invalid"]}
    if checks["disposable"]:
        return {**base, "state": EMAIL_INVALID, "reasons": ["disposable domain"]}

    mx_checker = mx_checker or _default_mx_checker
    try:
        mx_host = await mx_checker(domain)
    except TemporaryDNSError as exc:
        return {**base, "state": EMAIL_TEMPORARY_ERROR,
                "reasons": [f"temporary DNS failure: {exc}"]}
    except Exception as exc:  # DNS layer unavailable in tests/sandbox
        return {**base, "state": EMAIL_TEMPORARY_ERROR,
                "reasons": [f"temporary DNS failure: {type(exc).__name__}"]}
    checks["mx_host"] = mx_host
    if not mx_host:
        return {**base, "state": EMAIL_INVALID, "reasons": [f"no MX for domain {domain}"]}

    if provider is None:
        return {**base, "state": EMAIL_TEMPORARY_ERROR,
                "reasons": ["verification provider unavailable; fail-closed UNKNOWN"]}

    try:
        result = await provider.verify(norm)
    except Exception as exc:
        if getattr(exc, "is_budget_exhaustion", False):
            raise
        return {**base, "state": EMAIL_TEMPORARY_ERROR,
                "provider_invoked": True, "provider_outcome": "exception",
                "reasons": [f"provider error: {type(exc).__name__}"]}
    if result is None:
        return {**base, "state": EMAIL_TEMPORARY_ERROR,
                "provider_invoked": True, "provider_outcome": "no_result",
                "reasons": ["provider unavailable (no result)"]}

    raw = result.provider_response or {}
    raw_status = str(raw.get("status") or "").lower() if isinstance(raw, dict) else ""
    provider_status = (getattr(result, "status", "") or "").lower()
    catch_all = bool(getattr(result, "catch_all", False))
    base.update({
        "provider_status": provider_status or None,
        "catch_all": catch_all,
        "provider_response": raw if isinstance(raw, dict) else {"raw": str(raw)},
        "provider_invoked": True,
        # Outcome classes for billing reconciliation (defect 2). An
        # "unknown_response" is a real HTTP response whose verdict was
        # inconclusive; whether the vendor charged/refunded it is vendor
        # policy and is NOT asserted here.
        "provider_outcome": (
            "unknown_response"
            if provider_status == "unknown" or raw_status in ("unknown", "inbox_full")
            else "response"
        ),
    })

    if raw_status in ("disabled", "disposable", "spamtrap") or provider_status == "invalid":
        return {**base, "state": EMAIL_INVALID,
                "reasons": [f"provider invalid (raw={raw_status or provider_status})"]}
    if catch_all or provider_status == "risky" or raw_status == "catch_all":
        return {**base, "state": EMAIL_CATCH_ALL_UNKNOWN,
                "reasons": ["catch-all domain: mailbox existence unproven (not invalid, not verified)"]}
    if provider_status == "verified":
        reasons = ["provider confirms deliverable mailbox on non-catch-all domain"]
        if checks["role_based"]:
            reasons.append("role-based address may be VERIFIED (no penalty)")
        return {**base, "state": EMAIL_VERIFIED, "reasons": reasons}
    if provider_status == "unknown" or raw_status in ("unknown", "inbox_full"):
        return {**base, "state": EMAIL_UNKNOWN,
                "reasons": [f"provider inconclusive (raw={raw_status or provider_status})"]}
    return {**base, "state": EMAIL_UNKNOWN,
            "reasons": [f"unmapped provider result status={provider_status} raw={raw_status}"]}


# ===CHUNK3===
def evaluate_quality_gate(
    *,
    identity_status: str,
    activity_status: str,
    relevance_status: str,
    best_contact: dict | None,
    suppressed: bool = False,
    duplicate_status: str = "ok",
    first_touch_state: str = "",
) -> tuple[str, dict, list[str]]:
    """Central Company Quality Gate over 9 independently evaluated dimensions.

    APPROVED requires verified identity + active + relevant + a
    suitable official contact + VERIFIED e-mail + no suppression +
    no unresolved duplicate + first-touch still available.
    APPROVED_WITH_LIMITATIONS never auto-allows sending.
    """
    reasons: list[str] = []
    dims: dict[str, str] = {}

    dims["company_identity"] = (
        "pass" if identity_status == "verified"
        else "fail" if identity_status == "rejected"
        else "unknown"
    )
    dims["company_activity"] = (
        "pass" if activity_status == "active"
        else "fail" if activity_status == "inactive_closed"
        else "unknown"
    )
    dims["business_relevance"] = (
        "pass" if relevance_status == "relevant"
        else "fail" if relevance_status == "not_relevant"
        else "unknown"
    )
    dims["suppression"] = "fail" if suppressed else "pass"
    dims["duplicate_status"] = "pass" if duplicate_status == "ok" else "unknown"
    ft = (first_touch_state or "").strip().lower()
    dims["first_touch_eligibility"] = (
        "pass" if ft in ("", "failed_definite")
        else "limited" if ft in ("reserved", "sending")
        else "fail"
    )

    if best_contact is None:
        dims["contact_source_quality"] = "unknown"
        dims["contact_relevance"] = "unknown"
        dims["email_deliverability"] = "unknown"
        email_state = ""
        relevance_category = ""
        relevance_score = 0
    else:
        email_state = str(best_contact.get("email_state") or "")
        relevance_category = str(best_contact.get("relevance_category") or "")
        relevance_score = int(best_contact.get("relevance_score") or 0)
        official_cats = {
            OFFICIAL_PUBLISHED, OFFICIAL_PERSONAL_CONTACT, OFFICIAL_GENERAL_CONTACT,
        }
        dims["contact_source_quality"] = (
            "pass" if relevance_category in official_cats
            else "limited" if relevance_category == THIRD_PARTY_LISTING
            else "unknown"
        )
        dims["contact_relevance"] = (
            "pass" if relevance_category in official_cats and relevance_score >= 50
            else "limited" if relevance_score >= 35
            else "unknown" if relevance_category != CONFLICTING_SOURCES else "fail"
        )
        dims["email_deliverability"] = (
            "pass" if email_state == EMAIL_VERIFIED
            else "fail" if email_state in (EMAIL_INVALID, EMAIL_SUPPRESSED)
            else "unknown"
        )

    # Hard rejects first (explicit negative evidence).
    if suppressed:
        return GATE_REJECTED, dims, ["suppression active (precedes all evaluation)"]
    if activity_status == "inactive_closed":
        return GATE_REJECTED, dims, ["company inactive/closed"]
    if identity_status == "rejected":
        return GATE_REJECTED, dims, ["company identity rejected"]
    if relevance_status == "not_relevant":
        return GATE_REJECTED, dims, ["company outside rTech segment"]
    if best_contact is not None and email_state == EMAIL_INVALID:
        return GATE_REJECTED, dims, ["best contact e-mail is INVALID"]
    if best_contact is not None and email_state == EMAIL_SUPPRESSED:
        return GATE_REJECTED, dims, ["best contact is suppressed"]

    # No reachable website / no data at all -> UNKNOWN (fail-closed).
    if dims["company_identity"] == "unknown" and best_contact is None \
            and activity_status == "unknown":
        return GATE_UNKNOWN, dims, ["insufficient evidence (no reachable website/contacts)"]

    if duplicate_status != "ok":
        reasons.append(f"duplicate requires human resolution ({duplicate_status})")
        return GATE_MANUAL_REVIEW, dims, reasons

    if best_contact is None:
        if dims["company_identity"] == "pass":
            return GATE_MANUAL_REVIEW, dims, [
                "company verified but no verifiable contact found"
            ]
        return GATE_MANUAL_REVIEW, dims, [
            "company identity needs human review and/or no contact found"
        ]

    if email_state == EMAIL_TEMPORARY_ERROR:
        return GATE_UNKNOWN, dims, [
            "verification provider/DNS temporarily unavailable (fail-closed)"
        ]
    if email_state in (EMAIL_UNKNOWN, EMAIL_CATCH_ALL_UNKNOWN, EMAIL_MANUAL_REVIEW):
        return GATE_MANUAL_REVIEW, dims, [
            f"e-mail state {email_state} is not sufficient for automatic outreach"
        ]
    if relevance_category == CONFLICTING_SOURCES:
        return GATE_MANUAL_REVIEW, dims, ["conflicting contact sources"]
    if dims["company_identity"] != "pass" or dims["company_activity"] != "pass" \
            or dims["business_relevance"] != "pass":
        return GATE_MANUAL_REVIEW, dims, [
            "identity/activity/relevance not fully verified"
        ]

    if email_state != EMAIL_VERIFIED:
        return GATE_MANUAL_REVIEW, dims, [f"e-mail not VERIFIED (state={email_state})"]

    # E-mail is VERIFIED and company side passes.
    if dims["first_touch_eligibility"] == "fail":
        return GATE_APPROVED_WITH_LIMITATIONS, dims, [
            f"address valid but first-touch already consumed (state={ft}); "
            "no new first touch allowed"
        ]
    if dims["first_touch_eligibility"] == "limited":
        return GATE_APPROVED_WITH_LIMITATIONS, dims, [
            f"first-touch reservation in flight (state={ft})"
        ]
    if relevance_category == THIRD_PARTY_LISTING or relevance_score < 50:
        return GATE_APPROVED_WITH_LIMITATIONS, dims, [
            "usable only with limitations (third-party source / low relevance score); "
            "does not auto-allow sending"
        ]
    return GATE_APPROVED, dims, [
        "identity, activity, relevance, official contact and VERIFIED "
        "e-mail all evidenced; no suppression/duplicate/first-touch block"
    ]


async def http_page_fetcher(url: str) -> PageFetch:
    """Default production fetcher (GET only, never raises). Tests inject fakes."""
    try:
        from rflow.web_http import public_http_client
    except Exception:
        try:
            from rflow.integrations.email_finder import public_http_client  # type: ignore
        except Exception:
            public_http_client = None
    try:
        if public_http_client is not None:
            async with public_http_client(timeout=15.0) as client:
                resp = await client.get(
                    url,
                    headers={"User-Agent": "rFlow-CompanyResearch/1.0",
                             "Accept-Language": "cs,en;q=0.9"},
                )
            return PageFetch(url=url, status_code=resp.status_code,
                             text=getattr(resp, "text", "") or "",
                             final_url=str(getattr(resp, "url", "") or ""))
        import httpx

        # Same identification headers as the public_http_client branch
        # above: some official sites WAF-block the default python-httpx
        # UA on subpages (observed HTTP 403 on /kontakty-style paths).
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(
                url,
                headers={"User-Agent": "rFlow-CompanyResearch/1.0",
                         "Accept-Language": "cs,en;q=0.9"},
            )
        return PageFetch(url=url, status_code=resp.status_code,
                         text=getattr(resp, "text", "") or "",
                         final_url=str(getattr(resp, "url", "") or ""))
    except Exception:
        return PageFetch(url=url, status_code=0, text="")


def _page_priority(path: str) -> int:
    p = path.lower()
    for i, hints in enumerate((
        _CONTACT_PAGE_HINTS, _BOOKING_PAGE_HINTS, _LEADERSHIP_PAGE_HINTS,
        _TEAM_PAGE_HINTS, _ABOUT_PAGE_HINTS,
    )):
        if any(h in p for h in hints):
            return i
    return 99


async def discover_pages(
    company: dict,
    fetcher: PageFetcher,
    *,
    max_pages: int = 5,
) -> tuple[list[PageFetch], int]:
    """Fetch homepage + same-host contact/about/team/booking pages.

    Same-domain only for official pages; third-party sources are never
    fetched/followed from here (they may be supplied explicitly as
    ``extra_candidates`` with their source URL). Returns (pages, calls).
    """
    calls = 0
    domain = host_of(str(company.get("domain") or ""))
    website = str(company.get("website") or "")
    homepage_url = website if website else (f"https://{domain}" if domain else "")
    if not homepage_url:
        return [], 0
    if "://" not in homepage_url:
        homepage_url = f"https://{homepage_url}"

    pages: list[PageFetch] = []
    seen: set[str] = set()

    async def _fetch(url: str) -> PageFetch | None:
        nonlocal calls
        if url in seen or calls >= max(1, max_pages):
            return None
        seen.add(url)
        calls += 1
        try:
            page = await fetcher(url)
        except Exception:
            return PageFetch(url=url, status_code=0, text="")
        pages.append(page)
        return page

    home = await _fetch(homepage_url)
    if home is None or not home.ok:
        # try the bare domain host as a fallback once
        alt_host = host_of(homepage_url)
        if domain and alt_host != domain:
            await _fetch(f"https://{domain}")
        return pages, calls

    home_host = host_of(home.effective_url) or host_of(homepage_url)
    links: list[tuple[int, str]] = []
    for href in HREF_RE.findall(home.text or ""):
        absolute = urljoin(home.effective_url or homepage_url, href)
        if host_of(absolute) != home_host:
            continue
        links.append((_page_priority(urlparse(absolute).path), absolute))
    links.sort(key=lambda t: (t[0], t[1]))
    for prio, link in links:
        if prio == 99 and len(pages) >= 2:
            # only fetch unhinted pages if nothing better was found yet
            if not any(_page_priority(urlparse(p.effective_url or p.url).path) < 99
                       for p in pages):
                await _fetch(link)
            continue
        if prio < 99:
            await _fetch(link)
        if len(pages) >= max_pages:
            break
    return pages, calls


def collect_contact_candidates(
    pages: list[PageFetch],
    *,
    company_domain: str = "",
) -> dict[str, ContactCandidate]:
    """All published e-mails from fetched pages, deduped by normalized address.

    Nothing is generated: only addresses literally present on a page
    (visible text or mailto:) become candidates.
    """
    found: dict[str, ContactCandidate] = {}
    company_domain = host_of(company_domain)
    for page in pages:
        if not page.ok:
            continue
        page_url = page.effective_url or page.url
        official = not company_domain or host_of(page_url) == company_domain
        source_type = classify_source_type(page_url, official=official)
        if host_of(page_url) == host_of(page_url).removeprefix("www.") and \
                urlparse(page_url).path in ("", "/"):
            source_type = "official_homepage" if official else source_type
        for original in extract_emails_from_text(page.text or ""):
            norm = normalize_email(original)
            hint = _person_hint_near(page.text or "", original)
            cand = found.get(norm)
            if cand is None:
                cand = ContactCandidate(
                    email_original=original, email_normalized=norm,
                    source_url=page_url, source_type=source_type,
                    person_hint=hint,
                )
                found[norm] = cand
            cand.add_source(page_url, source_type, hint)
    return found


def _detect_conflicting(candidates: dict[str, ContactCandidate]) -> set[str]:
    """Normalized e-mails involved in a source conflict.

    Conflict = same person_hint with different personal addresses, or
    the same local part published on different domains.
    """
    conflict: set[str] = set()
    by_person: dict[str, set[str]] = {}
    by_local: dict[str, set[str]] = {}
    for norm, cand in candidates.items():
        local, _, domain = norm.partition("@")
        by_local.setdefault(local, set()).add(domain)
        if cand.person_hint and local not in ROLE_LOCALS:
            by_person.setdefault(cand.person_hint.lower(), set()).add(norm)
    for emails in by_person.values():
        if len(emails) > 1:
            conflict.update(emails)
    for local, domains in by_local.items():
        if len(domains) > 1 and local not in ROLE_LOCALS:
            for norm in candidates:
                if norm.partition("@")[0] == local:
                    conflict.add(norm)
    return conflict


# ===CHUNK4===
async def _sm_suppressed(sm, email: str) -> bool:
    """Fail-closed suppression check across both suppression stores."""
    suppressed = False
    for name in ("is_contact_suppressed", "is_suppressed"):
        fn = getattr(sm, name, None)
        if fn is None:
            continue
        try:
            value = await fn(email)
        except Exception:
            return True  # fail closed: protection status unknown -> treat blocked
        if value:
            suppressed = True
    return suppressed


async def _sm_first_touch_state(sm, email: str) -> str:
    fn = getattr(sm, "first_touch_state_for", None)
    if fn is not None:
        try:
            return str(await fn(email) or "")
        except Exception:
            return "uncertain"
    try:
        from rflow.first_touch import FirstTouchGuard

        row = FirstTouchGuard(sm).get(email)
        return str((row or {}).get("state") or "")
    except Exception:
        return "uncertain"


def _prior_response_json(row: dict) -> dict:
    """Parsed provider_response_json of an EVH row ({} when unavailable)."""
    import json as _json

    raw = row.get("provider_response_json") or ""
    try:
        parsed = _json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _reusable_evh_state(row: dict, now: datetime, ttl_days: int) -> str | None:
    """Definitive, fresh EVH state eligible for reuse, else None.

    Definitive states: provider_verified -> VERIFIED, risky ->
    CATCH_ALL_UNKNOWN (catch-all is never promoted to verified),
    undeliverable -> INVALID. Unknown/temporary states are never reusable.
    Freshness: stored expires_at in the future, or (no expiry stored)
    checked_at within ``ttl_days``. Stale results are never reused.
    """
    state = (row.get("verification_state") or "").strip().lower()
    definitive = {
        "provider_verified": EMAIL_VERIFIED,
        "risky": EMAIL_CATCH_ALL_UNKNOWN,
        "undeliverable": EMAIL_INVALID,
    }
    email_state = definitive.get(state)
    if email_state is None:
        stored = str(_prior_response_json(row).get("email_state") or "")
        if stored in (EMAIL_VERIFIED, EMAIL_CATCH_ALL_UNKNOWN, EMAIL_INVALID):
            email_state = stored
    if email_state is None:
        return None
    exp = _parse_dt(row.get("expires_at"))
    if exp is not None:
        return email_state if exp > now else None
    checked = _parse_dt(row.get("checked_at")) or _parse_dt(row.get("created_at"))
    if checked is not None and checked > now - timedelta(days=max(1, ttl_days)):
        return email_state
    return None


def _prior_is_uncertain(row: dict) -> bool:
    """True when the latest EVH row records a transient/uncertain outcome.

    Candidates: stored email_state TEMPORARY_ERROR (phase-2 saver), or a
    legacy ``unknown`` row whose error indicates provider unavailability.
    A provider ``unknown`` *response* (HTTP answered inconclusively) is a
    completed interaction, not an uncertain one, and does not block.
    """
    stored = str(_prior_response_json(row).get("email_state") or "")
    if stored == EMAIL_TEMPORARY_ERROR:
        return True
    if (row.get("verification_state") or "").strip().lower() == "unknown":
        err = (row.get("error_details") or "").lower()
        if "provider_unavailable" in err or "provider error" in err or "temporary" in err:
            return True
    return False


def _replay_evh_verification(prior: dict, hist_state: str, checked_at: str) -> dict:
    """Rebuild a verification dict from a reusable EVH row (no provider call)."""
    parsed = _prior_response_json(row=prior)
    prior_response = parsed.get("provider_response") if isinstance(parsed, dict) else None
    status = {
        EMAIL_VERIFIED: "verified",
        EMAIL_CATCH_ALL_UNKNOWN: "risky",
        EMAIL_INVALID: "invalid",
    }[hist_state]
    return {
        "state": hist_state,
        "provider_status": status,
        "catch_all": hist_state == EMAIL_CATCH_ALL_UNKNOWN,
        "provider_response": prior_response,
        "provider_invoked": False,
        "provider_outcome": "evh_reused",
        "checks": {
            "reused_evh": True,
            "prior_evh_id": str(prior.get("id") or ""),
            "prior_checked_at": str(prior.get("checked_at") or ""),
            "prior_provider": str(prior.get("verification_provider") or ""),
            "prior_expires_at": str(prior.get("expires_at") or ""),
        },
        "reasons": [
            f"reused prior EVH {prior.get('id') or ''} "
            f"(provider={prior.get('verification_provider')}, "
            f"checked_at={prior.get('checked_at')}, "
            f"state={prior.get('verification_state')})"
        ],
        "checked_at": checked_at,
    }


def validate_approved_emails(approved_emails) -> dict[str, frozenset[str]]:
    """Validate an operator-approved address allowlist (fail-closed).

    Shape: mapping of company_id -> iterable of e-mail addresses. Both the
    company ID and the normalized e-mail must match exactly at enforcement
    time; approval never transfers across companies. Raises ValueError on
    anything missing, malformed, empty, or inconsistent — callers must not
    catch-and-continue into a paid path.
    """
    from collections.abc import Mapping

    if not isinstance(approved_emails, Mapping):
        raise ValueError(
            "approved_emails must be a mapping of company_id -> addresses"
        )
    if len(approved_emails) == 0:
        raise ValueError("approved_emails must not be empty (fail-closed)")
    normalized: dict[str, frozenset[str]] = {}
    for raw_company_id, raw_addresses in approved_emails.items():
        company_id = str(raw_company_id or "").strip()
        if not company_id:
            raise ValueError("approved_emails contains an empty company_id key")
        if isinstance(raw_addresses, (str, bytes)) or raw_addresses is None:
            raise ValueError(
                f"approved_emails[{company_id}] must be an iterable of addresses, "
                "not a single string"
            )
        try:
            addresses = list(raw_addresses)
        except TypeError as exc:
            raise ValueError(
                f"approved_emails[{company_id}] is not iterable"
            ) from exc
        if not addresses:
            raise ValueError(
                f"approved_emails[{company_id}] must not be empty (fail-closed)"
            )
        cleaned = set()
        for raw_email in addresses:
            norm = normalize_email(str(raw_email or ""))
            if not EMAIL_RE.match(norm):
                raise ValueError(
                    f"approved_emails[{company_id}] contains malformed address: "
                    f"{raw_email!r}"
                )
            cleaned.add(norm)
        if company_id in normalized:
            raise ValueError(f"duplicate company_id in approved_emails: {company_id}")
        normalized[company_id] = frozenset(cleaned)
    return normalized


def _outcome_class_of(verification: dict) -> str:
    """Audit outcome class for a freshly computed verification dict."""
    if verification.get("provider_invoked"):
        return {
            "response": "provider_response",
            "unknown_response": "provider_unknown_response",
            "exception": "provider_exception",
            "no_result": "provider_exception",
        }.get(verification.get("provider_outcome") or "", "provider_response")
    if verification.get("provider_outcome") == "evh_reused":
        return "evh_reused"
    if verification.get("provider_outcome") == "blocked_pending_reconciliation":
        return "blocked_pending_reconciliation"
    return "preprovider_not_invoked"


async def research_company(
    state_mgr,
    company: dict,
    prospect_id: str = "",
    *,
    fetcher: PageFetcher | None = None,
    email_provider=None,
    icp_industries=(),
    mx_checker=None,
    use_cache: bool = True,
    ttl_days: int = 30,
    max_pages: int = 5,
    extra_candidates=(),
    now: datetime | None = None,
    max_verify_candidates: int = 3,
    discover_only: bool = False,
    reconcile_uncertain: bool = False,
    reuse_evh: bool = True,
    approved_emails=None,
) -> dict:
    """Run DISCOVER-independent research for one company and persist audit rows.

    Steps: fresh-cache check -> official page discovery -> identity/
    activity/relevance -> deterministic candidate selection (relevance
    rank, capped at ``max_verify_candidates``) -> per-candidate EVH reuse
    or central e-mail verification (injected provider; None =
    TEMPORARY_ERROR) -> Quality Gate -> append-only persistence ->
    promotion to ``verified`` ONLY on APPROVED.

    Paid-call safety (ai-research/PHASE2-BACKFILL-COST-AUDIT.md):
    - EVH reuse: a definitive prior result (provider_verified / risky /
      undeliverable) is replayed without a provider call when it is
      fresh (unexpired, or checked within ``ttl_days`` when no expiry is
      stored) and no suppression/hard-bounce evidence intervenes.
      Uncertain (TEMPORARY_ERROR) prior outcomes block re-invocation
      unless ``reconcile_uncertain=True``.
    - ``external_calls.provider_calls`` counts actual provider
      invocations only; unknown responses and exceptions are broken out.
    - ``discover_only=True`` performs a free preview: pages, identity
      and candidate selection only; zero provider calls, zero writes.
    - CVH/gate are not persisted when every candidate outcome is
      temporary/uncertain (no cache poisoning).
    """
    import json as _json

    if max_verify_candidates < 1:
        raise ValueError("max_verify_candidates must be >= 1")
    # Approved-address allowlist (fail-closed): validated before any
    # discovery, cache shortcut, provider invocation, or write. `None`
    # means "no filter" (general research pipeline); the batch runner
    # requires an explicit map for every paid run.
    approved_map = (
        validate_approved_emails(approved_emails)
        if approved_emails is not None else None
    )

    sm = state_mgr
    company_id = str(company.get("id") or "")
    company_domain = host_of(str(company.get("domain") or "")) or host_of(
        str(company.get("website") or "")
    )
    checked_now = now or _now()
    checked_at = _fmt(checked_now)
    expires_at = _fmt(checked_now + timedelta(days=max(1, ttl_days)))

    # With an allowlist enforced, the fresh-cache shortcut is bypassed so a
    # previously cached (pre-allowlist) selection can never leak through.
    if use_cache and company_id and approved_map is None:
        getter = getattr(sm, "get_latest_company_verification", None)
        if getter is not None:
            try:
                latest = await getter(company_id=company_id)
            except Exception:
                latest = None
            exp = _parse_dt((latest or {}).get("expires_at"))
            if latest and exp is not None and exp > checked_now:
                gate = None
                ggetter = getattr(sm, "get_latest_quality_gate", None)
                if ggetter is not None:
                    try:
                        gate = await ggetter(company_id=company_id)
                    except Exception:
                        gate = None
                discoveries = []
                lgetter = getattr(sm, "list_contact_discoveries", None)
                if lgetter is not None:
                    try:
                        discoveries = await lgetter(company_id=company_id)
                    except Exception:
                        discoveries = []
                return {
                    "company_id": company_id,
                    "prospect_id": prospect_id,
                    "environment": getattr(sm, "environment", "production"),
                    "decision": (gate or {}).get("decision") or GATE_UNKNOWN,
                    "selected_email": (gate or {}).get("selected_email") or "",
                    "cached": True,
                    "external_calls": {
                        "page_fetches": 0, "provider_calls": 0,
                        "provider_responses": 0, "provider_unknown_responses": 0,
                        "provider_exceptions": 0, "evh_reused": 0, "skipped_cap": 0,
                        "not_operator_approved": 0,
                    },
                    "company_verification_id": latest.get("id") or "",
                    "quality_gate_id": (gate or {}).get("id") or "",
                    "contacts": [
                        {
                            "email": d.get("email_normalized"),
                            "email_state": d.get("email_verification_state"),
                            "relevance_category": d.get("relevance_category"),
                            "relevance_score": d.get("relevance_score"),
                            "source_url": d.get("source_url"),
                            "source_type": d.get("source_type"),
                        }
                        for d in discoveries
                    ],
                    "reasons": ["served from fresh cached verification"],
                    "dimensions": {},
                }

    fetcher = fetcher or http_page_fetcher
    pages, fetch_calls = await discover_pages(company, fetcher, max_pages=max_pages)

    identity = evaluate_company_identity(
        company, pages, icp_industries=icp_industries
    )
    candidates = collect_contact_candidates(pages, company_domain=company_domain)

    for extra in extra_candidates or ():
        email = normalize_email(str(extra.get("email") or ""))
        if not EMAIL_RE.match(email):
            continue
        source_url = str(extra.get("source_url") or "")
        if source_url:
            official = not company_domain or host_of(source_url) == company_domain
            source_type = str(extra.get("source_type") or classify_source_type(
                source_url, official=official
            ))
        else:
            source_type = str(extra.get("source_type") or "existing_prospect_record")
        cand = candidates.get(email)
        if cand is None:
            cand = ContactCandidate(
                email_original=str(extra.get("email") or email),
                email_normalized=email,
                source_url=source_url,
                source_type=source_type,
                person_hint=str(extra.get("person_hint") or ""),
            )
            candidates[email] = cand
        if source_url:
            cand.add_source(source_url, source_type, str(extra.get("person_hint") or ""))

    conflicting = _detect_conflicting(candidates)

    try:
        from rflow.integrations.email_finder import _map_verification_state
    except Exception:  # pragma: no cover
        def _map_verification_state(status, catch_all):  # type: ignore
            return "risky" if catch_all else {
                "verified": "provider_verified", "invalid": "undeliverable",
                "risky": "risky",
            }.get(status, "unknown")

    # --- Deterministic candidate preparation (free; no provider calls) ---
    # Relevance is computed for every candidate BEFORE any verification so
    # selection under the cap is deterministic and auditable (defect 3).
    prepared: list[dict] = []
    for norm in sorted(candidates):
        cand = candidates[norm]
        primary = cand.sources[0] if cand.sources else {
            "source_url": cand.source_url, "source_type": cand.source_type,
        }
        source_url = str(primary.get("source_url") or cand.source_url)
        source_type = str(primary.get("source_type") or cand.source_type)
        category, score, rel_reasons = score_contact_relevance(
            norm,
            source_type=source_type,
            company_domain=company_domain,
            source_count=len(cand.sources),
            person_hint=cand.person_hint,
            conflicting=norm in conflicting,
        )
        suppressed = await _sm_suppressed(sm, norm)
        bounce_history = []
        bfn = getattr(sm, "contact_bounce_history", None)
        if bfn is not None:
            try:
                bounce_history = await bfn(norm)
            except Exception:
                bounce_history = []
        prepared.append({
            "candidate": cand,
            "email": norm,
            "source_url": source_url,
            "source_type": source_type,
            "relevance_category": category,
            "relevance_score": score,
            "relevance_reasons": rel_reasons,
            "suppressed": suppressed,
            "bounce_history": bounce_history,
            "has_hard_bounce": any(
                (b.get("bounce_class") or "") == "hard" for b in bounce_history
            ),
        })
    prepared.sort(key=lambda r: (-r["relevance_score"], r["email"]))
    # Approved-address enforcement (fail-closed): the filter runs before
    # cap selection, EVH reuse, and any provider invocation. Only exact
    # (company_id, normalized e-mail) pairs pass; relevance ranking can
    # never substitute an unapproved address, and excluded candidates
    # never consume provider budget. Applies identically to initial
    # execution, retry, resume, and reconciliation (single code path).
    if approved_map is not None:
        _approved_set = approved_map.get(company_id, frozenset())
        eligible = [r for r in prepared if r["email"] in _approved_set]
        not_approved = [r for r in prepared if r["email"] not in _approved_set]
    else:
        eligible = prepared
        not_approved = []
    selected = eligible[:max_verify_candidates]
    skipped_cap = eligible[max_verify_candidates:]

    if discover_only:
        # Free preview (defect 4): no provider calls, no writes of any kind.
        cached_fresh = False
        if company_id:
            cgetter = getattr(sm, "get_latest_company_verification", None)
            if cgetter is not None:
                try:
                    latest_cv = await cgetter(company_id=company_id)
                except Exception:
                    latest_cv = None
                cexp = _parse_dt((latest_cv or {}).get("expires_at"))
                cached_fresh = bool(latest_cv and cexp is not None and cexp > checked_now)
        selected_emails = {r["email"] for r in selected}
        return {
            "company_id": company_id,
            "prospect_id": prospect_id,
            "environment": getattr(sm, "environment", "production"),
            "discover_only": True,
            "preview_only": True,
            "decision": None,
            "cached": cached_fresh,
            "identity": {
                "identity_status": identity["identity_status"],
                "activity_status": identity["activity_status"],
                "relevance_status": identity["relevance_status"],
                "reasons": identity["reasons"],
                "evidence": identity["evidence"],
            },
            "candidates": [
                {
                    "email": r["email"],
                    "source_url": r["source_url"],
                    "source_type": r["source_type"],
                    "relevance_category": r["relevance_category"],
                    "relevance_score": r["relevance_score"],
                    "relevance_reasons": r["relevance_reasons"],
                    "suppressed": r["suppressed"],
                    "hard_bounce_history": r["has_hard_bounce"],
                    "selected": r["email"] in selected_emails,
                    "operator_approved": (
                        approved_map is None
                        or r["email"] in approved_map.get(company_id, frozenset())
                    ),
                    # Precedence: not_operator_approved > candidate_cap.
                    "skip_reason": (
                        None if r["email"] in selected_emails else (
                            "not_operator_approved"
                            if approved_map is not None
                            and r["email"] not in approved_map.get(company_id, frozenset())
                            else "candidate_cap"
                        )
                    ),
                }
                for r in prepared
            ],
            "selected_emails": [r["email"] for r in selected],
            "skipped_cap_emails": [r["email"] for r in skipped_cap],
            "not_operator_approved_emails": [r["email"] for r in not_approved],
            "approved_emails_enforced": approved_map is not None,
            "max_verify_candidates": max_verify_candidates,
            "expected_provider_calls_upper_bound": 0 if cached_fresh else len(selected),
            "external_calls": {
                "page_fetches": fetch_calls, "provider_calls": 0,
                "provider_responses": 0, "provider_unknown_responses": 0,
                "provider_exceptions": 0, "evh_reused": 0,
                "skipped_cap": len(skipped_cap),
                "not_operator_approved": len(not_approved),
            },
            "writes_performed": [],
        }

    provider_calls = 0
    provider_responses = 0
    provider_unknown_responses = 0
    provider_exceptions = 0
    evh_reused_count = 0
    verified_cache: dict[str, dict] = {}
    contact_rows: list[dict] = []
    provider_name = ""
    if email_provider is not None:
        provider_name = str(getattr(email_provider, "name", "") or type(email_provider).__name__)
    evh_getter = getattr(sm, "latest_verification_for_email", None) if reuse_evh else None

    for prep in selected:
        norm = prep["email"]
        cand = prep["candidate"]
        source_url = prep["source_url"]
        source_type = prep["source_type"]
        category = prep["relevance_category"]
        score = prep["relevance_score"]
        rel_reasons = prep["relevance_reasons"]
        suppressed = prep["suppressed"]
        bounce_history = prep["bounce_history"]

        verification = None
        evh_id = ""
        outcome_class = ""
        # EVH reuse / uncertain-outcome reconciliation gate (defects 1+6).
        # Suppression and hard-bounce evidence always take precedence.
        if evh_getter is not None and not suppressed and not prep["has_hard_bounce"]:
            try:
                prior = await evh_getter(norm)
            except Exception:
                prior = None
            if prior:
                hist_state = _reusable_evh_state(prior, checked_now, ttl_days)
                if hist_state is not None:
                    verification = _replay_evh_verification(prior, hist_state, checked_at)
                    evh_id = str(prior.get("id") or "")
                    outcome_class = "evh_reused"
                    evh_reused_count += 1
                elif _prior_is_uncertain(prior) and not reconcile_uncertain:
                    verification = {
                        "state": EMAIL_TEMPORARY_ERROR,
                        "provider_status": None,
                        "catch_all": None,
                        "provider_response": None,
                        "provider_invoked": False,
                        "provider_outcome": "blocked_pending_reconciliation",
                        "checks": {
                            "prior_uncertain_evh_id": str(prior.get("id") or ""),
                            "prior_checked_at": str(prior.get("checked_at") or ""),
                        },
                        "reasons": [
                            "prior uncertain provider outcome requires explicit "
                            "reconciliation before another provider invocation"
                        ],
                        "checked_at": checked_at,
                    }
                    evh_id = str(prior.get("id") or "")
                    outcome_class = "blocked_pending_reconciliation"

        if verification is None:
            if norm in verified_cache:
                verification = dict(verified_cache[norm])
            else:
                verification = await verify_contact_email(
                    norm,
                    provider=email_provider,
                    mx_checker=mx_checker,
                    suppressed=suppressed,
                    bounce_history=bounce_history,
                    checked_at=checked_now,
                )
                verified_cache[norm] = verification
            if verification.get("provider_invoked"):
                provider_calls += 1
                _oc = verification.get("provider_outcome") or ""
                if _oc == "response":
                    provider_responses += 1
                elif _oc == "unknown_response":
                    provider_unknown_responses += 1
                elif _oc in ("exception", "no_result"):
                    provider_exceptions += 1
            outcome_class = _outcome_class_of(verification)

        email_state = verification["state"]
        provider_status = verification.get("provider_status") or ""
        status_token = provider_status or {
            EMAIL_VERIFIED: "verified", EMAIL_INVALID: "invalid",
            EMAIL_CATCH_ALL_UNKNOWN: "risky",
        }.get(email_state, "unknown")
        if outcome_class not in ("evh_reused", "blocked_pending_reconciliation"):
            evh_id = f"evh_{uuid.uuid4().hex[:24]}"
            eeexpires = (
                _fmt(checked_now + timedelta(days=30))
                if provider_status in ("verified", "risky") else ""
            )
            saver = getattr(sm, "save_email_verification_history", None)
            if saver is not None:
                try:
                    await saver(
                        id=evh_id,
                        company_id=company_id,
                        prospect_id=prospect_id,
                        email_original=cand.email_original,
                        email_normalized=norm,
                        discovery_source="company_intelligence_phase2",
                        verification_provider=provider_name,
                        verification_state=_map_verification_state(
                            status_token, bool(verification.get("catch_all"))
                        ),
                        verification_result=status_token,
                        confidence=0.0,
                        provider_response_json=_json.dumps({
                            "email_state": email_state,
                            "provider_response": verification.get("provider_response"),
                            "checks": verification.get("checks"),
                            "reasons": verification.get("reasons"),
                            "source_url": source_url,
                            "source_type": source_type,
                            "relevance_category": category,
                            "relevance_score": score,
                        }),
                        error_details="" if email_state in (EMAIL_VERIFIED, EMAIL_INVALID) else "; ".join(verification.get("reasons") or []),
                        checked_at=checked_at,
                        expires_at=eeexpires or None,
                    )
                except Exception:
                    evh_id = ""

        contact_rows.append({
            "candidate": cand,
            "email": norm,
            "source_url": source_url,
            "source_type": source_type,
            "relevance_category": category,
            "relevance_score": score,
            "relevance_reasons": rel_reasons,
            "email_state": email_state,
            "email_reasons": verification.get("reasons") or [],
            "checks": verification.get("checks") or {},
            "provider_response": verification.get("provider_response"),
            "email_verification_ref": evh_id,
            "bounce_history": bounce_history,
            "suppressed": suppressed,
            "outcome_class": outcome_class,
        })

    # Candidates beyond the cap are audited as skipped — never silently
    # dropped, never verified (defect 3).
    for prep in skipped_cap:
        contact_rows.append({
            "candidate": prep["candidate"],
            "email": prep["email"],
            "source_url": prep["source_url"],
            "source_type": prep["source_type"],
            "relevance_category": prep["relevance_category"],
            "relevance_score": prep["relevance_score"],
            "relevance_reasons": prep["relevance_reasons"],
            "email_state": EMAIL_NOT_VERIFIED_CAP,
            "email_reasons": [
                f"candidate cap reached ({max_verify_candidates} processed); "
                "not verified in this run"
            ],
            "checks": {"skipped_cap": True, "max_verify_candidates": max_verify_candidates},
            "provider_response": None,
            "email_verification_ref": "",
            "bounce_history": prep["bounce_history"],
            "suppressed": prep["suppressed"],
            "outcome_class": "skipped_cap",
        })

    # Not-operator-approved candidates are audited in CDH but never reach
    # EVH reuse, the provider, ranking, gate selection, or promotion.
    for prep in not_approved:
        contact_rows.append({
            "candidate": prep["candidate"],
            "email": prep["email"],
            "source_url": prep["source_url"],
            "source_type": prep["source_type"],
            "relevance_category": prep["relevance_category"],
            "relevance_score": prep["relevance_score"],
            "relevance_reasons": prep["relevance_reasons"],
            "email_state": EMAIL_NOT_OPERATOR_APPROVED,
            "email_reasons": [
                "NOT_OPERATOR_APPROVED: address is not in the operator-approved "
                "allowlist for this company; not verified in this run"
            ],
            "checks": {"not_operator_approved": True},
            "provider_response": None,
            "email_verification_ref": "",
            "bounce_history": prep["bounce_history"],
            "suppressed": prep["suppressed"],
            "outcome_class": "not_operator_approved",
        })

    external_calls = {
        "page_fetches": fetch_calls,
        "provider_calls": provider_calls,
        "provider_responses": provider_responses,
        "provider_unknown_responses": provider_unknown_responses,
        "provider_exceptions": provider_exceptions,
        "evh_reused": evh_reused_count,
        "skipped_cap": len(skipped_cap),
        "not_operator_approved": len(not_approved),
    }
    ranked = sorted(
        (r for r in contact_rows if r["email_state"] not in (EMAIL_NOT_VERIFIED_CAP, EMAIL_NOT_OPERATOR_APPROVED)),
        key=lambda r: (EMAIL_STATE_RANK.get(r["email_state"], 0), r["relevance_score"]),
        reverse=True,
    )
    best = ranked[0] if ranked else None

    duplicate_status = "ok"
    if best is not None:
        pfn = getattr(sm, "prospects_by_normalized_email", None)
        if pfn is not None:
            try:
                rows_for_email = await pfn(best["email"])
            except Exception:
                rows_for_email = []
            if len(rows_for_email or []) > 1:
                duplicate_status = "duplicate_prospect_rows"
        if duplicate_status == "ok" and company_domain:
            cfn = getattr(sm, "companies_by_domain", None)
            if cfn is not None:
                try:
                    comp_rows = await cfn(company_domain)
                except Exception:
                    comp_rows = []
                ids = {str(r.get("id") or "") for r in (comp_rows or [])} - {""}
                if len(ids) > 1:
                    duplicate_status = "duplicate_company"

    best_for_gate = None
    first_touch_state = ""
    if best is not None:
        first_touch_state = await _sm_first_touch_state(sm, best["email"])
        best_for_gate = {
            "email": best["email"],
            "email_state": best["email_state"],
            "relevance_category": best["relevance_category"],
            "relevance_score": best["relevance_score"],
        }

    decision, dimensions, gate_reasons = evaluate_quality_gate(
        identity_status=identity["identity_status"],
        activity_status=identity["activity_status"],
        relevance_status=identity["relevance_status"],
        best_contact=best_for_gate,
        suppressed=bool(best["suppressed"]) if best else False,
        duplicate_status=duplicate_status,
        first_touch_state=first_touch_state,
    )
    dimensions["duplicate_status"] = (
        "pass" if duplicate_status == "ok" else "unknown"
    )

    # Cache-poisoning guard (defect 5): a run whose candidate outcomes are
    # ALL temporary/uncertain (provider outage, blocked reconciliation) must
    # not persist a durable CVH/gate that later runs would serve from cache.
    # Diagnostic EVH/CDH rows below still preserve what was learned. A run
    # with no candidates at all is identity-only research and persists.
    _DEFINITIVE_OUTCOMES = {
        "evh_reused", "provider_response", "provider_unknown_response",
        "preprovider_not_invoked",
    }
    _processed_rows = [r for r in contact_rows if r["outcome_class"] not in ("skipped_cap", "not_operator_approved")]
    if _processed_rows:
        persist_company = any(
            r["outcome_class"] in _DEFINITIVE_OUTCOMES for r in _processed_rows
        )
    else:
        # No eligible candidate was processed. A run with discoveries but
        # only not-approved addresses must not persist CVH/gate; a truly
        # identity-only run (no candidates) still persists.
        persist_company = not not_approved

    cvh_id = ""
    saver = getattr(sm, "save_company_verification_history", None)
    if saver is not None and persist_company:
        cvh_id = f"cvh_{uuid.uuid4().hex[:24]}"
        await saver(
            id=cvh_id,
            company_id=company_id,
            prospect_id=prospect_id,
            official_name=str(company.get("name") or ""),
            official_domain=company_domain,
            website_url=str(company.get("website") or ""),
            identity_status=identity["identity_status"],
            activity_status=identity["activity_status"],
            relevance_status=identity["relevance_status"],
            identity_evidence_json=_json.dumps(identity["evidence"]),
            reasons_json=_json.dumps(identity["reasons"]),
            confidence=0.0,
            checked_at=checked_at,
            expires_at=expires_at,
        )

    for row in contact_rows:
        cand = row["candidate"]
        dsaver = getattr(sm, "save_contact_discovery_history", None)
        if dsaver is not None:
            await dsaver(
                id=f"cdh_{uuid.uuid4().hex[:24]}",
                company_id=company_id,
                prospect_id=prospect_id,
                email_original=cand.email_original,
                email_normalized=row["email"],
                source_url=row["source_url"],
                source_type=row["source_type"],
                relevance_category=row["relevance_category"],
                relevance_score=row["relevance_score"],
                relevance_reasons_json=_json.dumps(row["relevance_reasons"]),
                email_verification_state=row["email_state"],
                email_verification_ref=row["email_verification_ref"],
                evidence_json=_json.dumps({
                    "checks": row["checks"],
                    "provider_response": row["provider_response"],
                    "email_reasons": row["email_reasons"],
                    "bounce_history": row["bounce_history"],
                    "sources": cand.sources,
                    "person_hint": cand.person_hint,
                    "outcome_class": row["outcome_class"],
                    "external_calls": external_calls,
                }),
                discovered_at=checked_at,
                expires_at=expires_at,
            )

    gate_id = ""
    gsaver = getattr(sm, "save_company_quality_gate_history", None)
    if gsaver is not None and persist_company:
        gate_id = f"cqg_{uuid.uuid4().hex[:24]}"
        await gsaver(
            id=gate_id,
            company_id=company_id,
            prospect_id=prospect_id,
            decision=decision,
            dimensions_json=_json.dumps(dimensions),
            reasons_json=_json.dumps(gate_reasons),
            selected_email=best["email"] if best else "",
            checked_at=checked_at,
        )

    promoted = False
    if persist_company and decision == GATE_APPROVED and best is not None \
            and best["email_state"] == EMAIL_VERIFIED and prospect_id:
        ufn = getattr(sm, "update_prospect_email", None)
        if ufn is not None:
            try:
                # Honest flag: update_prospect_email no-ops on a missing
                # row, so confirm the prospect exists before claiming
                # promotion (gate/history persistence is unaffected).
                gpfn = getattr(sm, "get_prospect", None)
                exists = True
                if gpfn is not None:
                    exists = await gpfn(prospect_id) is not None
                if exists:
                    await ufn(prospect_id, best["candidate"].email_original, "verified")
                    promoted = True
            except Exception:
                promoted = False

    return {
        "company_id": company_id,
        "prospect_id": prospect_id,
        "environment": getattr(sm, "environment", "production"),
        "decision": decision,
        "dimensions": dimensions,
        "reasons": gate_reasons,
        "identity": {
            "identity_status": identity["identity_status"],
            "activity_status": identity["activity_status"],
            "relevance_status": identity["relevance_status"],
            "reasons": identity["reasons"],
            "evidence": identity["evidence"],
        },
        "selected_email": best["email"] if best else "",
        "selected_email_state": best["email_state"] if best else "",
        "duplicate_status": duplicate_status,
        "first_touch_state": first_touch_state,
        "promoted_to_verified": promoted,
        "cached": False,
        "persisted": {
            "company_verification": persist_company,
            "quality_gate": persist_company,
            "note": None if persist_company else (
                "CVH/gate not persisted (cache-poisoning guard): all "
                "candidate outcomes temporary/uncertain, or only "
                "not-operator-approved candidates discovered"
            ),
        },
        "external_calls": external_calls,
        "company_verification_id": cvh_id,
        "quality_gate_id": gate_id,
        "checked_at": checked_at,
        "expires_at": expires_at,
        "contacts": [
            {
                "email": r["email"],
                "email_state": r["email_state"],
                "relevance_category": r["relevance_category"],
                "relevance_score": r["relevance_score"],
                "relevance_reasons": r["relevance_reasons"],
                "source_url": r["source_url"],
                "source_type": r["source_type"],
                "email_verification_ref": r["email_verification_ref"],
                "outcome_class": r["outcome_class"],
                "reasons": r["email_reasons"],
            }
            for r in contact_rows
        ],
    }




