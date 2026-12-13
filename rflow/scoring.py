"""Deterministic Scoring Model — Four separate dimensions with explainable evidence.

SCORING PRINCIPLES:
1. Four dimensions are INDEPENDENT: ICP Fit, Contactability, Purchase Intent, Operational Fit
2. Contactability penalty does NOT erase ICP Fit — they are separate scores
3. No arbitrary role bonuses — scoring is evidence-based and explainable
4. Each dimension has a clear formula with documented inputs
5. Total score is the SUM of dimensions (not average, not weighted)

DIMENSION RANGES: Each dimension 0-100, Total 0-400
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from rflow.models.decision_maker import DecisionMaker, DecisionMakerRole, VerificationState


class ScoringDimension(str, Enum):
    """The four independent scoring dimensions."""

    ICP_FIT = "icp_fit"
    CONTACTABILITY = "contactability"
    PURCHASE_INTENT = "purchase_intent"
    OPERATIONAL_FIT = "operational_fit"


@dataclass
class DimensionScore:
    """Score for a single dimension with evidence."""

    dimension: ScoringDimension
    score: int  # 0-100
    evidence: dict[str, Any] = field(default_factory=dict)
    explanation: str = ""

    def to_dict(self) -> dict:
        return {
            "dimension": self.dimension.value,
            "score": self.score,
            "evidence": self.evidence,
            "explanation": self.explanation,
        }


@dataclass
class ProspectScore:
    """Complete four-dimensional score for a prospect."""

    prospect_id: str
    icp_fit: DimensionScore
    contactability: DimensionScore
    purchase_intent: DimensionScore
    operational_fit: DimensionScore
    calculated_at: str = ""

    @property
    def total(self) -> int:
        return (
            self.icp_fit.score
            + self.contactability.score
            + self.purchase_intent.score
            + self.operational_fit.score
        )

    @property
    def dimensions(self) -> dict[str, DimensionScore]:
        return {
            "icp_fit": self.icp_fit,
            "contactability": self.contactability,
            "purchase_intent": self.purchase_intent,
            "operational_fit": self.operational_fit,
        }

    def to_dict(self) -> dict:
        return {
            "prospect_id": self.prospect_id,
            "icp_fit": self.icp_fit.to_dict(),
            "contactability": self.contactability.to_dict(),
            "purchase_intent": self.purchase_intent.to_dict(),
            "operational_fit": self.operational_fit.to_dict(),
            "total_score": self.total,
            "calculated_at": self.calculated_at,
        }


class ScoringEngine:
    """Deterministic scoring engine with explainable evidence."""

    # ── ICP Fit Scoring (0-100) ──
    # Based on company characteristics only — NOT affected by contact quality

    ICP_INDUSTRY_MATCH = {
        "exact": 30,      # Exact ICP industry match (beauty/wellness for rFlow)
        "adjacent": 15,   # Adjacent industry (hair, spa, wellness)
        "none": 0,        # No match
    }

    ICP_GEOGRAPHY_MATCH = {
        "local": 25,      # Same city/region as target
        "national": 15,   # Same country
        "none": 0,        # Different country
    }

    ICP_SIZE_MATCH = {
        "ideal": 25,      # 5-50 employees (sweet spot)
        "small": 15,      # 1-4 employees (micro)
        "large": 10,      # 51-200 employees
        "enterprise": 5,  # 200+ employees
        "unknown": 0,     # Size not determined
    }

    ICP_TECH_READINESS = {
        "high": 20,       # Online booking, modern stack, digital presence
        "medium": 10,     # Website, some digital tools
        "low": 0,         # No website, no digital tools
    }

    # ── Contactability Scoring (0-100) ──
    # Based on HOW we can reach them — separate from WHO they are

    CONTACT_EMAIL_VERIFIED = 30
    CONTACT_EMAIL_RISKY = 15      # Catch-all, not directly verified
    CONTACT_EMAIL_GUESS = 5       # Pattern-derived, never auto-sent
    CONTACT_EMAIL_NONE = 0

    CONTACT_PHONE_VERIFIED = 20
    CONTACT_PHONE_AVAILABLE = 10
    CONTACT_PHONE_NONE = 0

    CONTACT_LINKEDIN = 15
    CONTACT_LINKEDIN_NONE = 0

    CONTACT_DIRECT_NAME = 20      # Verified named person
    CONTACT_GENERIC_MAILBOX = 10  # info@, office@
    CONTACT_NO_CONTACT = 0

    CONTACT_VERIFIED_ROLE_BONUS = 15  # Additional for verified decision-maker role

    # ── Purchase Intent Scoring (0-100) ──
    # Based on observable buying signals

    INTENT_HIRING = 30           # Actively hiring relevant roles
    INTENT_FUNDING = 25          # Recent funding round
    INTENT_EXPANSION = 20        # New location, expansion news
    INTENT_TECH_ADOPTION = 15    # Adopting new tools (booking, CRM)
    INTENT_COMPETITOR_MENTION = 10  # Mentioned competitors
    INTENT_NONE = 0

    # ── Operational Fit Scoring (0-100) ──
    # Based on how well our solution fits their operations

    OPS_ONLINE_BOOKING = 30      # Already uses online booking (easy upsell)
    OPS_MULTI_LOCATION = 20      # Multiple locations (need coordination)
    OPS_STAFF_COUNT = 20         # 5+ staff (scheduling complexity)
    OPS_HIGH_NO_SHOW = 15        # Known no-show problem
    OPS_MARKETING_ACTIVE = 10    # Active marketing (wants growth)
    OPS_NONE = 0

    def __init__(self):
        pass

    # ── Public API ──

    def score_prospect(
        self,
        prospect_id: str,
        company: dict[str, Any],
        decision_maker: DecisionMaker | None,
        email_status: str = "",
        phone_verified: bool = False,
        linkedin_url: str = "",
        buying_signals: list[dict] | None = None,
        operational_data: dict[str, Any] | None = None,
    ) -> ProspectScore:
        """Calculate all four dimensions for a prospect."""
        from datetime import UTC, datetime

        now = datetime.now(UTC).isoformat()

        icp_fit = self._score_icp_fit(company)
        contactability = self._score_contactability(
            decision_maker, email_status, phone_verified, linkedin_url
        )
        purchase_intent = self._score_purchase_intent(buying_signals or [])
        operational_fit = self._score_operational_fit(operational_data or {})

        return ProspectScore(
            prospect_id=prospect_id,
            icp_fit=icp_fit,
            contactability=contactability,
            purchase_intent=purchase_intent,
            operational_fit=operational_fit,
            calculated_at=now,
        )

    # ── Dimension Calculations ──

    def _score_icp_fit(self, company: dict[str, Any]) -> DimensionScore:
        """Score ICP Fit based on company characteristics ONLY."""
        evidence = {}
        score = 0

        # Industry match
        industry = (company.get("industry") or "").lower()
        industry_score = self._match_industry(industry)
        score += industry_score
        evidence["industry"] = {
            "value": industry,
            "score": industry_score,
            "reason": self._industry_reason(industry_score),
        }

        # Geography match
        location = (company.get("location") or "").lower()
        geo_score = self._match_geography(location)
        score += geo_score
        evidence["geography"] = {
            "value": location,
            "score": geo_score,
            "reason": self._geography_reason(geo_score),
        }

        # Size match
        size = (company.get("company_size") or "").lower()
        size_score = self._match_size(size)
        score += size_score
        evidence["company_size"] = {
            "value": size,
            "score": size_score,
            "reason": self._size_reason(size_score),
        }

        # Tech readiness
        tech_stack = company.get("tech_stack", [])
        tech_score = self._match_tech_readiness(tech_stack)
        score += tech_score
        evidence["tech_readiness"] = {
            "value": tech_stack,
            "score": tech_score,
            "reason": self._tech_reason(tech_score),
        }

        return DimensionScore(
            dimension=ScoringDimension.ICP_FIT,
            score=min(score, 100),  # Cap at 100
            evidence=evidence,
            explanation=(
                f"ICP Fit: Industry({industry_score}) + Geography({geo_score}) + "
                f"Size({size_score}) + Tech({tech_score}) = {score}/100"
            ),
        )

    def _score_contactability(
        self,
        decision_maker: DecisionMaker | None,
        email_status: str,
        phone_verified: bool,
        linkedin_url: str,
    ) -> DimensionScore:
        """Score Contactability based on HOW we can reach them."""
        evidence = {}
        score = 0

        # Email status
        if email_status == "verified":
            email_score = self.CONTACT_EMAIL_VERIFIED
            email_reason = "Verified direct email"
        elif email_status == "risky":
            email_score = self.CONTACT_EMAIL_RISKY
            email_reason = "Catch-all / risky email"
        elif email_status == "guess":
            email_score = self.CONTACT_EMAIL_GUESS
            email_reason = "Pattern-derived guess"
        else:
            email_score = self.CONTACT_EMAIL_NONE
            email_reason = "No email"
        score += email_score
        evidence["email"] = {"status": email_status, "score": email_score, "reason": email_reason}

        # Phone
        if phone_verified:
            phone_score = self.CONTACT_PHONE_VERIFIED
            phone_reason = "Verified phone"
        elif decision_maker and decision_maker.phone:
            phone_score = self.CONTACT_PHONE_AVAILABLE
            phone_reason = "Phone available (unverified)"
        else:
            phone_score = self.CONTACT_PHONE_NONE
            phone_reason = "No phone"
        score += phone_score
        evidence["phone"] = {
            "verified": phone_verified,
            "score": phone_score,
            "reason": phone_reason,
        }

        # LinkedIn
        linkedin_score = self.CONTACT_LINKEDIN if linkedin_url else self.CONTACT_LINKEDIN_NONE
        score += linkedin_score
        evidence["linkedin"] = {
            "present": bool(linkedin_url),
            "score": linkedin_score,
            "reason": "LinkedIn profile available" if linkedin_url else "No LinkedIn",
        }

        # Contact type (named person vs generic mailbox)
        if decision_maker:
            if decision_maker.is_generic_mailbox:
                contact_score = self.CONTACT_GENERIC_MAILBOX
                contact_reason = "Generic mailbox (info@, office@)"
            elif decision_maker.has_verified_identity:
                contact_score = self.CONTACT_DIRECT_NAME
                contact_reason = f"Verified {decision_maker.role.value}"
            else:
                contact_score = self.CONTACT_DIRECT_NAME  # Named but unverified
                contact_reason = f"Named contact ({decision_maker.role.value}) - unverified"
        else:
            contact_score = self.CONTACT_NO_CONTACT
            contact_reason = "No contact info"
        score += contact_score
        evidence["contact_type"] = {"score": contact_score, "reason": contact_reason}

        # Verified role bonus (only for verified decision-makers)
        role_bonus = 0
        if decision_maker and decision_maker.has_verified_identity:
            role_bonus = self.CONTACT_VERIFIED_ROLE_BONUS
            evidence["role_bonus"] = {
                "score": role_bonus,
                "reason": f"Verified {decision_maker.role.value} role",
            }
        score += role_bonus

        return DimensionScore(
            dimension=ScoringDimension.CONTACTABILITY,
            score=min(score, 100),
            evidence=evidence,
            explanation=(
                f"Contactability: Email({email_score}) + Phone({phone_score}) + "
                f"LinkedIn({linkedin_score}) + Contact({contact_score}) + "
                f"RoleBonus({role_bonus}) = {score}/100"
            ),
        )

    def _score_purchase_intent(self, buying_signals: list[dict]) -> DimensionScore:
        """Score Purchase Intent based on observable signals."""
        evidence = {}
        score = 0

        signal_map = {
            "hiring": self.INTENT_HIRING,
            "funding": self.INTENT_FUNDING,
            "expansion": self.INTENT_EXPANSION,
            "tech_adoption": self.INTENT_TECH_ADOPTION,
            "competitor_mention": self.INTENT_COMPETITOR_MENTION,
        }

        found_signals = []
        for signal in buying_signals:
            signal_type = signal.get("type", "")
            if signal_type in signal_map:
                signal_score = signal_map[signal_type]
                score += signal_score
                found_signals.append(
                    {
                        "type": signal_type,
                        "score": signal_score,
                        "detail": signal.get("detail", ""),
                    }
                )

        evidence["signals"] = found_signals
        evidence["total_signals"] = len(found_signals)

        if not found_signals:
            score = self.INTENT_NONE

        return DimensionScore(
            dimension=ScoringDimension.PURCHASE_INTENT,
            score=min(score, 100),
            evidence=evidence,
            explanation=f"Purchase Intent: {len(found_signals)} signals found = {score}/100",
        )

    def _score_operational_fit(self, operational_data: dict) -> DimensionScore:
        """Score Operational Fit based on how well our solution fits."""
        evidence = {}
        score = 0

        checks = [
            ("online_booking", self.OPS_ONLINE_BOOKING, "Uses online booking"),
            ("multi_location", self.OPS_MULTI_LOCATION, "Multiple locations"),
            ("staff_5_plus", self.OPS_STAFF_COUNT, "5+ staff members"),
            ("high_no_show", self.OPS_HIGH_NO_SHOW, "Known no-show problem"),
            ("marketing_active", self.OPS_MARKETING_ACTIVE, "Active marketing"),
        ]

        found = []
        for key, points, reason in checks:
            if operational_data.get(key):
                score += points
                found.append({"factor": key, "score": points, "reason": reason})

        evidence["factors"] = found

        if not found:
            score = self.OPS_NONE

        return DimensionScore(
            dimension=ScoringDimension.OPERATIONAL_FIT,
            score=min(score, 100),
            evidence=evidence,
            explanation=f"Operational Fit: {len(found)} factors = {score}/100",
        )

    # ── Helper Matching Functions ──

    def _match_industry(self, industry: str) -> int:
        """Match company industry to ICP."""
        beauty_keywords = [
            "beauty", "kosmetika", "kosmetický", "salon", "kadeřnictví",
            "kadeřnice", "wellness", "spa", "masáž", "epilace", "nehty",
            "manikúra", "pedikúra", "řasy", "makeup", "vizáž",
            "hair", "barber", "holičství", "barbershop",
        ]
        adjacent_keywords = [
            "health", "zdraví", "fitness", "rehabilitace", "fyzoterapie",
            "dermatologie", "estetická", "lékař", "klinika",
        ]

        if any(kw in industry for kw in beauty_keywords):
            return self.ICP_INDUSTRY_MATCH["exact"]
        if any(kw in industry for kw in adjacent_keywords):
            return self.ICP_INDUSTRY_MATCH["adjacent"]
        return self.ICP_INDUSTRY_MATCH["none"]

    def _match_geography(self, location: str) -> int:
        """Match company geography to target market."""
        # For rFlow: Czech Republic focus, Prague preference
        prague_keywords = ["praha", "prague", "praha 1", "praha 2", "praha 3",
                           "praha 4", "praha 5", "praha 6", "praha 7",
                           "vinohrady", "holešovice", "karlín", "smíchov"]
        czech_keywords = ["česká republika", "czech republic", "czechia",
                          "čr", "cz", ".cz"]

        if any(kw in location for kw in prague_keywords):
            return self.ICP_GEOGRAPHY_MATCH["local"]
        if any(kw in location for kw in czech_keywords):
            return self.ICP_GEOGRAPHY_MATCH["national"]
        return self.ICP_GEOGRAPHY_MATCH["none"]

    def _match_size(self, size: str) -> int:
        """Match company size to ICP."""
        # Parse size strings like "1-10", "10-50", "50-200", "200+"
        try:
            if "-" in size:
                parts = size.split("-")
                max_emp = int(parts[1].replace("+", ""))
            elif "+" in size:
                max_emp = int(size.replace("+", ""))
            else:
                max_emp = int(size)
        except (ValueError, IndexError):
            return self.ICP_SIZE_MATCH["unknown"]

        if 5 <= max_emp <= 50:
            return self.ICP_SIZE_MATCH["ideal"]
        elif 1 <= max_emp <= 4:
            return self.ICP_SIZE_MATCH["small"]
        elif 51 <= max_emp <= 200:
            return self.ICP_SIZE_MATCH["large"]
        elif max_emp > 200:
            return self.ICP_SIZE_MATCH["enterprise"]
        return self.ICP_SIZE_MATCH["unknown"]

    def _match_tech_readiness(self, tech_stack: list[str]) -> int:
        """Assess tech readiness from detected tools."""
        high_signals = [
            "calendly", "booksy", "treatwell", "freshbook", "square",
            "stripe", "hubspot", "pipedrive", "salesforce", "mailchimp",
            "google_analytics", "meta_pixel", "google_ads", "wordpress",
            "shopify", "woocommerce", "reservation", "booking", "rezervace",
        ]
        medium_signals = [
            "website", "web", "facebook", "instagram", "google_maps",
            "contact_form", "email", "phone",
        ]

        tech_lower = [t.lower() for t in tech_stack]

        if any(s in " ".join(tech_lower) for s in high_signals):
            return self.ICP_TECH_READINESS["high"]
        if any(s in " ".join(tech_lower) for s in medium_signals):
            return self.ICP_TECH_READINESS["medium"]
        return self.ICP_TECH_READINESS["low"]

    # ── Explanation Helpers ──

    def _industry_reason(self, score: int) -> str:
        if score == self.ICP_INDUSTRY_MATCH["exact"]:
            return "Exact ICP industry match (beauty/wellness)"
        elif score == self.ICP_INDUSTRY_MATCH["adjacent"]:
            return "Adjacent industry (hair/spa/wellness)"
        return "Industry not in ICP"

    def _geography_reason(self, score: int) -> str:
        if score == self.ICP_GEOGRAPHY_MATCH["local"]:
            return "Local market (Prague)"
        elif score == self.ICP_GEOGRAPHY_MATCH["national"]:
            return "National market (Czech Republic)"
        return "Outside target geography"

    def _size_reason(self, score: int) -> str:
        if score == self.ICP_SIZE_MATCH["ideal"]:
            return "Ideal size (5-50 employees)"
        elif score == self.ICP_SIZE_MATCH["small"]:
            return "Small (1-4 employees)"
        elif score == self.ICP_SIZE_MATCH["large"]:
            return "Large (51-200 employees)"
        elif score == self.ICP_SIZE_MATCH["enterprise"]:
            return "Enterprise (200+ employees)"
        return "Size unknown"

    def _tech_reason(self, score: int) -> str:
        if score == self.ICP_TECH_READINESS["high"]:
            return "High tech readiness (booking, CRM, ads)"
        elif score == self.ICP_TECH_READINESS["medium"]:
            return "Medium tech readiness (website, social)"
        return "Low tech readiness (no digital presence)"