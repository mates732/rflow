"""Operator research interface for decision-maker intelligence."""

import json
from datetime import UTC, datetime
from typing import Any

from rflow.models.decision_maker import (
    DecisionMaker,
    DecisionMakerEvidence,
    DecisionMakerRole,
    EvidenceSource,
    VerificationState,
)
from rflow.state import StateManager


class OperatorResearchInterface:
    """Lightweight interface for human-assisted decision-maker research.

    This is NOT a dashboard. It provides programmatic methods for an operator
    to review, verify, and manage decision-maker identities. The dashboard
    can call these methods; the organism uses them internally.
    """

    def __init__(self, state: StateManager):
        self.state = state

    # ── Company Profile View ──

    async def get_company_research_view(self, company_id: str) -> dict[str, Any]:
        """Get a complete research view for a company."""
        company = await self.state.get_company(company_id)
        if not company:
            return {"error": "Company not found"}

        decision_makers = await self.state.get_decision_makers_for_company(company_id)
        prospects = await self.state.get_contacts_for_company(company_id)

        return {
            "company": {
                "id": company.id,
                "name": company.name,
                "domain": company.domain,
                "website": company.website,
                "industry": company.industry,
                "company_size": company.company_size,
                "location": company.location,
                "signals": company.signals,
            },
            "decision_makers": [
                {
                    "id": dm.id,
                    "full_name": dm.full_name,
                    "role": dm.role.value,
                    "verification_state": dm.verification_state.value,
                    "confidence": dm.confidence,
                    "is_primary": dm.is_primary,
                    "is_decision_maker": dm.is_decision_maker,
                    "is_influencer": dm.is_influencer,
                    "email": dm.email,
                    "email_verified": dm.email_verified,
                    "phone": dm.phone,
                    "linkedin_url": dm.linkedin_url,
                    "source": dm.source,
                    "source_url": dm.source_url,
                    "evidence_count": len(dm.evidence),
                    "best_evidence": (
                        {
                            "source_type": dm.get_best_evidence().source_type.value,
                            "source_url": dm.get_best_evidence().source_url,
                            "source_excerpt": dm.get_best_evidence().source_excerpt[:200],
                            "confidence": dm.get_best_evidence().confidence,
                        }
                        if dm.get_best_evidence()
                        else None
                    ),
                    "retrieved_at": dm.retrieved_at.isoformat(),
                    "last_verified_at": (
                        dm.last_verified_at.isoformat() if dm.last_verified_at else None
                    ),
                    "verified_by": dm.verified_by,
                }
                for dm in decision_makers
            ],
            "prospects": [
                {
                    "id": p.id,
                    "full_name": p.full_name(),
                    "email": p.email,
                    "email_status": p.email_status,
                    "title": p.title,
                    "seniority": p.seniority,
                    "status": p.status,
                    "score": p.score,
                    "is_company_inbox": p.is_company_inbox,
                }
                for p in prospects
            ],
            "summary": {
                "total_decision_makers": len(decision_makers),
                "verified_count": sum(1 for dm in decision_makers if dm.has_verified_identity),
                "primary_dm": next(
                    (dm for dm in decision_makers if dm.is_primary), None
                ),
                "has_decision_maker": any(dm.is_decision_maker for dm in decision_makers),
            },
        }

    # ── Decision-Maker Management ──

    async def add_decision_maker(
        self,
        company_id: str,
        full_name: str,
        role: str,
        email: str = "",
        phone: str = "",
        linkedin_url: str = "",
        source: str = "operator",
        source_url: str = "",
        is_decision_maker: bool = False,
        is_influencer: bool = False,
        is_primary: bool = False,
        evidence: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Add a potential decision-maker for a company."""
        try:
            dm_role = DecisionMakerRole(role)
        except ValueError:
            return {"error": f"Invalid role: {role}. Valid: {[r.value for r in DecisionMakerRole]}"}

        # Build evidence
        evidence_list = []
        if evidence:
            for e in evidence:
                try:
                    evidence_list.append(
                        DecisionMakerEvidence(
                            source_type=EvidenceSource(e.get("source_type", "operator")),
                            source_url=e.get("source_url", ""),
                            source_excerpt=e.get("source_excerpt", ""),
                            retrieved_at=datetime.fromisoformat(e.get("retrieved_at", datetime.now(UTC).isoformat())),
                            confidence=float(e.get("confidence", 0.5)),
                            notes=e.get("notes", ""),
                        )
                    )
                except (ValueError, KeyError) as exc:
                    return {"error": f"Invalid evidence: {exc}"}

        dm = DecisionMaker(
            company_id=company_id,
            full_name=full_name,
            role=dm_role,
            verification_state=VerificationState.UNVERIFIED,
            email=email,
            phone=phone,
            linkedin_url=linkedin_url,
            source=source,
            source_url=source_url,
            is_decision_maker=is_decision_maker,
            is_influencer=is_influencer,
            is_primary=is_primary,
            evidence=evidence_list,
            retrieved_at=datetime.now(UTC),
        )

        dm_id = await self.state.add_decision_maker(dm)
        return {"success": True, "decision_maker_id": dm_id}

    async def verify_decision_maker(
        self,
        contact_id: str,
        verification_state: str,
        evidence: list[dict] | None = None,
        verified_by: str = "operator",
    ) -> dict[str, Any]:
        """Update a decision-maker's verification state."""
        try:
            state = VerificationState(verification_state)
        except ValueError:
            return {
                "error": f"Invalid verification state: {verification_state}. "
                f"Valid: {[s.value for s in VerificationState]}"
            }

        evidence_list = []
        if evidence:
            for e in evidence:
                try:
                    evidence_list.append(
                        DecisionMakerEvidence(
                            source_type=EvidenceSource(e.get("source_type", "operator")),
                            source_url=e.get("source_url", ""),
                            source_excerpt=e.get("source_excerpt", ""),
                            retrieved_at=datetime.fromisoformat(e.get("retrieved_at", datetime.now(UTC).isoformat())),
                            confidence=float(e.get("confidence", 0.8)),
                            notes=e.get("notes", ""),
                        )
                    )
                except (ValueError, KeyError) as exc:
                    return {"error": f"Invalid evidence: {exc}"}

        success = await self.state.update_decision_maker_verification(
            contact_id, state, verified_by, evidence_list
        )
        return {"success": success}

    async def reject_decision_maker(self, contact_id: str, reason: str) -> dict[str, Any]:
        """Reject a decision-maker identity match."""
        success = await self.state.reject_decision_maker(contact_id, reason)
        return {"success": success}

    async def set_primary_decision_maker(
        self, company_id: str, contact_id: str
    ) -> dict[str, Any]:
        """Mark a contact as the primary decision-maker for a company."""
        success = await self.state.set_primary_decision_maker(company_id, contact_id)
        return {"success": success}

    # ── Evidence Review ──

    async def get_decision_maker_evidence(self, contact_id: str) -> list[dict]:
        """Get all evidence for a decision-maker."""
        evidence = await self.state.get_decision_maker_evidence(contact_id)
        return [
            {
                "source_type": e.source_type.value,
                "source_url": e.source_url,
                "source_excerpt": e.source_excerpt,
                "retrieved_at": e.retrieved_at.isoformat(),
                "confidence": e.confidence,
                "notes": e.notes,
            }
            for e in evidence
        ]

    async def add_evidence(
        self,
        contact_id: str,
        source_type: str,
        source_url: str,
        source_excerpt: str,
        confidence: float = 0.5,
        notes: str = "",
    ) -> dict[str, Any]:
        """Add evidence to a decision-maker."""
        try:
            src_type = EvidenceSource(source_type)
        except ValueError:
            return {"error": f"Invalid source type: {source_type}"}

        evidence = DecisionMakerEvidence(
            source_type=src_type,
            source_url=source_url,
            source_excerpt=source_excerpt,
            retrieved_at=datetime.now(UTC),
            confidence=confidence,
            notes=notes,
        )

        # Update verification with new evidence (keeps current state)
        from rflow.models.decision_maker import VerificationState
        success = await self.state.update_decision_maker_verification(
            contact_id,
            VerificationState.INFERRED,  # Mark as inferred when new evidence added
            verified_by="operator",
            evidence=[evidence],
        )
        return {"success": success, "evidence_id": _new_id()}

    # ── Writer Authorization ──

    async def grant_exploratory_draft(
        self, prospect_id: str, company_id: str, authorized_by: str = "operator"
    ) -> dict[str, Any]:
        """Grant exploratory draft authorization (generic mailbox OK)."""
        auth_id = await self.state.grant_draft_authorization(
            prospect_id=prospect_id,
            company_id=company_id,
            level="exploratory",
            authorized_by=authorized_by,
            conditions=["address_generic_mailbox", "frame_as_questions", "no_identity_claims"],
        )
        return {"success": True, "authorization_id": auth_id}

    async def grant_decision_maker_draft(
        self,
        prospect_id: str,
        company_id: str,
        decision_maker_id: str,
        authorized_by: str = "operator",
    ) -> dict[str, Any]:
        """Grant decision-maker draft authorization (requires verified identity)."""
        # Verify the decision-maker exists and is verified
        dms = await self.state.get_decision_makers_for_company(company_id, verified_only=True)
        dm = next((d for d in dms if d.id == decision_maker_id), None)
        if not dm:
            return {"error": "Decision-maker not found or not verified"}

        auth_id = await self.state.grant_draft_authorization(
            prospect_id=prospect_id,
            company_id=company_id,
            level="decision_maker",
            decision_maker_id=decision_maker_id,
            authorized_by=authorized_by,
            conditions=["verified_identity", "personalized_content"],
        )
        return {"success": True, "authorization_id": auth_id}

    async def check_draft_permission(
        self, prospect_id: str, required_level: str
    ) -> dict[str, Any]:
        """Check if a prospect has authorization for a given draft level."""
        from rflow.models.decision_maker import WriterAuthorizationLevel

        try:
            level = WriterAuthorizationLevel(required_level)
        except ValueError:
            return {"error": f"Invalid level: {required_level}"}

        authorized, auth_id = await self.state.check_draft_authorization(prospect_id, level)
        return {"authorized": authorized, "authorization_id": auth_id}

    # ── Scoring ──

    async def set_prospect_scores(
        self,
        prospect_id: str,
        icp_fit: int,
        contactability: int,
        purchase_intent: int,
        operational_fit: int,
        evidence: dict | None = None,
    ) -> dict[str, Any]:
        """Set the four scoring dimensions for a prospect."""
        await self.state.save_prospect_scores(
            prospect_id, icp_fit, contactability, purchase_intent, operational_fit, evidence
        )
        return {"success": True}

    async def get_prospect_scores(self, prospect_id: str) -> dict | None:
        """Get the four scoring dimensions for a prospect."""
        return await self.state.get_prospect_scores(prospect_id)


def _new_id() -> str:
    """Generate a new ID."""
    import uuid

    return uuid.uuid4().hex[:12]


# ── CLI Helper for Operator Research ──

def format_research_view(view: dict[str, Any]) -> str:
    """Format a research view for terminal display."""
    lines = []
    c = view.get("company", {})
    lines.append(f"Company: {c.get('name')} ({c.get('domain')})")
    lines.append(f"  Industry: {c.get('industry')}, Size: {c.get('company_size')}, Location: {c.get('location')}")
    lines.append("")

    summary = view.get("summary", {})
    lines.append(f"Decision-Makers: {summary.get('total_decision_makers')} total, "
                 f"{summary.get('verified_count')} verified")
    lines.append("")

    for dm in view.get("decision_makers", []):
        lines.append(f"  {dm['full_name']} — {dm['role']} [{dm['verification_state']}] "
                     f"(conf: {dm['confidence']:.2f})")
        if dm["email"]:
            lines.append(f"    Email: {dm['email']} (verified: {dm['email_verified']})")
        if dm["linkedin_url"]:
            lines.append(f"    LinkedIn: {dm['linkedin_url']}")
        if dm["is_primary"]:
            lines.append(f"    ★ PRIMARY DECISION-MAKER")
        if dm["is_decision_maker"]:
            lines.append(f"    ✓ Can make purchasing decisions")
        if dm["best_evidence"]:
            be = dm["best_evidence"]
            lines.append(f"    Best evidence: [{be['source_type']}] {be['source_url']}")
            lines.append(f"      \"{be['source_excerpt'][:100]}...\" (conf: {be['confidence']:.2f})")
        lines.append("")

    return "\n".join(lines)