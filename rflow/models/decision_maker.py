"""Decision-maker data model — a person with verified role at a company."""

from datetime import UTC, datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


def _utcnow() -> datetime:
    """Naive UTC now (consistent with DB storage; avoids deprecated utcnow)."""
    return datetime.now(UTC).replace(tzinfo=None)


class DecisionMakerRole(str, Enum):
    """Commercial decision-maker role hierarchy."""

    OWNER = "owner"
    FOUNDER = "founder"
    DIRECTOR = "director"
    MANAGER = "manager"
    STAFF = "staff"
    LEGAL_REPRESENTATIVE = "legal_representative"
    GENERIC_MAILBOX = "generic_mailbox"
    UNKNOWN = "unknown"


class VerificationState(str, Enum):
    """Verification state of a decision-maker identity."""

    VERIFIED = "verified"
    INFERRED = "inferred"
    UNVERIFIED = "unverified"
    REJECTED = "rejected"


class EvidenceSource(str, Enum):
    """Source type for decision-maker evidence."""

    WEBSITE = "website"
    LINKEDIN = "linkedin"
    ARES = "ares"
    SERP = "serp"
    OPERATOR = "operator"
    EMAIL_SIGNATURE = "email_signature"
    REFERRAL = "referral"
    OTHER = "other"


class DecisionMakerEvidence(BaseModel):
    """Evidence supporting a decision-maker claim."""

    source_type: EvidenceSource
    source_url: str
    source_excerpt: str
    retrieved_at: datetime = Field(default_factory=_utcnow)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    notes: str = ""


class DecisionMaker(BaseModel):
    """A person who can make or influence purchasing decisions at a company."""

    id: str = ""
    company_id: str = ""
    full_name: str = ""
    role: DecisionMakerRole = DecisionMakerRole.UNKNOWN
    verification_state: VerificationState = VerificationState.UNVERIFIED

    # Contact details
    email: str = ""
    email_verified: bool = False
    email_verification_method: str = ""
    phone: str = ""
    phone_verified: bool = False
    linkedin_url: str = ""

    # Evidence chain
    evidence: list[DecisionMakerEvidence] = Field(default_factory=list)
    primary_evidence_id: str = ""

    # Verification tracking
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    retrieved_at: datetime = Field(default_factory=_utcnow)
    last_verified_at: Optional[datetime] = None
    verified_by: str = ""  # operator id or "auto"

    # Source attribution
    source: str = ""
    source_url: str = ""

    # Relationship status
    is_primary: bool = False
    is_decision_maker: bool = False  # can make purchasing decisions
    is_influencer: bool = False      # can influence but not decide

    # Legacy compatibility
    contact_id: str = ""  # FK to contacts table (v31+)

    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, v: str) -> str:
        return (v or "").strip().lower()

    @field_validator("linkedin_url")
    @classmethod
    def _strip_linkedin(cls, v: str) -> str:
        return (v or "").strip()

    @property
    def is_generic_mailbox(self) -> bool:
        return self.role == DecisionMakerRole.GENERIC_MAILBOX

    @property
    def has_verified_identity(self) -> bool:
        return self.verification_state == VerificationState.VERIFIED

    @property
    def can_receive_personalized_outreach(self) -> bool:
        """Only verified decision-makers with direct contact info."""
        return (
            self.has_verified_identity
            and self.is_decision_maker
            and (self.email_verified or self.linkedin_url)
            and self.role not in (
                DecisionMakerRole.GENERIC_MAILBOX,
                DecisionMakerRole.UNKNOWN,
            )
        )

    def add_evidence(self, evidence: DecisionMakerEvidence) -> None:
        """Add evidence and update confidence."""
        self.evidence.append(evidence)
        # Weighted average: newer evidence weighted higher
        if self.evidence:
            total_weight = sum(
                1.0 + (i * 0.1) for i in range(len(self.evidence))
            )
            weighted_sum = sum(
                e.confidence * (1.0 + (i * 0.1))
                for i, e in enumerate(self.evidence)
            )
            self.confidence = weighted_sum / total_weight
        self.updated_at = _utcnow()

    def mark_verified(self, by: str = "operator") -> None:
        """Mark as verified with evidence requirement."""
        if not self.evidence:
            raise ValueError("Cannot verify without evidence")
        self.verification_state = VerificationState.VERIFIED
        self.last_verified_at = _utcnow()
        self.verified_by = by
        self.updated_at = _utcnow()

    def mark_inferred(self, by: str = "auto") -> None:
        """Mark as inferred from evidence pattern."""
        self.verification_state = VerificationState.INFERRED
        self.last_verified_at = _utcnow()
        self.verified_by = by
        self.updated_at = _utcnow()

    def mark_rejected(self, reason: str = "") -> None:
        """Reject this identity match."""
        self.verification_state = VerificationState.REJECTED
        self.updated_at = _utcnow()
        if reason:
            self.evidence.append(
                DecisionMakerEvidence(
                    source_type=EvidenceSource.OTHER,
                    source_url="",
                    source_excerpt=f"REJECTED: {reason}",
                    confidence=0.0,
                )
            )

    def get_best_evidence(self) -> Optional[DecisionMakerEvidence]:
        """Return highest confidence evidence."""
        if not self.evidence:
            return None
        return max(self.evidence, key=lambda e: e.confidence)

    def get_evidence_summary(self) -> str:
        """Human-readable evidence summary for operator review."""
        if not self.evidence:
            return "No evidence"
        lines = []
        for e in self.evidence:
            lines.append(
                f"  - [{e.source_type.value}] {e.source_url}\n"
                f"    \"{e.source_excerpt[:150]}\" (conf: {e.confidence:.2f})"
            )
        return "\n".join(lines)


class WriterAuthorizationLevel(str, Enum):
    """Authorization level for email drafting."""

    EXPLORATORY = "exploratory"
    DECISION_MAKER = "decision_maker"
    AUTONOMOUS = "autonomous"


class DraftAuthorization(BaseModel):
    """Authorization to draft a specific type of email."""

    id: str = ""
    level: WriterAuthorizationLevel
    prospect_id: str
    decision_maker_id: str = ""
    company_id: str
    authorized_by: str = ""  # operator id
    authorized_at: datetime = Field(default_factory=_utcnow)
    expires_at: Optional[datetime] = None
    conditions: list[str] = Field(default_factory=list)  # e.g. "requires_operator_approval"

    @classmethod
    def exploratory(cls, company_id: str, prospect_id: str, authorized_by: str = "operator") -> "DraftAuthorization":
        return cls(
            level=WriterAuthorizationLevel.EXPLORATORY,
            prospect_id=prospect_id,
            company_id=company_id,
            authorized_by=authorized_by,
            conditions=["address_generic_mailbox", "frame_as_questions", "no_identity_claims"],
        )

    @classmethod
    def decision_maker(
        cls,
        company_id: str,
        prospect_id: str,
        decision_maker_id: str,
        authorized_by: str = "operator",
    ) -> "DraftAuthorization":
        return cls(
            level=WriterAuthorizationLevel.DECISION_MAKER,
            prospect_id=prospect_id,
            decision_maker_id=decision_maker_id,
            company_id=company_id,
            authorized_by=authorized_by,
            conditions=["verified_identity", "personalized_content"],
        )

    @classmethod
    def autonomous(
        cls,
        company_id: str,
        prospect_id: str,
        decision_maker_id: str,
        authorized_by: str = "operator",
    ) -> "DraftAuthorization":
        return cls(
            level=WriterAuthorizationLevel.AUTONOMOUS,
            prospect_id=prospect_id,
            decision_maker_id=decision_maker_id,
            company_id=company_id,
            authorized_by=authorized_by,
            expires_at=None,
            conditions=["compliance_check", "suppression_check", "rate_limit_check"],
        )